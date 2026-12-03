"""
The calibration bot's single DecisionMaker: it walks a checked-in Trial schedule.

This is the thin half of the framework. Every judgement - which target the loop is
aiming at, when a Trial has arrived, when it has run out of budget, what the defect
counters say - belongs to `maple.calibration.driver.TrialDriver`, which runs offline
and is checked offline. What lives here is the plumbing the driver refuses to know
about: reading the position, computing the Path, shipping the Movement Plan, and
writing the record.

**The Trials still walk with scripts.** The Movement Plan goes out as an
`ActionRequest` carrying `controller.compile_and_send`, walks included, as the
retired `Rotation` sent it. The `Pilot` holds its walks as Desired Keys and sends
only its Atomic moves this way (#709), so a Trial measures dispatch-time
compilation, the Held-Keys Ledger and the focus lock (ADR 0002) as the Pilot's
Atomic moves use them, and the physics a walk is compiled from, but not the
Pilot's held walks. A bespoke send loop here would produce numbers that describe a
system nobody runs.

The one-Action-at-a-time lock is the Pilot's Turn Gate, for its reason: a decision
cycle is a *dispatched* cycle, and a runner that decided ten times while one Action
was in flight would record ten cycles that changed nothing.

**Virtual positions, and the map by its game name** (#397). Each cycle hands the
driver `current_position`, a `Reading[VirtualPosition]` (`PositionFusion`), and the
Path is planned to the driver's target in virtual px. The schedule names its map by
game name or id, resolved through the game data catalogue and checked against the
bot's own map at start. Nothing here reads `configs/maps`.

**Samples.** While an Action is in flight a cycle cannot decide, but it still
takes the position and hands it to the driver as a sample: what the physics are
measured from (`maple/calibration/analysis.py`). A sample is the next
Observation's position (#706), so samples come at the Observation rate. One
whose read failed is recorded as unsure; it never calls the minimap's error
handler, which sends input, in the middle of the Action.

**The cycle starts on the finish** (#540). A read took 115 to 340 ms, longer
than the loop's period, so samples ran back to back, and the Action used to
end in the middle of one: the next cycle waited for that read to end before
its own began, a median 70 ms of every boundary (4.2 s of run 28's 54 s, 41 s
of run 29's 655 s). Now a cycle whose sample read would still be running when
the Action in flight is due to end (its dispatch plus the Action duration
cap) waits on the lock instead, at most as long as that read would have taken
(`_finish_near`, `_await_finish`), and decides the moment the lock is
released. The Action's last sample is the cost.

**It holds a Claim on `DESTINATION` for as long as it runs** (#441): the
driver's target is the destination, and the Path is planned to it as the
rotation's is. It reads every key it uses (ADR 0004), and plans through
`PathingProvider` (#442), whose Knobs a batch sets with `configure`.
"""

import asyncio
import dataclasses
import functools
import logging
import multiprocessing.connection
import multiprocessing.managers
import statistics
import time
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Protocol

from botting import PARENT_LOG, controller
from botting.core import ActionRequest, BotData, DecisionMaker, Key, following
from botting.screen import Reading
from botting.stop_file import request_stop
from game_data.catalogue import Catalogue
from maple.actions import priorities
from maple.calibration import (
    JsonlRecordWriter,
    RecordSink,
    ScheduleHeader,
    TrialBatch,
    TrialDriver,
    TrialSchedule,
    TrialSpecError,
    default_record_path,
    load_schedule,
)
from maple.calibration.driver import COARSE_SLACK, MINIMAP_PX
from maple.calibration.specs import schedule_map_id
from maple.model.mechanics.physics import VRPhysics
from maple.model.navigation import Point
from maple.model.world import WorldMap
from maple.screen.minimap import MINIMAP
from maple.screen.position import VirtualPosition

from .providers import (
    ACTION_DURATION,
    CALIBRATION,
    DESTINATION,
    GAME_PHYSICS,
    HANDLE,
    MAP_ID,
    MOVEMENTS,
    OBSERVATION,
    OBSERVATION_READY,
    PATH,
    POSITION,
    PROFILE_JUMP_MULTIPLIER,
    PROFILE_SPEED_MULTIPLIER,
    WORLD_MAP,
    PathingProvider,
    actionable,
    pathing,
)

logger = logging.getLogger(f"{PARENT_LOG}.{__name__}")


