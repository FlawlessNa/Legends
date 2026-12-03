from __future__ import annotations

import asyncio
import logging
import logging.config
import logging.handlers
import multiprocessing.connection
from functools import partial
from typing import TYPE_CHECKING, Any, Self

from botting.controller import HeldKeysLedger, release_all
from botting.controller.inputs import key_times
from botting.logging_config import PARENT_LOG, full_config, new_session_dir
from botting.screen import MultipleWindows, WindowNotFound
from botting.stop_file import watch_stop_file
from botting.telemetry import TELEMETRY_FILENAME, TelemetryHandler, emit_event
from botting.telemetry_events import (
    SESSION_ENDED,
    SESSION_STARTED,
    SessionBotPayload,
    SessionEndCause,
    SessionEndedPayload,
    SessionStartedPayload,
)
from botting.utilities import install_loop_diagnostics

from .async_task_manager import AsyncTaskManager
from .bot import Bot
from .client_state import ClientStates
from .engine import Engine
from .peripherals_process import PeripheralsProcess

if TYPE_CHECKING:
    import threading
    from collections.abc import Callable, Iterable
    from types import TracebackType

    from botting.communications import BaseParser

logger = logging.getLogger(__name__)


def _session_started_payload(
    bots: Iterable[Bot], *, debug: bool
) -> SessionStartedPayload:
    """
    What ``session.started`` says about the Bots a Session runs.

    The DecisionMaker names come from the class list ``_decision_makers()``, never
    from ``decision_makers``: that is a ``cached_property`` that builds the
    DecisionMakers, and only an Engine can.
    :param bots: Every Bot of the Session, in launch order.
    :param debug: Whether the Session runs in debug mode.
    """
    entries: list[SessionBotPayload] = [
        {
            "ign": str(bot.ign),
            "bot_class": type(bot).__name__,
            "decision_makers": [
                class_.__name__
                for class_ in bot._decision_makers()  # pyright: ignore[reportPrivateUsage]
            ],
        }
        for bot in bots
    ]
    return {"bots": entries, "debug": debug}


def _ended_cause(
    stop_reason: str | None,
    failure: BaseException | None,
    exc: BaseException | None,
) -> SessionEndCause:
    """
    Why a Session ended, by precedence: a stop request, then a task that raised,
    then an interrupt, then any other exception.

    A stop request wins because it is what the requester asked for, whatever
    tearing down raised after it. A failing task comes before ``exc`` because the
    Task Manager turns it into a normal return: ``exc`` is then ``None``.
    :param stop_reason: The reason a stop was requested, or ``None``.
    :param failure: The first exception a scheduled task raised, or ``None``.
    :param exc: The exception leaving the Session's context, or ``None``.
    """
    if stop_reason is not None:
        return "stop_file"
    if failure is not None:
        return "error"
    if isinstance(exc, (KeyboardInterrupt, asyncio.CancelledError)):
        return "interrupted"
    if exc is not None:
        return "error"
    return "completed"


def _session_ended_payload(
    stop_reason: str | None,
    failure: BaseException | None,
    exc: BaseException | None,
) -> SessionEndedPayload:
    """
    What ``session.ended`` says. ``error`` names the exception only when the
    cause is ``error``; a task's failure is named before the one leaving the
    context, which it usually caused.
    :param stop_reason: As for ``_ended_cause``.
    :param failure: As for ``_ended_cause``.
    :param exc: As for ``_ended_cause``.
    """
    cause = _ended_cause(stop_reason, failure, exc)
    error: str | None = None
    if cause == "error":
        culprit = failure if failure is not None else exc
        assert culprit is not None, "an error cause has an exception"
        error = f"{type(culprit).__name__}: {culprit}"
    return {"cause": cause, "error": error}


def _attempt(step: str, action: Callable[[], object]) -> None:
    """
    Run one step of tearing a Session down, and log rather than raise if it fails.

    ``__exit__`` runs every step whatever the ones before it raised. After a
    console Ctrl+C the Manager process is dead too, and any step that reaches it
    raises (``EOFError`` through the log queue's proxy). Let through, that would
    skip ``session.ended``, the telemetry close and the key release, and replace
    the exception that ended the Session.
    :param step: What the step does, for the log: "stop the log listener".
    :param action: The step.
    """
    try:
        action()
    except Exception:
        logger.exception("Could not %s while exiting the Session.", step)


