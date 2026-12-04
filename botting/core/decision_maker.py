import asyncio
import contextlib
import logging
import multiprocessing.connection
import multiprocessing.managers
import statistics
import threading
import time
import uuid
from abc import ABC, abstractmethod
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import AbstractAsyncContextManager
from typing import Any, ClassVar, Final, NamedTuple

from botting.logging_config import producer_logger_name
from botting.telemetry import emit_event
from botting.telemetry_events import (
    DATA_CLAIMED,
    DATA_RELEASED,
    DECISION_CRASHED,
    DECISION_CYCLE,
    DECISION_CYCLES,
    DECISION_PAUSED,
    DECISION_RESUMED,
    DecisionCrashedPayload,
    DecisionCyclePayload,
    DecisionCyclesPayload,
)

from .action_data import ActionRequest, ActionWithValidation
from .bot_data import BotData
from .claims import ClaimNotDeclared, Source
from .data_keys import Key, KeyNotDeclared
from .errors import DecisionMakerCrashed
from .proxy_factory import ProxyFactory
from .signals import Announcement, Signal, SignalBoard
from .supervisor import USER, Pause, PauseKind, Supervisor

logger = logging.getLogger(__name__)

#: The priority of the request a `cancel_actions=True` Pause sends. It must be
#: scheduled to cancel anything, so it outranks every blocker a game layer sets
#: short of a kill switch; it blocks nothing itself.
CANCEL_ACTIONS_PRIORITY = 98
#: A decision longer than this, in ms, is recorded on its own (`decision.cycle`).
SLOW_CYCLE_MS: Final = 50.0
#: Seconds of decisions one `decision.cycles` sums up, at least.
CYCLES_WINDOW: Final = 1.0


def action_name(cls: type, ign: str) -> str:
    """
    The identifier `cls`'s Actions carry for the bot `ign`: what Main Process
    names their tasks, and so what `ActionRequest.cancel_tasks` names to cancel
    them. `DecisionMaker.__repr__` is built from it, so the two cannot drift.

    A plain function, so Main Process code that names a DecisionMaker's Actions
    without holding one (the Discord parser) uses it too.
    """
    return f"{cls.__name__}({ign})"


def action_names(cls: type, ign: str) -> list[str]:
    """
    Every identifier `cls`'s Actions carry for the bot `ign`: `action_name`, and
    one more per entry of its `side_actions` (`"Pilot(<ign>) hold"`). What a
    request that cancels `cls`'s Actions names in `cancel_tasks`, so that none of
    them is missed: a Pause with `cancel_actions`, a cast preempting a walk.
    """
    name = action_name(cls, ign)
    return [name, *(f"{name} {side}" for side in getattr(cls, "side_actions", ()))]


class DecisionLoop(NamedTuple):
    """One decision loop of a DecisionMaker: what it is called, and one decision."""

    #: The task name the loop runs and logs under.
    name: str
    #: One decision. The loop mints a fresh Correlation ID before each call.
    decide: Callable[[], Awaitable[None]]


class PauseNotDeclared(Exception):
    """A DecisionMaker paused a class its `pauses` declaration does not name."""


async def _cancel_only() -> None:
    """
    The procedure of a `cancel_actions=True` Pause's request: its work is the
    `cancel_tasks` Main Process acts on before scheduling it, so it does nothing.
    """


