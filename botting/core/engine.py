import asyncio
import logging
import multiprocessing.connection
import multiprocessing.managers
import threading
from collections.abc import Callable
from dataclasses import dataclass

from botting.utilities import (
    exit_with_parent,
    install_loop_diagnostics,
    setup_child_proc_logging,
)

from .action_data import ActionRequest
from .bot import Bot
from .errors import DecisionMakerCrashed
from .loop_lag import probe_loop_lag

logger = logging.getLogger(__name__)
_DEBUG_TIMEOUT_ = None  # None to run infinitely. Otherwise, this stops the engine


@dataclass(frozen=True)
class EngineFailure:
    """
    What an Engine sends its Listener when it dies on an exception, just before
    the ``None`` every Engine sends on its way out.

    The exception travels as text, not as itself: an arbitrary exception may not
    survive pickling, and a failure that cannot be reported is one the Session
    records as ``completed``.
    """

    #: The Engine's name, as ``str(engine)`` gives it: ``Engine(<igns>)``.
    engine: str
    #: ``"<ExceptionType>: <message>"``.
    error: str
    #: The DecisionMaker whose crash ended the Engine, as its ``repr`` names it,
    #: or None when the Engine died on something else.
    decision_maker: str | None = None
    #: The window handle of each of the Engine's Bots that has one: what Main
    #: Process releases the movement keys of before the Session tears down.
    handles: tuple[int, ...] = ()


class EngineFailed(Exception):
    """
    Raised by an Engine's Listener, in Main Process, once its Engine has
    reported an ``EngineFailure``. It makes the Listener task fail, so ``launch``
    raises it and ``session.ended`` records the cause as ``error``.
    """

    def __init__(self, failure: EngineFailure) -> None:
        super().__init__(f"{failure.engine} raised {failure.error}")
        self.failure = failure


#: The commands that declare one argument, which comes right after the action:
#: the keyword the Bot method takes it as, and how to read the word. A command
#: not here declares none.
_COMMAND_ARGUMENTS: dict[str, tuple[str, Callable[[str], object]]] = {
    "replies": ("on", lambda word: word.upper() == "ON"),
}


def _find_crash(exc: BaseException) -> DecisionMakerCrashed | None:
    """The first `DecisionMakerCrashed` in `exc`, looking through `ExceptionGroup`s."""
    if isinstance(exc, DecisionMakerCrashed):
        return exc
    if isinstance(exc, BaseExceptionGroup):
        for member in exc.exceptions:
            if (found := _find_crash(member)) is not None:
                return found
    return None