class SessionManager:
    """
    Lives in MainProcess.
    Responsible to gather all relevant features and classes to create a Session.
    Those currently include:
    - Engine (and EngineListener)
    - PeripheralProcess (Screen Recorder and Discord I/O)
    - LogHandler
    - TaskManager
    """

    def __init__(
        self,
        discord_parser: type[BaseParser],
        *,
        debug: bool = False,
        recording_section: str = "DEFAULT",
        discord: bool = True,
    ) -> None:
        """
        Creates all necessary objects to start a new Session.
        :param discord_parser: A callable that parses discord message and returns
        ActionRequests.
        :param recording_section: The ``recordings.ini`` section the Recorder reads;
        ``"TEST"`` for a test Session. Unused in debug mode, which has no recording.
        :param discord: ``False`` runs without Discord: nothing connects, and every
        message meant for it is dropped (``configs/discord.ini`` is then not read).
        """
        # Before the metadata, which publishes it: a child process that must ask
        # for this Session to stop (a finished calibration schedule) finds the
        # stop file's directory there.
        self.session_dir = new_session_dir()
        # Create a Manager Process to share data between processes.
        self.process_manager = multiprocessing.Manager()
        initial_metadata: dict[str, Any] = {
            "logging_queue": self.process_manager.Queue(),
            "proxy_request": self.process_manager.Condition(),
            # Read by each Engine child to mirror this process' asyncio debug mode.
            # Set here, before ignored_keys is computed, so the proxy-request scan in
            # _monitor_proxy keeps skipping it.
            "debug": debug,
            # Where the Session's logs, telemetry and stop file live (a string:
            # it crosses a process boundary).
            "session_dir": str(self.session_dir),
        }
        self.metadata = self.process_manager.dict(initial_metadata)
        self.metadata["ignored_keys"] = set(self.metadata.keys()).union(
            {"ignored_keys"}
        )
        self._debug = debug

        if not self._debug:
            self.peripherals = PeripheralsProcess(
                self.metadata["logging_queue"],
                discord_parser,
                recording_section=recording_section,
                discord=discord,
            )
        else:
            from unittest.mock import AsyncMock, Mock

            async def _wait_forever(*args: object, **kwargs: object) -> None:
                await asyncio.Event().wait()

            self.peripherals = Mock()
            self.peripherals.peripherals_listener = AsyncMock(side_effect=_wait_forever)

        self.task_manager = AsyncTaskManager(
            # typeshed types Windows' `multiprocessing.Pipe()` ends as PipeConnection,
            # while the engine annotates every pipe as Connection; the fix belongs
            # to those signatures, outside this file.
            discord_pipe=self.peripherals.pipe_main_proc,  # pyright: ignore[reportArgumentType]
            client_states=ClientStates(self.metadata),
        )

        # One Session, one directory - text logs and telemetry alike (made above).
        # Built here rather than in __enter__ because the QueueListener below
        # snapshots the parent logger's handlers at construction: attach the sink
        # after that and every Telemetry Record emitted in a child process
        # reaches nothing.

        # The handlers themselves: one file per Log Bucket, the combined
        # session.log, and the console. dictConfig *replaces* the parent
        # logger's handler list, so it has to run before the telemetry sink is
        # attached below - the other order would discard the sink.
        logging.config.dictConfig(full_config(self.session_dir))

        self.telemetry_handler = TelemetryHandler(self.session_dir / TELEMETRY_FILENAME)
        logging.getLogger(PARENT_LOG).addHandler(self.telemetry_handler)

        self.log_receiver = logging.handlers.QueueListener(
            self.metadata["logging_queue"],
            # Named explicitly rather than reached through `logger.parent`: this
            # module's parent resolves to `botting` only for as long as no
            # `botting.core` logger object exists, and the moment one does, the
            # listener would silently be built with zero handlers.
            *logging.getLogger(PARENT_LOG).handlers,
            respect_handler_level=True,
        )

        self.engines: list[multiprocessing.Process] = []
        self.listeners: list[asyncio.Task] = []
        self.discord_listener: asyncio.Task | None = None
        self.proxy_listener: asyncio.Task | None = None
        self.management_task: asyncio.Task | None = None
        self.stop_file_task: asyncio.Task | None = None
        self.main_bot = None
        self.bots = []
        #: Why a stop was requested from outside the bot, or ``None``. Set by the
        #: stop-file task; read by ``__exit__`` for ``session.ended``.
        self.stop_reason: str | None = None
        self.barrier = None  # Used to start all tasks simultaneously.

    def __enter__(self) -> Self:
        """
        Spawns all necessary child processes and starts them.
        Both the Peripherals process and its listener are started.
        :return:
        """
        # Session-start reconciliation: the Held-Keys Ledger starts empty, so sweep the
        # physical keyboard once to make that true - a previous Session may have died
        # with a key latched down.
        HeldKeysLedger.reset()
        release_all()
        install_loop_diagnostics(debug=self._debug)
        self.log_receiver.start()
        self.peripherals.start()
        self.discord_listener = asyncio.create_task(
            self.peripherals.peripherals_listener(self.task_manager.queue),
            name="Discord Listener",
        )
        self.proxy_listener = asyncio.create_task(
            self._monitor_proxy(), name="Proxy Listener"
        )
        self.management_task = asyncio.create_task(
            self.task_manager.start(), name="Task Manager"
        )
        self.stop_file_task = asyncio.create_task(
            watch_stop_file(
                self.session_dir, self.task_manager.queue, self._record_stop_reason
            ),
            name="Stop File",
        )
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """
        Whenever the context manager is exited, that means the Event loop's execution
        has halted, for whatever reason. In such a case, all Engine Listeners are
        already stopped. Assuming the Engines handle their own clean-up,
        the remaining things left to do is to stop the peripherals and stop the log
        listener.

        Every step runs whatever the ones before it raised (``_attempt``), and the
        key release runs in a ``finally``: after a console Ctrl+C the Manager
        process is dead too, and ``session.ended``, the telemetry close and the
        key release must still happen. ``exc_val`` is raised last, unreplaced.
        :param exc_type: Exception Class.
        :param exc_val: Exception Value (instance).
        :param exc_tb: Exception Traceback.
        :return: None
        """
        discord_listener = self.discord_listener
        stop_file_task = self.stop_file_task
        assert discord_listener is not None, "__enter__ runs before __exit__"
        assert stop_file_task is not None, "__enter__ runs before __exit__"
        try:
            _attempt("stop the Peripherals", self.peripherals.kill)
            _attempt(
                "cancel the Discord listener",
                partial(discord_listener.cancel, "SessionManager exited."),
            )
            # Before session.ended: a stop request found after it would be
            # recorded after the record that must be the last.
            _attempt(
                "cancel the stop-file watch",
                partial(stop_file_task.cancel, "SessionManager exited."),
            )
            logger.debug("Stopping Log listener.")
            logger.info("SessionManager exited.")
            _attempt("stop the log listener", self.log_receiver.stop)

            # Key times still buffered (`key_times`): written before
            # session.ended, which must be the last record.
            _attempt("write the buffered key times", key_times.flush)

            # After stop(), so the child processes' records are all in, and this
            # is the last one; before the sink closes, so it is written at all.
            self._emit_session_ended(exc_val)

            # After stop(), so records still in flight from a child process land
            # in the JSONL file rather than on a closed stream.
            _attempt("close the telemetry sink", self._close_telemetry)

            for engine in self.engines:
                _attempt(f"stop {engine.name}", partial(self._stop_engine, engine))
        finally:
            # Whatever the steps above did, and in debug mode too: a stopped
            # Session leaves no key held (ADR 0002).
            for bot in self.bots:
                _attempt(
                    f"release the keys of {bot.ign}", partial(self._release_keys, bot)
                )
            # The client states are not published past the Session.
            HeldKeysLedger.watch_facing(None)

        if exc_val is not None:
            # Normally, each Engine should handle their own clean-up.
            # However, Listeners may not be able to handle their own clean-up??
            raise exc_val

    def _close_telemetry(self) -> None:
        """Detach the telemetry sink from the ``botting`` logger, then close it."""
        logging.getLogger(PARENT_LOG).removeHandler(self.telemetry_handler)
        self.telemetry_handler.close()

    @staticmethod
    def _stop_engine(engine: multiprocessing.Process) -> None:
        """Give an Engine 2 s to exit on its own, then terminate it."""
        engine.join(timeout=2)
        if engine.is_alive():
            engine.terminate()
        logger.info("Engine %s has been stopped.", engine.name)

    @staticmethod
    def _release_keys(bot: Bot) -> None:
        """Release every key held in a Bot's client, if its window is still there."""
        try:
            handle = bot.find_handle()
        except (WindowNotFound, MultipleWindows) as exc:
            # A window that closed has no keys left down to release, and
            # raising here would hide whatever ended the session.
            logger.warning("Keys not released for %s: %s", bot.ign, exc)
            return
        release_all(handle)

    def _publish_client_states(self, bots: Iterable[Bot]) -> None:
        """
        Publish each Bot's client state (`client_state`) before any Engine starts,
        and have the Held-Keys Ledger tell it each change of facing.
        """
        client_states = self.task_manager.client_states
        for bot in bots:
            try:
                handle: int | None = bot.find_handle()
            except (WindowNotFound, MultipleWindows) as exc:
                # The Engine refuses to start without its window; until then,
                # its priority is still published.
                logger.warning("No facing is published for %s: %s", bot.ign, exc)
                handle = None
            client_states.register(bot.ign, handle)
        HeldKeysLedger.watch_facing(client_states.faced)

    def _record_stop_reason(self, reason: str) -> None:
        """Keep a stop request's reason for ``session.ended``."""
        self.stop_reason = reason

    def _emit_session_ended(self, exc: BaseException | None) -> None:
        """
        Emit ``session.ended``. Never raises: it runs in ``__exit__``, where a raise
        would hide whatever ended the Session and skip the clean-up after it.
        :param exc: The exception leaving the Session's context, or ``None``.
        """
        try:
            payload = _session_ended_payload(
                self.stop_reason, self.task_manager.failure, exc
            )
            emit_event(None, SESSION_ENDED, payload, logger_name=logger.name)
        except Exception:
            logger.exception("Could not record how the Session ended.")

    def _emit_session_started(self, bots: Iterable[Bot]) -> None:
        """
        Emit ``session.started``. Never raises: a Bot's ``_decision_makers()`` is
        game code, and a Session must not die of being observed.
        :param bots: Every Bot of the Session, in launch order.
        """
        try:
            payload = _session_started_payload(bots, debug=self._debug)
            emit_event(None, SESSION_STARTED, payload, logger_name=logger.name)
        except Exception:
            logger.exception("Could not record how the Session started.")

    async def launch(self, *grouped_bots: list[Bot]) -> None:
        """
        Launch all bots. The "Main" bot is ALWAYS set to the first bot within first group
        :param grouped_bots: Each group is launched in a single Engine.
        :return:
        """
        self.main_bot = grouped_bots[0][0]
        # Before any Engine starts, so no Engine's record precedes it.
        self._emit_session_started(bot for group in grouped_bots for bot in group)
        # BaseParser declares `main_ign` as None only; the fix belongs there.
        self.peripherals.discord_parser.main_ign = self.main_bot.ign  # pyright: ignore[reportAttributeAccessIssue]
        self.barrier = self.process_manager.Barrier(
            sum(len(group) for group in grouped_bots)
        )
        self._publish_client_states(bot for group in grouped_bots for bot in group)
        for group in grouped_bots:
            self.bots.extend(group)
            engine_side, listener_side = multiprocessing.Pipe()
            # PipeConnection vs Connection: see the note in __init__.
            self.peripherals.engine_pipes.append(listener_side)  # pyright: ignore[reportArgumentType]
            engine_proc = Engine.start(engine_side, self.metadata, group, self.barrier)  # pyright: ignore[reportArgumentType]
            engine_listener = Engine.listener(
                listener_side,  # pyright: ignore[reportArgumentType]
                self.task_manager.queue,
                engine_proc,
                self.peripherals.pipe_main_proc,  # pyright: ignore[reportArgumentType]
            )
            self.engines.append(engine_proc)
            self.listeners.append(engine_listener)
        assert self.discord_listener is not None, "__enter__ runs before launch()"
        assert self.proxy_listener is not None, "__enter__ runs before launch()"
        assert self.management_task is not None, "__enter__ runs before launch()"
        assert self.stop_file_task is not None, "__enter__ runs before launch()"
        t_done, t_pending = await asyncio.wait(
            [
                *self.listeners,
                self.discord_listener,
                self.proxy_listener,
                self.management_task,
                self.stop_file_task,
            ],
            return_when=asyncio.FIRST_COMPLETED,
        )

        for task in t_pending:
            logger.info("Cancelling task %s.", task.get_name())
            task.cancel()

        # Every member of the done set is inspected, not just one: tasks that complete
        # on the same loop iteration would otherwise have their exception retrieved by
        # nobody, which is how a Session dies with its cause missing from the log.
        failures = [
            task
            for task in t_done
            if not task.cancelled() and task.exception() is not None
        ]
        for task in failures:
            logger.error("Task %s raised.", task.get_name(), exc_info=task.exception())
            self.peripherals.pipe_main_proc.send(
                f"Error in {task.get_name()}: {task.exception()}"
            )
        if failures:
            first = failures[0].exception()
            assert first is not None, "failures holds only tasks that raised"
            raise first
        logger.info("All bots have been stopped. Session is about to exit.")

    async def _monitor_proxy(self) -> None:
        """
        Monitor the proxy request queue.
        :return:
        """
        notifier = self.metadata["proxy_request"]
        proxy_listener = self.proxy_listener
        assert proxy_listener is not None, "__enter__ starts this task"

        def _single_cycle(cond: threading.Condition) -> None:
            with cond:  # Acquire the underlying Lock
                while not cond.wait(timeout=1):  # Release and wait for notification
                    if proxy_listener.cancelling():
                        return
                # Reaching here, we've reacquired the Lock after being notified
                key = next(
                    key
                    for key in list(self.metadata.keys())
                    if key not in self.metadata["ignored_keys"]
                )
                type_, args, kwargs = self.metadata[key]
                logger.debug("Request received from %s for %s.", key, type_)
                self.metadata[key] = getattr(self.process_manager, type_)(
                    *args, **kwargs
                )
                cond.notify_all()  # The proxy request has been processed, notify waiter

        while True:
            await asyncio.to_thread(_single_cycle, notifier)