class DecisionMaker(ABC):
    """
    Abstract base class to represent a decision maker of any kind.
    Each Bot consists of one or more DecisionMaker, whose decision loops its
    Supervisor runs as asyncio tasks, concurrently.
    When called, a DecisionMaker may return an ActionRequest container,
    which will be sent to the Main Process to be executed there.
    """

    _throttle: float | None = None

    #: The DecisionMaker classes this one may pause. An entry is the class, or its
    #: dotted path ("package.module.ClassName") where importing the class would
    #: create a cycle; assembly resolves it, and refuses the start when it
    #: resolves to nothing. Pausing a class not named here raises.
    pauses: ClassVar[tuple[type[DecisionMaker] | str, ...]] = ()
    #: The DecisionMaker classes whose Actions this one cancels, naming them with
    #: `action_names` in its requests' `cancel_tasks`. An entry is the class or its
    #: dotted path, as in `pauses`; assembly refuses one that resolves to nothing.
    cancels: ClassVar[tuple[type[DecisionMaker] | str, ...]] = ()
    #: The Actions this DecisionMaker sends under an identifier of their own,
    #: beside `action_name`'s: each is named `"<action_name> <entry>"`, and
    #: `action_names` lists them, so whatever cancels this class's Actions
    #: cancels them too. A running one that its own newer request supersedes
    #: needs one (the Pilot's `hold`): it cannot share the plain name.
    side_actions: ClassVar[tuple[str, ...]] = ()

    #: The Data Keys this DecisionMaker reads with `read`. Assembly builds and
    #: sets up their Providers before any DecisionMaker is built.
    reads: ClassVar[tuple[Key[Any], ...]] = ()
    #: The Data Keys this DecisionMaker only peeks at with `peek`: their last
    #: known value, never refreshed. Observing a key never builds its Provider.
    observes: ClassVar[tuple[Key[Any], ...]] = ()
    #: The steerable Data Keys this DecisionMaker may claim with `claim`, and
    #: read. Assembly builds their Providers, and refuses the start when one is
    #: not steerable.
    steers: ClassVar[tuple[Key[Any], ...]] = ()
    #: The Signals this DecisionMaker announces, with `announce`.
    announces: ClassVar[tuple[Signal[Any], ...]] = ()
    #: The Signals this DecisionMaker waits for, with `wait_for`. Assembly refuses
    #: the start when nothing in the Bot announces one.
    awaits: ClassVar[tuple[Signal[Any], ...]] = ()

    #: Set by whichever subclass needs one - `_validate_request_async`
    #: falls back to it when a caller passes no condition of its own.
    _condition: threading.Condition

    def __init__(
        self,
        metadata: multiprocessing.managers.DictProxy,
        data: BotData,
        pipe: multiprocessing.connection.Connection,
        **kwargs: object,
    ) -> None:
        self.metadata = metadata
        self.data = data
        self.pipe = pipe
        self._proxies = ProxyFactory(metadata)

        #: Set by the Supervisor that runs this DecisionMaker's loops, once the
        #: Bot is assembled. None for a DecisionMaker built on its own.
        self._supervisor: Supervisor | None = None
        #: Set by assembly before `setup()`. None for a DecisionMaker built alone.
        self._signals: SignalBoard | None = None

        # Identifies the current _decide() call. Minted by the decision loop, read by
        # send() and by any Producer that must carry the id into a procedure itself.
        # Set by the base class only - subclasses never assign it. None until the
        # first _decide().
        self.correlation_id: str | None = None
        #: The decisions in flight, by Correlation ID: whether each has sent an
        #: Action yet. Kept by the decision loop for `decision.cycle`.
        self._cycles: dict[str, bool] = {}
        #: The decisions ended since the last `decision.cycles`; None before
        #: the first.
        self._cycle_window: _CycleWindow | None = None

        # Logger name this DecisionMaker's Telemetry Records are attributed to,
        # following whichever convention its own module follows. Getting this
        # right is what keeps a record attributable to the subsystem that
        # produced it.
        self._logger_name = producer_logger_name(type(self).__module__)

    def __repr__(self) -> str:
        return action_name(type(self), self.data.ign)

    @abstractmethod
    async def _decide(self) -> None:
        pass

    def setup(self) -> None:
        """
        This DecisionMaker's one-time I/O, which `__init__` must not do. Called
        once by assembly, after every Provider is set up and every DecisionMaker
        built, before any loop starts.
        """

    # --- Data Keys ----------------------------------------------------------------

    def read[T](self, key: Key[T]) -> T:
        """
        `key`'s value, refreshed first when its threshold has passed.
        :raises KeyNotDeclared: `key` is in neither this class's `reads` nor its
            `steers`.
        """
        return self.data.read(self._declared(key, "read"))

    def refresh[T](self, key: Key[T]) -> T:
        """
        `key`'s value, read now whatever its threshold: for a decision that must
        see the client as it is now, such as a fresh frame.
        :raises KeyNotDeclared: `key` is in neither this class's `reads` nor its
            `steers`.
        """
        return self.data.refresh(self._declared(key, "refreshed"))

    def _declared[T](self, key: Key[T], verb: str) -> Key[T]:
        cls = type(self)
        if key not in cls.reads and key not in cls.steers:
            raise KeyNotDeclared(
                f"{self} {verb} {key.name!r}, which neither {cls.__name__}.reads "
                "nor .steers declares."
            )
        return key

    def peek[T](self, key: Key[T]) -> T | None:
        """
        `key`'s last known value, without refreshing it, or None when there is
        none: its Provider may not be built, or not have read anything yet.
        :raises KeyNotDeclared: `key` is in none of this class's `reads`,
            `steers` and `observes`.
        """
        return self.data.peek(self._observable(key, "peeked at"))

    def valid_age(self, key: Key[Any]) -> float:
        """
        Seconds since `key` was last refreshed to a valid value, without
        refreshing it: infinite when it never was. For a decision that must know
        whether a value is recent, such as a position read before a judgement.
        :raises KeyNotDeclared: `key` is in none of this class's `reads`,
            `steers` and `observes`.
        :raises LookupError: `key`'s Provider was not built.
        """
        return self.data.valid_age(self._observable(key, "asked the age of"))

    def _observable[T](self, key: Key[T], verb: str) -> Key[T]:
        cls = type(self)
        if key not in (*cls.reads, *cls.steers, *cls.observes):
            raise KeyNotDeclared(
                f"{self} {verb} {key.name!r}, which none of "
                f"{cls.__name__}.reads, .steers and .observes declares."
            )
        return key

    # --- Claims -------------------------------------------------------------------

    @contextlib.asynccontextmanager
    async def claim[T](
        self, key: Key[T], source: Source[T], *, reason: str
    ) -> AsyncIterator[None]:
        """
        Hold a Claim on the steerable `key` for as long as the block runs::

            async with self.claim(DESTINATION, fixed(spot), reason="rebuff spot"):
                ...

        While it is held, `key` serves `source`'s values, refreshed now and then
        on the key's own threshold. It is released when the block exits by any
        route: normally, on an exception, or because this DecisionMaker was
        paused, or crashed, and its decision cancelled. The key then serves its
        Provider's own value again.
        :param source: Where the key's values come from (`fixed`, `following`,
            or one its Provider's module offers).
        :param reason: Why, for the `data.claimed` record and `ClaimHeld`.
        :raises ClaimNotDeclared: `key` is not in this class's `steers`.
        :raises ClaimHeld: another holder claims `key`, naming it and its reason.
            Claims refuse at once: a DecisionMaker that wants to wait does so
            itself.
        """
        if key not in type(self).steers:
            raise ClaimNotDeclared(
                f"{self} claimed {key.name!r}, which {type(self).__name__}.steers "
                "does not declare."
            )
        claim = self.data.claim(key, source, holder=repr(self), reason=reason)
        self.emit(DATA_CLAIMED, claim.payload())
        try:
            yield
        finally:
            if self.data.release(claim):
                self.emit(DATA_RELEASED, claim.payload())

    # --- Signals ------------------------------------------------------------------

    def announce[T](self, signal: Signal[T], payload: T) -> None:
        """
        Announce `signal`, waking every DecisionMaker waiting for it.
        :raises SignalNotDeclared: `signal` is not in this class's `announces`.
        """
        self._board().announce(signal, payload, by=self)

    async def wait_for[T](self, signal: Signal[T]) -> T:
        """
        The payload of the next announcement of `signal` after this call.
        :raises SignalNotDeclared: `signal` is not in this class's `awaits`.
        """
        return await self._board().wait_for(signal, by=self)

    def last[T](self, signal: Signal[T]) -> Announcement[T] | None:
        """
        The latest announcement of `signal`: its payload and when it came, on the
        Bot's clock. None when it has not been announced yet.
        :raises SignalNotDeclared: `signal` is in neither `announces` nor `awaits`.
        """
        return self._board().last(signal, by=self)

    def _board(self) -> SignalBoard:
        if self._signals is None:
            raise RuntimeError(
                f"{self} has no Signals: they exist only once its Bot has started."
            )
        return self._signals

    # --- what the Supervisor runs -----------------------------------------------

    def loops(self) -> Sequence[DecisionLoop]:
        """
        This DecisionMaker's decision loops, asked for at every start and restart.

        One by default, deciding with `_decide`. A DecisionMaker that needs
        several (one per buff, each on its own clock) overrides this, and only
        this: the Supervisor runs them, cancels them and restarts them together.
        """
        return (DecisionLoop(repr(self), self._decide),)

    async def pace(self) -> None:
        """
        What each decision loop waits for before each decision, outside the
        decision's time (`decision.cycle`): nothing by default, the throttle
        being the period. The Pilot waits here for the next Observation, so its
        cycles time the deciding, not the wait.
        """

    def on_start(self) -> None:
        """
        Called by the Supervisor before every start and restart of this
        DecisionMaker's loops: the first start, and every resume from a Pause.
        Resets whatever a stopped run may have left behind.
        """

    def on_stop(self) -> None:
        """
        Called by the Supervisor once this DecisionMaker's loops have stopped,
        whatever stopped them: a Pause, the Bot ending, or a loop that raised.
        """

    def holds_for_run(self) -> AbstractAsyncContextManager[object]:
        """
        What this DecisionMaker holds for as long as its loops run, entered by
        the Supervisor after `on_start()` and exited once the loops have stopped,
        before `on_stop()`: a Claim (or a Pause) that belongs to the whole run
        rather than to one decision. Nothing by default.

        `TrialRunner` holds its Claim on `DESTINATION` here: every decision of a
        Trial plans to the schedule's target. Like a Claim in a decision, it is
        released when the loops stop, by any route, and taken again when they
        restart.
        """
        return contextlib.nullcontext()

    def send(self, request: ActionRequest, correlation_id: str | None = None) -> None:
        """
        Sole chokepoint through which a DecisionMaker reaches the Main Process.
        Stamps the current correlation_id onto the request, then sends it.

        Stamping happens here rather than at ActionRequest construction because some
        requests are built once and re-sent many times (Movement recovery's reactions,
        ActionWithValidation's retry loop); those must carry the id of the _decide()
        call that sent them, not of whenever they happened to be built.
        :param request: The ActionRequest to send to the Main Process.
        :param correlation_id: The decision the request comes from, when it is not
            the _decide() call in flight: a task an earlier call started, which
            sends once that call is over. ``None`` stamps the call in flight.
        """
        request.correlation_id = correlation_id or self.correlation_id
        if request.correlation_id in self._cycles:
            self._cycles[request.correlation_id] = True
        self.pipe.send(request)

    def emit(
        self,
        event_type: str,
        payload: Mapping[str, Any] | None = None,
        correlation_id: str | None = None,
    ) -> None:
        """
        Emit a Telemetry Record for the _decide() call currently in flight.

        Closes over the two things a Producer would otherwise repeat at every
        call site: the Correlation ID of the decision in flight, and the logger
        name its records are attributed to. Both are the base class's to know,
        so a subclass writes only what actually happened.

        Carries no Correlation ID when called outside a _decide() call - that is
        the truthful value, not a gap to paper over.
        :param event_type: What happened.
        :param payload: Event-specific detail.
        :param correlation_id: The decision it happened for, when it is not the
            _decide() call in flight (as for ``send``). ``None`` for the call in
            flight.
        """
        emit_event(
            correlation_id or self.correlation_id,
            event_type,
            payload,
            logger_name=self._logger_name,
        )

    # --- Pauses -------------------------------------------------------------------

    @contextlib.asynccontextmanager
    async def pause(
        self,
        *classes: type[DecisionMaker],
        reason: str,
        cancel_actions: bool = False,
    ) -> AsyncIterator[None]:
        """
        Hold a Pause on each of `classes`, in this Bot, for as long as the block
        runs::

            async with self.pause(Pilot, reason="no mobs for 60s"):
                ...

        A paused DecisionMaker has its loops cancelled and keeps its state; it
        runs again once every Pause on it is released. These are released when
        the block exits by any route: normally, on an exception, or because
        this DecisionMaker was itself paused and its decision cancelled.

        A class this Bot does not run is skipped. A Pause covers its exact class:
        pausing `Pilot` leaves a `Pilot` subclass running.
        :param reason: Why, for the `decision.paused` record and the logs.
        :param cancel_actions: Also cancel the Actions the paused DecisionMakers
            already sent to Main Process. Off by default: without it nothing is
            sent to Main Process, and an Action in flight runs to its end.
        :raises PauseNotDeclared: a class is not in this class's `pauses`.
        :raises ValueError: a class is this DecisionMaker's own, whose Pause
            would cancel the very block that holds it.
        """
        supervisor = self._supervision()
        self._check_declared(supervisor, classes)
        if type(self) in classes:
            raise ValueError(
                f"{self} cannot hold a Pause on its own class: it would cancel the "
                "block that holds it. Use pause_for_user to stop until a human "
                "resumes."
            )
        pauses = [
            Pause(supervisor.target(cls), repr(self), reason, PauseKind.SCOPED)
            for cls in dict.fromkeys(classes)
        ]
        held: list[Pause] = []
        try:
            for pause in pauses:
                if supervisor.hold(pause):
                    held.append(pause)
                    self.emit(DECISION_PAUSED, pause.payload())
            if cancel_actions and held:
                self.send(
                    ActionRequest(
                        f"{self} - Pause",
                        _cancel_only,
                        ign=self.data.ign,
                        priority=CANCEL_ACTIONS_PRIORITY,
                        cancels_itself=True,
                        requeue_if_not_scheduled=False,
                        cancel_tasks=[
                            name
                            for pause in held
                            for name in action_names(pause.target.cls, self.data.ign)
                        ],
                    )
                )
            yield
        finally:
            for pause in held:
                if supervisor.release(pause):
                    self.emit(DECISION_RESUMED, pause.payload())

    def user_resumes(self) -> int:
        """How many times the user has sent Discord `RESUME` to this Bot."""
        return self._supervision().resumes

    async def until_user_resumes(self, after: int) -> None:
        """
        Return once the user has sent Discord `RESUME` more than `after` times
        (`user_resumes`). For a DecisionMaker that holds the character idle (a
        Claim) until a human says so, instead of pausing what would stop it.
        """
        await self._supervision().until_resumed(after)

    def pause_for_user(self, *classes: type[DecisionMaker], reason: str) -> None:
        """
        Take a user-held Pause on each of `classes`, in this Bot: they stay
        paused until the user sends Discord `RESUME`, and nothing else releases
        them. For a DecisionMaker that needs a human; it may name its own class.
        :param reason: Why, for the `decision.paused` record and the logs.
        :raises PauseNotDeclared: a class is not in this class's `pauses`.
        """
        supervisor = self._supervision()
        self._check_declared(supervisor, classes)
        for cls in dict.fromkeys(classes):
            pause = Pause(supervisor.target(cls), USER, reason, PauseKind.USER)
            if supervisor.hold(pause):
                self.emit(DECISION_PAUSED, pause.payload())

    def _check_declared(
        self, supervisor: Supervisor, classes: Sequence[type[DecisionMaker]]
    ) -> None:
        declared = supervisor.declared(type(self))
        undeclared = [cls.__name__ for cls in classes if cls not in declared]
        if undeclared:
            raise PauseNotDeclared(
                f"{self} paused {', '.join(undeclared)}, which "
                f"{type(self).__name__}.pauses does not declare."
            )

    def _supervision(self) -> Supervisor:
        if self._supervisor is None:
            raise RuntimeError(
                f"{self} has no Supervisor: Pauses exist only once its Bot has started."
            )
        return self._supervisor

    async def _validate_request_async(
        self,
        request: ActionRequest,
        predicate: Callable[..., Any],
        timeout: float,
        condition: threading.Condition | None = None,
        max_trials: int = 10,
    ) -> None:
        validator = ActionWithValidation(
            self.pipe,
            predicate,
            condition or self._condition,
            timeout,
            max_trials,
            correlation_id=self.correlation_id,
        )
        await validator.execute_async(request)

    async def _decision_loop(
        self, name: str, decide: Callable[[], Awaitable[None]]
    ) -> None:
        """
        Decide, throttle, repeat, until cancelled.

        The throttle is the loop's **period**: the next decision starts
        `_throttle` s after the last one started, or at once when that decision
        took longer. It used to be a pause after each decision, which added a
        position read's time (0.1 to 0.2 s) to the 0.1 s interval, so decisions
        came every 0.34 s (#508).

        The Supervisor runs one of these for each of `loops()`, so a
        DecisionMaker that owns more than one loop runs them all on the same
        machinery rather than reimplementing it - each loop mints its own
        Correlation IDs and reports under its own name.

        Each decision that returns or raises is counted in `decision.cycles`,
        and one over `SLOW_CYCLE_MS` is recorded as `decision.cycle` too (#699,
        #711); a cancelled one is neither.
        :param name: The task name this loop logs under.
        :param decide: One decision.
        """
        logger.info("%s has been enabled.", name)
        try:
            while True:
                await self.pace()
                with self._timed_decision() as started:
                    await decide()
                if self._throttle:
                    await asyncio.sleep(
                        max(0.0, self._throttle - (time.monotonic() - started))
                    )
        except asyncio.CancelledError:
            logger.info("%s has been disabled.", name)
        except Exception as e:
            self._report_crash(name, e)
            raise DecisionMakerCrashed(repr(self), e) from e
        except BaseException as e:
            logger.error("Exception occurred in %s: %s.", name, e)
            raise

    @contextlib.contextmanager
    def _timed_decision(self) -> Iterator[float]:
        """
        One decision: mints its Correlation ID, yields when it started
        (`time.monotonic()`), and counts it once the block returns or raises
        (`_decision_ended`). A cancelled decision counts nothing: it did not
        end, it was stopped.
        """
        correlation_id = str(uuid.uuid4())
        self.correlation_id = correlation_id
        self._cycles[correlation_id] = False
        started = time.monotonic()
        try:
            yield started
        except asyncio.CancelledError:
            self._cycles.pop(correlation_id, None)
            raise
        except BaseException:
            self._decision_ended(correlation_id, started)
            raise
        self._decision_ended(correlation_id, started)

    def _decision_ended(self, correlation_id: str, started: float) -> None:
        """
        Count a decision in the window, record it on its own when it was slow
        (`decision.cycle`), and emit the window once it spans `CYCLES_WINDOW`
        (`decision.cycles`, with no Correlation ID).
        """
        ended = time.monotonic()
        elapsed_ms = round((ended - started) * 1000, 2)
        sent = self._cycles.pop(correlation_id, False)
        if elapsed_ms > SLOW_CYCLE_MS:
            payload: DecisionCyclePayload = {
                "decision_maker": type(self).__name__,
                "started": started,
                "elapsed_ms": elapsed_ms,
                "sent": sent,
            }
            self.emit(DECISION_CYCLE, payload, correlation_id=correlation_id)
        window = self._cycle_window
        if window is None:
            window = self._cycle_window = _CycleWindow(started)
        window.elapsed_ms.append(elapsed_ms)
        window.sent += sent
        if ended - window.since >= CYCLES_WINDOW:
            emit_event(
                None,
                DECISION_CYCLES,
                window.payload(type(self).__name__),
                logger_name=self._logger_name,
            )
            self._cycle_window = _CycleWindow(ended)

    def _report_crash(self, name: str, error: Exception) -> None:
        """
        Log a crashed loop's full traceback on this DecisionMaker's own logger and
        emit `decision.crashed`. Never raises: it runs on the way out of a crash.
        """
        try:
            logging.getLogger(self._logger_name).error(
                "%s crashed in %s: %s.", self, name, error, exc_info=error
            )
            payload: DecisionCrashedPayload = {
                "decision_maker": repr(self),
                "exception_type": type(error).__name__,
                "message": str(error),
            }
            self.emit(DECISION_CRASHED, payload)
        except Exception:
            logger.exception("%s could not report its crash.", self)


class _CycleWindow:
    """The decisions of one `decision.cycles` window."""

    def __init__(self, since: float) -> None:
        #: When the window began (`time.monotonic()`).
        self.since = since
        self.elapsed_ms: list[float] = []
        self.sent = 0

    def payload(self, decision_maker: str) -> DecisionCyclesPayload:
        return {
            "decision_maker": decision_maker,
            "cycles": len(self.elapsed_ms),
            "sent": self.sent,
            "median_ms": round(statistics.median(self.elapsed_ms), 2),
            "max_ms": max(self.elapsed_ms),
        }