class _ChildProcessEngine:
    """
    Engine methods called within a Child (spawned) Process.
    """

    def __init__(
        self,
        pipe: multiprocessing.connection.Connection,
        metadata: multiprocessing.managers.DictProxy,
        bots: list[Bot],
        barrier: threading.Barrier,
    ) -> None:
        assert multiprocessing.current_process().name != "MainProcess"
        self.pipe = pipe
        self.metadata = metadata
        self.bots = bots
        self.bot_tasks: list[asyncio.Task] = []
        self.main_listener: asyncio.Task | None = None
        self.barrier = barrier

    def __repr__(self) -> str:
        return f"{self.__class__.__name__}({', '.join([b.ign for b in self.bots])})"

    @classmethod
    def _spawn_engine(
        cls,
        pipe: multiprocessing.connection.Connection,
        metadata: multiprocessing.managers.DictProxy,
        bots: list[Bot],
        barrier: threading.Barrier,
    ) -> None:
        """
        Child Process Entry Point.
        Creates the Engine instance and starts its DecisionMakers cycles for all
        Monitors.
        :param pipe: a multiprocessing.Connection instance.
        :param metadata: a multiprocessing.Manager.dict() instance.
        :param bots: a list of Bot instances to include.
        :param barrier: a multiprocessing.Barrier instance, used to start all bots at
        the same time.
        :return:
        """
        setup_child_proc_logging(metadata["logging_queue"])
        exit_with_parent()
        engine = cls(pipe, metadata, bots, barrier)
        logger.info("%s Started.", engine)
        # None (not False) so that PYTHONASYNCIODEBUG still wins when the flag is off.
        asyncio.run(engine._cycle_forever(), debug=metadata.get("debug") or None)

    async def _cycle_forever(self) -> None:
        """
        Called within Child Process.
        Launches the DecisionMakers of all Bots.
        :return:
        """
        task = asyncio.current_task()
        assert task is not None, "asyncio.run runs this as a task"
        task.set_name(f"MainTask - {self}")
        install_loop_diagnostics(debug=bool(self.metadata.get("debug")))
        # Never awaited: it runs beside the Bots and stops with the Engine.
        lag_probe = asyncio.create_task(
            probe_loop_lag(str(self)), name=f"LoopLag - {self}"
        )
        try:
            for bot in self.bots:
                bot.child_init(self.pipe, self.barrier)
                self.bot_tasks.append(
                    asyncio.create_task(bot.start(), name=f"Bot({bot.ign})")
                )
            self.main_listener = asyncio.create_task(
                self._poll_for_updates(), name=f"MainListener - {self}"
            )
            t_done, t_pending = await asyncio.wait(
                [self.main_listener] + self.bot_tasks,
                timeout=_DEBUG_TIMEOUT_,
                return_when=asyncio.FIRST_COMPLETED,
            )
            logger.info("%s has finished waiting due to %s.", self, t_done)

            for task in t_pending:
                logger.info("%s Cancelling task %s", self, task.get_name())
                task.cancel()

            # Several tasks may complete on the same loop iteration, so every member
            # of the done set gets its exception retrieved - inspecting only the first
            # leaves the siblings' failures unretrieved, meaning invisible.
            failures = [
                task
                for task in t_done
                if not task.cancelled() and task.exception() is not None
            ]
            for task in failures:
                logger.error(
                    "%s task %s raised.",
                    self,
                    task.get_name(),
                    exc_info=task.exception(),
                )
            if failures:
                # The whole group is raised, never just .exceptions[0]: a TaskGroup
                # reports every sibling that failed alongside the first one.
                first = failures[0].exception()
                assert first is not None, "failures holds only tasks that raised"
                raise first

        except SystemExit:
            pass

        except Exception as e:
            logger.error("%s is exiting on an exception.", self, exc_info=e)
            self._report_failure(e)
            raise

        finally:
            lag_probe.cancel()
            if not self.pipe.closed:
                logger.info("%s is sending None and closing pipe", self)
                self.pipe.send(None)
            logger.info("%s Exited.", self)

    def _report_failure(self, exc: Exception) -> None:
        """
        Tell Main Process why this Engine is dying, before the ``None`` that ends
        its Listener. Never raises: it runs on the way out of a failure, which a
        raise here would replace.
        :param exc: The exception the Engine is exiting on.
        """
        try:
            if not self.pipe.closed:
                # A crash is named by what crashed, not by the group that carried it.
                crash = _find_crash(exc)
                reported = crash or exc
                self.pipe.send(
                    EngineFailure(
                        engine=str(self),
                        error=f"{type(reported).__name__}: {reported}",
                        decision_maker=crash.decision_maker if crash else None,
                        handles=self._handles(),
                    )
                )
        except Exception:
            logger.exception("%s could not report its failure.", self)

    def _handles(self) -> tuple[int, ...]:
        """The window handle of every Bot that has found its client."""
        handles: list[int] = []
        for bot in self.bots:
            handle = getattr(bot.data, "handle", None)
            if isinstance(handle, int):
                handles.append(handle)
        return tuple(handles)

    async def _poll_for_updates(self) -> None:
        """
        Parses the pipe for any updates to one BotData instance.
        :return:
        """
        while True:
            if await asyncio.to_thread(self.pipe.poll):
                data = self.pipe.recv()
                if data is None:
                    logger.info("%s received None from MainProcess. Exiting.", self)
                    break
                elif isinstance(data, str):
                    self._dispatch(data)

    def _dispatch(self, command: str) -> None:
        """
        Calls the Bot method a command string names, on the Bots it names.

        The string is ``<ACTION> [argument] <IGN>...``. A command may declare one
        argument (``_COMMAND_ARGUMENTS``), which comes right after the action;
        every word after it is an IGN, or ``All``. ``PAUSE`` and ``RESUME``
        declare none, so every word after them is an IGN.
        """
        words = command.split()
        action = words[0].lower()
        call_kwargs: dict[str, object] = {}
        rest = words[1:]
        declared = _COMMAND_ARGUMENTS.get(action)
        if declared is not None:
            name, convert = declared
            if not rest:
                logger.warning("%s: %r is missing its argument.", self, command)
                return
            call_kwargs[name] = convert(rest[0])
            rest = rest[1:]
        for bot in self.bots:
            if bot.ign in rest or rest == ["All"]:
                getattr(bot, action)(**call_kwargs)