class TrialRunner(DecisionMaker):
    """
    Walks a `TrialSchedule` through the production decide -> compile -> send path.

    One of these is the whole calibration bot (`maple.bots.CalibrationBot`). It is
    deliberately not a `Pilot` subclass: the Pilot follows its own next target and
    never stops, and both of those are exactly what a Trial must not do. So it
    claims `DESTINATION` for its whole run, with the driver's target.
    """

    screen_readers = (MINIMAP,)
    reads = (
        HANDLE,
        MAP_ID,
        WORLD_MAP,
        OBSERVATION,
        POSITION,
        PATH,
        MOVEMENTS,
        ACTION_DURATION,
        GAME_PHYSICS,
        PROFILE_SPEED_MULTIPLIER,
        PROFILE_JUMP_MULTIPLIER,
        CALIBRATION,
    )
    steers = (DESTINATION,)
    #: Each sample is the next Observation's position.
    awaits = (OBSERVATION_READY,)
    pauses = ("maple.decision_makers.trial_runner.TrialRunner",)

    #: The default decision-loop interval, and the `decision_interval` Knob's default.
    #: Matches the retired `Rotation`'s, so an unswept batch measures what the
    #: Trials always have; the Pilot decides once per Observation instead.
    _throttle = 0.1

    #: The default Action duration cap, and the `action_duration` Knob's default.
    DEFAULT_ACTION_DURATION = 1.0

    #: How many of the latest samples time one (`_read_time`).
    READS_TIMED = 15

    #: When the Action in flight is due to end at the latest, on
    #: `time.monotonic()`: its dispatch plus the Action duration cap. `None`
    #: with none in flight, or no cap (`_await_finish`).
    _finish_due: float | None = None
    #: Whether a cycle already waited on the Action in flight.
    _waited: bool = False
    #: Seconds the latest samples took to come, newest last (`READS_TIMED`).
    _read_times: tuple[float, ...] = ()

    def __init__(
        self,
        metadata: multiprocessing.managers.DictProxy,
        data: BotData,
        pipe: multiprocessing.connection.Connection,
        trial_schedule: str = "",
        record_path: str | None = None,
        **kwargs: object,
    ) -> None:
        """
        :param trial_schedule: Name of a schedule under `configs/trials/` (or a path
            to one). Required - there is nothing for this DecisionMaker to do
            without it.
        :param record_path: Where to write the Trial record. Defaults to a
            timestamped file under `trial_records/`, which is gitignored: a record is
            measured on one machine against one client and means nothing checked in.
        """
        super().__init__(metadata, data, pipe)
        if not trial_schedule:
            raise ValueError(
                f"{self} needs a 'trial_schedule' setting naming a schedule under "
                "configs/trials/."
            )
        self._trial_schedule = trial_schedule
        self._record_path = record_path
        #: The Bot's pathing, whose Knobs each batch sets. Set by `setup()`.
        self._pathing: PathingProvider

    def setup(self) -> None:
        """
        Load the schedule, check it against the bot's map, and open the record.
        :raises TrialSpecError: The schedule's map isn't the bot's, or the bot's map
            has no minimap to read a virtual position on.
        """
        self.schedule: TrialSchedule = load_schedule(self._trial_schedule)
        self.lock = self._proxies.instance(repr(self), "Lock")
        self._pathing = pathing(self.data)
        self._assert_schedule_matches_map()
        self._last_target = self.schedule.trials[0][1].start

        path = (
            Path(self._record_path)
            if self._record_path
            else default_record_path(self.schedule.name)
        )
        self._writer: RecordSink = JsonlRecordWriter(path)
        self._driver = TrialDriver(
            self.schedule,
            self._writer,
            header=self._header(),
            coarse_slack=coarse_slack(self.read(WORLD_MAP)),
        )
        self._applied_batch: TrialBatch | None = None
        self._finished = False
        self._apply_knobs()
        logger.info(
            "%s will walk %s Trial(s) from schedule %r; recording to %s",
            self,
            len(self.schedule.trials),
            self.schedule.name,
            path,
        )

    # --- the decision cycle -------------------------------------------------------

    def holds_for_run(self) -> AbstractAsyncContextManager[object]:
        """
        Its Claim on `DESTINATION`, for as long as its loop runs: every cycle's
        Path is planned to the driver's target (`_virtual_target`).
        """
        return self.claim(
            DESTINATION,
            following(self._virtual_target),
            reason=f"Trial schedule {self.schedule.name!r}",
        )

    def on_stop(self) -> None:
        """
        Close the record out, however the decision loop ended.

        A calibration sitting usually ends by being stopped rather than by the
        schedule running out, and a cancelled loop takes the Engine down with it.
        The Supervisor calls this once the loop has stopped, by any route, which is
        what turns that into an `abandoned` outcome and a flushed file instead of a
        record that trails off mid-cycle.
        """
        self._close_record()

    async def _decide(self) -> None:
        if self._driver.finished:
            self._finish()
            return

        # One Action in flight at a time: a cycle that cannot dispatch is not a
        # decision cycle, and recording it would pad the count with nothing. Its
        # position read is a sample instead, which judges nothing.
        if not self.lock.acquire(blocking=False):
            if not self._finish_near():
                self._driver.sample(await self._sample_position(), time.monotonic())
                return
            if not await self._await_finish():
                return  # The Action outlived its cap: the next cycle samples.

        dispatched = False
        try:
            self._apply_knobs()
            began = time.monotonic()
            position = self.refresh(POSITION)
            self._timed(began)
            # The driver's target, through the Claim, before the Path to it.
            self.refresh(DESTINATION)
            self.refresh(PATH)
            self.refresh(MOVEMENTS)

            verdict = self._driver.advance(
                position,
                time.monotonic(),
                plan=self.read(MOVEMENTS) or (),
                correlation_id=self.correlation_id,
            )
            if verdict.outcome is not None:
                logger.info(
                    "%s Trial %r: %s (final error %s virtual px, %s cycles)",
                    self,
                    verdict.outcome.trial,
                    verdict.outcome.result,
                    verdict.outcome.final_error,
                    verdict.outcome.cycles,
                )
            if verdict.dispatch and self._has_movements():
                self.send(self._request())
                dispatched = True
                cap = self.read(ACTION_DURATION)
                self._finish_due = None if cap is None else time.monotonic() + cap
                self._waited = False
        finally:
            if not dispatched:
                self.lock.release()

    def _request(self) -> ActionRequest:
        """The Action the Pilot sends for an Atomic move, here for the whole Plan: a
        Movement Plan, compiled at dispatch."""
        return ActionRequest(
            f"{self}",
            controller.compile_and_send,
            ign=self.data.ign,
            requeue_if_not_scheduled=False,
            callbacks=[self.lock.release],
            args=(self.read(HANDLE), self._movement_compiler()),
        )

    # --- planning, through the Bot's pathing ----------------------------------------

    def _physics(self) -> VRPhysics:
        """The character's physics now."""
        return self._pathing.physics()

    def _has_movements(self) -> bool:
        """Whether the current Movement Plan compiles to anything."""
        return actionable(self.read(MOVEMENTS))

    def _movement_compiler(self) -> functools.partial:
        """The current Movement Plan's compile, for this decision."""
        return self._pathing.compiler(self.correlation_id)

    # --- Knobs --------------------------------------------------------------------

    def _apply_knobs(self) -> None:
        """
        Put the current batch's Knob overrides in place, once per batch, and
        whether its Paths may cast Teleport (`TrialBatch.teleport`).

        Re-checked every cycle rather than at batch boundaries only, because the
        driver decides when a batch ends and this side should not have to track it.
        Reapplying is a no-op once the batch is the one already applied.
        """
        batch = self._driver.batch
        if batch is None or batch is self._applied_batch:
            return
        knobs = batch.knobs
        # Off the *class* default, never off the value in place: a batch that sweeps
        # a Knob must not leave it swept for the next batch that does not.
        self._throttle = (
            type(self)._throttle
            if knobs.decision_interval is None
            else knobs.decision_interval
        )
        # Makes the handler again: the one held would otherwise keep the
        # previous batch's threshold (and its caches) for the rest of the run.
        self._pathing.configure(
            duration=(
                self.DEFAULT_ACTION_DURATION
                if knobs.action_duration is None
                else knobs.action_duration
            ),
            narrow_platform_threshold=knobs.precision_threshold,
            edge_departure_threshold=knobs.edge_departure_threshold,
            teleport=batch.teleport,
        )
        self._applied_batch = batch
        logger.info(
            "%s applied batch %r knobs: %s%s",
            self,
            batch.name,
            knobs.overrides(),
            "" if batch.teleport else " (planned without teleport)",
        )

    # --- Finishing ----------------------------------------------------------------

    def _finish(self) -> None:
        """
        Close the record and stop deciding.

        Idempotent: the Pause below cancels this loop at its next `await`, and
        a caller that reaches here again before then would otherwise ship another
        key-release Action.

        The direction keys are dropped through an `ActionRequest` rather than here:
        an Engine may not send input, so this mirrors `Bot.pause`'s handoff to Main
        Process. Without it a schedule ending mid-walk leaves a key down, which is a
        Held-Keys Ledger entry nobody will clear.
        """
        if self._finished:
            return
        self._finished = True
        self._writer.close()
        logger.info("%s finished schedule %r.", self, self.schedule.name)
        self.send(
            ActionRequest(
                f"{self} - Releasing movement keys",
                self._release_movement_keys,
                ign=self.data.ign,
                priority=priorities.FAILSAFE,
                requeue_if_not_scheduled=True,
                cancels_itself=True,
                args=(self.read(HANDLE),),
            )
        )
        self.pause_for_user(TrialRunner, reason=f"{self.schedule.name!r} finished")
        self._end_session()

    def _end_session(self) -> None:
        """
        Ask the Session to stop, as `Ctrl+C` does: through the stop file
        (`botting.stop_file`), which ends `SessionManager.launch` normally and
        has `__exit__` release every key and stop every process. The calibration
        bot has nothing left to do once its schedule has run, and would otherwise
        idle until stopped by hand.

        Nothing to ask when the Session did not publish its directory (a bot
        run outside a `SessionManager`).
        """
        session_dir = self.metadata.get("session_dir")
        if session_dir is None:
            return
        try:
            request_stop(Path(session_dir), f"schedule {self.schedule.name!r} finished")
        except OSError:
            logger.exception("Could not ask the Session to stop; stop it by hand.")

    def _close_record(self) -> None:
        """
        Close the file, marking whatever Trial was in flight as abandoned.

        Abandon before close, not after: `abandon` writes the outcome, and a closed
        writer would drop it. On a schedule that ran to its end this is a no-op -
        there is no Trial in flight to abandon, and the writer is already closed.
        """
        self._driver.abandon(time.monotonic())
        self._writer.close()

    @staticmethod
    async def _release_movement_keys(handle: int) -> None:
        """Called in Main Process as an ActionRequest procedure."""
        controller.release_keys(["left", "up", "down", "right"], handle)

    # --- Helpers ------------------------------------------------------------------

    def _virtual_target(self) -> Point:
        """
        Where the loop is heading, in virtual px: the driver's target, which its
        Claim on `DESTINATION` serves and the Path is planned to. Holds the last
        target once the schedule is done, so a cycle racing the shutdown still
        plans to somewhere.
        """
        target = self._driver.target
        if target is not None:
            self._last_target = target
        return float(self._last_target[0]), float(self._last_target[1])

    async def _sample_position(self) -> Reading[VirtualPosition]:
        """
        The next Observation's position, for a sample (#706). One whose read
        failed is recorded as unsure and left at that: the minimap's error
        handler, which `POSITION` calls, sends input, and an Action is in flight.
        """
        began = time.monotonic()
        try:
            observation = await self.wait_for(OBSERVATION_READY)
        finally:
            self._timed(began)
        if observation.position_failure is not None:
            return Reading.unsure(
                time.monotonic(), f"sample: {observation.position_failure}"
            )
        return observation.position

    # --- The finish ---------------------------------------------------------------

    def _finish_near(self) -> bool:
        """
        Whether a sample read now would still be running when the Action in
        flight is due to end (`_finish_due`), timed as the latest reads were
        (`_read_time`), and no cycle has waited on that Action yet.

        The loop cannot cut a read short, and a cycle that starts after one
        that outlived the Action lost the rest of that read (the module
        docstring). Once per Action: an Action that runs past its cap (a walk
        or a jump compiled to its end, #503, #515) gets its samples again
        after one wait. The Action's real end is not known here: one that
        ends short of the cap (its plan done) ends before any wait, as before.
        """
        due, read = self._finish_due, self._read_time()
        if due is None or read is None or self._waited:
            return False
        return time.monotonic() + read >= due

    async def _await_finish(self) -> bool:
        """
        Wait on the lock in a worker thread, for at most a read's time (no
        longer than the sample it replaces would have run), and take it the
        moment the Action's callback releases it; whether it was taken.

        A cycle cancelled while it waits (the DecisionMaker disabled) leaves
        the worker thread blocked on the lock; should it take it after all, it
        releases it, or no later cycle could ever take it.
        """
        read = self._read_time() or 0.0
        self._waited = True
        waiting = asyncio.ensure_future(
            asyncio.to_thread(self.lock.acquire, True, read)
        )
        try:
            return await asyncio.shield(waiting)
        except asyncio.CancelledError:
            waiting.add_done_callback(self._release_if_taken)
            raise

    def _release_if_taken(self, waiting: asyncio.Future[bool]) -> None:
        """Release the lock a wait abandoned by its cycle took after all."""
        if not waiting.cancelled() and waiting.exception() is None and waiting.result():
            self.lock.release()

    def _read_time(self) -> float | None:
        """The median of the latest position reads' times; `None` before any."""
        return statistics.median(self._read_times) if self._read_times else None

    def _timed(self, began: float) -> None:
        """Keep how long a position read begun at `began` took."""
        took = time.monotonic() - began
        self._read_times = (*self._read_times, took)[-self.READS_TIMED :]

    def _assert_schedule_matches_map(self) -> None:
        """
        A Trial's coordinates are virtual px on one map. Run against another map
        they name real places and produce a plausible-looking record of the wrong
        experiment, so this is a hard failure rather than a warning: the schedule's
        map, resolved through the catalogue, must be the bot's (`data.map_id`), and
        that map must have a minimap to read a virtual position on.
        """
        with Catalogue.latest() as catalogue:
            wanted = schedule_map_id(self.schedule, catalogue)
        loaded: int | None = self.read(MAP_ID)
        if loaded != wanted:
            where = "no known map" if loaded is None else f"map {loaded}"
            raise TrialSpecError(
                f"Schedule {self.schedule.name!r} is written against map "
                f"{self.schedule.map!r} ({wanted}), but {self.data.ign} is on {where}."
            )
        world_map = self.read(WORLD_MAP)
        if world_map is None or world_map.minimap is None:
            raise TrialSpecError(
                f"Schedule {self.schedule.name!r} needs a virtual position, and map "
                f"{wanted} has no minimap to read one on."
            )

    def _header(self) -> ScheduleHeader:
        """The record's first line (`schedule_header`)."""
        return schedule_header(self.schedule, self)


