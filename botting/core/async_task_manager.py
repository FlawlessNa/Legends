import asyncio
import logging
import multiprocessing.connection
import time
from collections.abc import Callable

from botting.telemetry import emit_event
from botting.telemetry_events import (
    ACTION_BLOCKED,
    ACTION_CANCELS_OTHER,
    ACTION_FINISHED,
    ACTION_REQUEUED,
    ACTION_SCHEDULED,
    ACTION_SELF_CANCELLED,
    ActionCancelsOtherPayload,
    ActionFinishedPayload,
    ActionOutcome,
    ActionPayload,
)

from .action_data import ActionRequest, Updates
from .client_state import ClientStates

logger = logging.getLogger(__name__)

MAX_CONCURRENT_TASKS = 30


class AsyncTaskManager:
    """
    Main Process class for managing asynchronous tasks.
    Task priority, scheduling, and cancellations are handled here.
    """

    _event_loop_overflow = MAX_CONCURRENT_TASKS
    _throttle = 0.1

    def __init__(
        self,
        discord_pipe: multiprocessing.connection.Connection,
        client_states: ClientStates | None = None,
    ) -> None:
        """
        :param discord_pipe: Where Discord messages of the requests go.
        :param client_states: Where the priority holding each client is published
            for the Engines. Omitted, it is kept in this process only.
        """
        self.queue = asyncio.PriorityQueue()
        self.running_tasks: dict[str, ActionRequest] = {}
        self.discord_pipe = discord_pipe
        # Keyed by the task, not its name: a self-cancelling request reuses the
        # name, and its replacement is scheduled before the cancelled task's
        # done-callback runs. Keyed by name, the old task would report the new
        # one's Correlation ID and start time.
        self.started: dict[asyncio.Task, tuple[ActionRequest, float]] = {}
        #: The first exception a scheduled task raised. Set before the queue is
        #: told to stop, so the Session can say it ended in error even though
        #: `start()` - and so `SessionManager.launch` - returns normally.
        self.failure: BaseException | None = None
        self.client_states = (
            client_states if client_states is not None else ClientStates()
        )

    async def start(self) -> None:
        while True:
            await asyncio.sleep(self._throttle)
            action_request: ActionRequest = await self.queue.get()
            if action_request is None:
                logger.info("Received None from the queue. Exiting Task Manager.")
                break
            elif isinstance(action_request, BaseException):
                logger.error(
                    "Received an exception from the queue. Exiting Task Manager.",
                    exc_info=action_request,
                )
                break

            await self._process_request(action_request)
            self._check_for_event_loop_overflow()
            self._check_for_queue_overflow()

    async def _process_request(self, request: ActionRequest) -> None:
        if request.identifier in self.running_tasks and self._handle_duplicate_request(
            request
        ):
            return
        await self._handle_priority(request)

    def _handle_duplicate_request(self, request: ActionRequest) -> bool:
        """
        A request whose identifier is already running.

        A superseding one (`supersedes_itself`) updates the running task in place,
        through its `Updates`, when that task is still running: nothing is
        cancelled, nothing is scheduled, and no ``action.*`` record is written (a
        hold is superseded on every decision). Otherwise the former task is
        cancelled if the request cancels itself, and the request goes on to be
        scheduled.
        :return: Whether the running task took the request, so that nothing is
            left to schedule.
        """
        former = self.running_tasks[request.identifier]
        if request.supersedes_itself and former.updates is not None:
            assert former.task is not None  # set on the line before `updates`
            if not former.task.done():
                former.updates.supersede(request)
                return True
            # Ended, its clean-up not run yet: nothing to update or cancel.
            return False
        if request.cancels_itself:
            self._emit(ACTION_SELF_CANCELLED, request)
            # A request reaches `running_tasks` only in `_schedule_task`, on the
            # line after its task is created, so this is never None in practice.
            assert former.task is not None
            former.task.cancel()
            return False
        raise ValueError(
            f"Task {request.identifier} already exists and can't cancel itself"
        )

    def _emit(self, event_type: str, request: ActionRequest) -> None:
        """
        Emit one ``action.*`` Telemetry Record for a request Main Process is
        disposing of.

        Unconditional, unlike the text logs these records replace. Those were
        gated on a per-request ``log`` flag - severity and visibility conflated
        at the call site, which is the conflation ADR-0001 exists to undo. The
        Correlation ID rides on the request, so this is where a decision made in
        an Engine is joined to what Main Process did with it.

        :param event_type: One of the ``ACTION_*`` constants.
        :param request: The request being disposed of.
        """
        payload: ActionPayload = {
            "identifier": request.identifier,
            "priority": int(request.priority),
        }
        emit_event(request.correlation_id, event_type, payload, logger_name=logger.name)

    async def _handle_priority(self, request: ActionRequest) -> None:
        if request.priority >= self._get_priority_blocking():
            self._emit(ACTION_SCHEDULED, request)
            await self._schedule_task(request)
        elif request.requeue_if_not_scheduled:
            self._emit(ACTION_REQUEUED, request)
            # Self-inflicted delay to avoid infinite re-queueing
            asyncio.get_running_loop().call_later(1.0, self.queue.put_nowait, request)
            # await self.queue.put(request)
        else:
            self._emit(ACTION_BLOCKED, request)
            if request.callbacks:
                for cb in request.callbacks:
                    cb()

    def _get_priority_blocking(self) -> int:
        """
        :return: The highest priority of all running tasks that prevents lower priorities
        from being scheduled.
        """
        return max(
            (r.priority for r in self.running_tasks.values() if r.block_lower_priority),
            default=0,
        )

    async def _schedule_task(self, request: ActionRequest) -> None:
        for task in request.cancel_tasks:
            if task in self.running_tasks:
                cancels: ActionCancelsOtherPayload = {
                    "identifier": request.identifier,
                    "cancelled": task,
                }
                emit_event(
                    request.correlation_id,
                    ACTION_CANCELS_OTHER,
                    cancels,
                    logger_name=logger.name,
                )
                victim = self.running_tasks[task].task
                assert victim is not None  # see _handle_duplicate_request
                victim.cancel()

        if request.discord_request is not None:
            self.discord_pipe.send(request.discord_request.msg)
            if request.discord_request.img is not None:
                self.discord_pipe.send(request.discord_request.img)

        kwargs = request.kwargs
        if request.supersedes_itself:
            request.updates = Updates(request)
            kwargs = {**kwargs, "updates": request.updates}
        request.task = asyncio.create_task(
            request.procedure(*request.args, **kwargs), name=request.identifier
        )
        self.started[request.task] = (request, time.monotonic())
        request.task.add_done_callback(self._cleanup_handler)
        if request.callbacks:
            for cb in request.callbacks:
                request.task.add_done_callback(self.cb_wrapper(cb))
        self.running_tasks[request.identifier] = request
        self.client_states.running(self.running_tasks.values())

    def _cleanup_handler(self, fut: asyncio.Task) -> None:
        # Its own request, read before `_emit_finished` pops it: a request with the
        # same identifier may already have replaced it in `running_tasks`.
        request = self.started.get(fut, (None, 0.0))[0]
        self._emit_finished(fut)
        try:
            exception = fut.exception()
            if exception is None:
                self._report_result(fut, request)
            if exception:
                logger.error(
                    "Exception occurred in task %s: %s",
                    fut.get_name(),
                    exception,
                    exc_info=exception,
                )
                if self.failure is None:
                    self.failure = exception
                self.queue.put_nowait(None)
                raise exception
        except asyncio.CancelledError:
            pass
        except Exception:
            raise
        finally:
            # Only its own entry. A self-cancelling request's replacement is
            # scheduled before this runs, and an Action that ended on its own (a
            # hold whose lease ran out) can be replaced by a newer request before
            # it, too: popping by name would forget the task still running.
            name = fut.get_name()
            if request is None or self.running_tasks.get(name) is request:
                self.running_tasks.pop(name, None)
            self.client_states.running(self.running_tasks.values())

    def _emit_finished(self, fut: asyncio.Task) -> None:
        """
        Emit the one ``action.finished`` record for a task that just ended.

        Runs first in the done-callback, so it is written whatever the rest of the
        clean-up does. It must never raise: this is a done-callback, and a raise
        here would replace the task's own exception in the loop's handler.
        :param fut: The task that ended.
        """
        try:
            request, started_at = self.started.pop(fut)
            elapsed_ms = round((time.monotonic() - started_at) * 1000)
            outcome: ActionOutcome
            if fut.cancelled():
                outcome = "cancelled"
            elif fut.exception() is not None:
                outcome = "raised"
            else:
                outcome = "completed"
            payload: ActionFinishedPayload = {
                "identifier": request.identifier,
                "outcome": outcome,
                "elapsed_ms": elapsed_ms,
            }
            emit_event(
                request.correlation_id,
                ACTION_FINISHED,
                payload,
                logger_name=logger.name,
            )
        except Exception:
            logger.exception("Could not record how task %s ended.", fut.get_name())

    def _report_result(self, fut: asyncio.Task, request: ActionRequest | None) -> None:
        """
        Hand a completed procedure's return value back to the DecisionMaker that
        asked for it, through the request's ``result_callbacks``.

        Successful completion only. A cancelled or raising task reports nothing,
        deliberately: a preempted send loop delivered some prefix of its Input
        Sequence and has no return value to describe it, and the one consumer of
        this - movement recovery's Delivery Gate - wants the conservative reading
        (nothing delivered) rather than a guess.

        Callbacks are isolated from each other and from the Session: this runs in a
        done-callback, where a raise has no caller to catch it and would be swallowed
        by the event loop's exception handler instead.

        A superseding Action reports as it runs, through its `Updates`, so its end
        reports nothing more.
        :param fut: The completed task, named after its request's identifier.
        :param request: The request the task was scheduled for.
        """
        if (
            request is None
            or not request.result_callbacks
            or request.updates is not None
        ):
            return
        result = fut.result()
        for cb in request.result_callbacks:
            try:
                cb(result)
            except Exception:
                logger.exception("Result callback for %s raised.", fut.get_name())

    def _check_for_event_loop_overflow(self) -> None:
        """
        Check if the event loop has too many tasks.
        This method is only called occasionally for debugging purposes.
        """
        if len(self.running_tasks) > self._event_loop_overflow:
            logger.warning(
                "Nbr of tasks scheduled from ActionRequests in the event loop is %s.",
                len(self.running_tasks),
            )

    def _check_for_queue_overflow(self) -> None:
        """
        Check if the queue has too many tasks.
        This method is only called occasionally for debugging purposes.
        """
        if self.queue.qsize() > self._event_loop_overflow:
            logger.warning(
                "Nbr of tasks scheduled from ActionRequests in the queue is %s.",
                self.queue.qsize(),
            )

    @staticmethod
    def cb_wrapper(func: Callable[[], object]) -> Callable[[asyncio.Task], object]:
        """
        Wraps a function to be called as a callback, ignoring the Future object
        automatically passed by task.add_done_callback.
        :param func: a function.
        :return: a function.
        """

        def _wrapper(fut: asyncio.Task) -> object:
            return func()

        return _wrapper