async def _release_movement_keys(engine_name: str, handles: tuple[int, ...]) -> None:
    """
    Release the movement keys of each handle, in Main Process, by the procedure
    `Bot.pause` sends. One handle failing never keeps the others down.
    """
    for handle in handles:
        try:
            await Bot._release_movement_keys(handle)  # pyright: ignore[reportPrivateUsage] - the one release path
        except Exception:
            logger.exception(
                "Movement keys not released for %s of %s.", handle, engine_name
            )


class Engine(_ChildProcessEngine):
    """
    Lives in a ChildProcess.
    An engine instance is a container of Bot instances.
    It cycles through each Bot instance, calling their DecisionMakers one at a time.
    If any DecisionMaker triggers an ActionRequest instance, it is sent to the
    MainProcess.
    The Engine.listener() method lives within the MainProcess to monitor those
    ActionRequest instances and dispatch to TaskManager.
    """

    @classmethod
    def start(
        cls,
        pipe: multiprocessing.connection.Connection,
        metadata: multiprocessing.managers.DictProxy,
        bots: list[Bot],
        barrier: threading.Barrier,
    ) -> multiprocessing.Process:
        """
        Called from the MainProcess.
        Spawns a new process to handle all Bots associated with this Engine.
        :param pipe: a multiprocessing.Connection instance.
        :param metadata: a multiprocessing.Manager.dict() instance.
        :param bots: a list of Bot instances to include.
        :param barrier: a multiprocessing.Barrier instance, used to start all bots at
        the same time.
        :return:
        """
        assert multiprocessing.current_process().name == "MainProcess"
        process = multiprocessing.Process(
            target=cls._spawn_engine,
            name=f"Engine({', '.join([b.ign for b in bots])})",
            args=(pipe, metadata, bots, barrier),
        )
        process.start()
        return process

    @staticmethod
    def listener(
        pipe: multiprocessing.connection.Connection,
        queue: asyncio.Queue,
        engine: multiprocessing.Process,
        discord_pipe: multiprocessing.connection.Connection,
    ) -> asyncio.Task:
        """
        Called from the MainProcess.
        Creates a new asyncio.Task within MainProcess, responsible to listen to the
        Engine and relay its content to the TaskManager.
        :param pipe: a multiprocessing.Connection instance to the Engine.
        :param queue: an asyncio.Queue instance.
        :param engine: The spawned process connected at the other end of the pipe.
        :param discord_pipe: a multiprocessing.Connection instance to the Peripherals.
        :return:
        """
        assert multiprocessing.current_process().name == "MainProcess"

        async def _coro() -> None:
            # Held until the Engine's None: raised before it, the Listener would
            # send None back to an Engine still writing to the pipe.
            failure: EngineFailure | None = None
            try:
                while True:
                    if await asyncio.to_thread(pipe.poll):
                        request: ActionRequest = pipe.recv()

                        if request is None:
                            msg = f"Received None from {engine.name}. Exiting."
                            logger.info(msg)
                            break

                        elif isinstance(request, EngineFailure):
                            logger.error("%s failed: %s", engine.name, request.error)
                            failure = request
                            continue  # never on the queue: it is no request

                        elif isinstance(request, BaseException):
                            logger.error("Exception occurred in %s.", engine.name)

                            discord_pipe.send(
                                f"Exception {request} \n occurred in {engine.name}."
                            )
                            # raise request
                        elif isinstance(request, str):
                            logger.info("Received %s from %s.", request, engine.name)
                            discord_pipe.send(request)
                            continue  # never on the queue: it is no request

                        await queue.put(request)

                if failure is not None:
                    await _release_movement_keys(engine.name, failure.handles)

            except asyncio.CancelledError:
                logger.info("Listener to %s cancelled.", engine.name)

            except Exception as e:
                logger.error(
                    "Exception occurred in Listener to %s.", engine.name, exc_info=e
                )
                raise

            finally:
                if not pipe.closed:
                    logger.info("Sending None from %s listener", engine.name)
                    pipe.send(None)
                queue.put_nowait(None)

            if failure is not None:
                # `launch` logs it, tells Discord, and raises it into __exit__.
                raise EngineFailed(failure)

        return asyncio.create_task(_coro(), name=f"Listener({engine.name})")