def coarse_slack(world_map: WorldMap | None) -> float:
    """How far a minimap-only position may be off the feet, on `world_map`."""
    if world_map is None or world_map.minimap is None:
        return COARSE_SLACK
    return COARSE_SLACK * world_map.minimap.scale / MINIMAP_PX


class _Reader(Protocol):
    """Who `schedule_header` reads through: a DecisionMaker declaring `HEADER_READS`."""

    def read[T](self, key: Key[T]) -> T: ...


#: The keys `schedule_header` reads, which its caller declares in its `reads`.
HEADER_READS = (
    MAP_ID,
    GAME_PHYSICS,
    PROFILE_SPEED_MULTIPLIER,
    PROFILE_JUMP_MULTIPLIER,
    CALIBRATION,
)


def schedule_header(schedule: TrialSchedule, reader: _Reader) -> ScheduleHeader:
    """
    A record's first line: the map, and the physics the sitting plans with. The
    speed and jump are the profile's (`PROFILE_SPEED_MULTIPLIER`,
    `PROFILE_JUMP_MULTIPLIER`), even on a Bot that reads them off the ability
    menu too.
    """
    calibration = reader.read(CALIBRATION)
    physics = reader.read(GAME_PHYSICS)
    return ScheduleHeader.now(
        schedule.name,
        schedule.map,
        map_id=reader.read(MAP_ID),
        physics=None if physics is None else dict(physics),
        speed_multiplier=float(reader.read(PROFILE_SPEED_MULTIPLIER)),
        jump_multiplier=float(reader.read(PROFILE_JUMP_MULTIPLIER)),
        calibration=(None if calibration is None else dataclasses.asdict(calibration)),
    )
