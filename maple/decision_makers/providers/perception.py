"""
Perception: the latest Observation, made off the event loop (#706).

`PerceptionProvider` makes an Observation (`maple.decision_makers.perception`)
from each new frame, in its own worker thread, and publishes it on the loop:
`OBSERVATION` holds it, `OBSERVATION_READY` announces it, and `FRAME` and
`ON_SCREEN_POSITION` are served from it. `MinimapProvider` serves `POSITION`
from it too. Reading any of them runs no model and captures nothing.

Assembly builds it for every Bot whose DecisionMakers read one of those keys,
or a key whose Provider needs them; its Bot runs its task (`run`) beside the
DecisionMakers until the Bot ends.
"""

import asyncio
import concurrent.futures
import statistics
import time
from dataclasses import dataclass, field
from typing import Any

from botting.core import HANDLE, DecisionMaker, Key, Provider, Signal
from botting.screen import Frame, frame_source
from maple.decision_makers.perception import (
    Observation,
    OnScreenBox,
    PositionReader,
    Senses,
    perceive,
)
from maple.telemetry_events import PERCEPTION_RATE, PerceptionRatePayload

from .character import CHARACTER
from .map import POSITION_FUSION, WORLD_MAP
from .mobs import MOBS
from .screen_readers import CHAT_READER, MINIMAP_READER

#: Announced with each new Observation, once it is served.
OBSERVATION_READY: Signal[Observation] = Signal("observation_ready")


@dataclass(frozen=True)
class _Pass:
    """
    One Observation as the worker made it, and how long that took.

    :ivar observation: The Observation.
    :ivar took: Seconds from the capture's start to the Observation.
    :ivar stages: Seconds each stage of it took: the capture, then
        `perceive`'s.
    :ivar waited: Seconds it waited for the worker once asked for: a pass
        already running there, for the task's or a refresh's.
    :ivar ended: When it was made, on `time.monotonic()`; its wait for the
        loop to publish it is counted from there.
    """

    observation: Observation
    took: float
    stages: dict[str, float]
    waited: float
    ended: float = field(default_factory=time.monotonic)


class PerceptionProvider(Provider):
    """
    Serves `OBSERVATION`, `FRAME` and `ON_SCREEN_POSITION`, and announces
    `OBSERVATION_READY` for each new Observation.

    **One worker thread** makes every Observation: its task's, one after the
    other, and those a `refresh` asks for. So the position fusion, the
    on-screen continuity and `PositionReader`'s timers are only ever touched
    from that thread, and the worker writes nothing to `BotData` and sends
    nothing.

    **Its task** asks the worker for the next Observation as soon as the last
    is published, and publishes it on the loop. A frame that repeats the last
    one (the screen didn't change) is not looked at again: the worker waits
    `IDLE` and captures again, for up to `REPEAT_LIMIT`.

    **A `refresh`** of `OBSERVATION`, or of a key that follows it (`FRAME`,
    `ON_SCREEN_POSITION`, `POSITION`), waits on the loop for an Observation
    the worker makes from a frame captured after the call, and publishes it.
    It blocks the loop for the pass in flight and its own, so a decision loop
    reads the latest, or awaits one with `fresh_observation` (#721): only a
    synchronous update or predicate, run right after its own key, still
    refreshes.

    **Each Observation's box is kept** in `ON_SCREEN_POSITION` as it is
    published, found or not, so `peek(ON_SCREEN_POSITION)` is the last box
    found even when nothing reads the key: the fallback of the Pilot's hitting and
    the smart source when an Observation has none.

    **A Pause does not stop it.** The task runs beside the Supervisor, so a
    paused Bot still captures and runs the models; it sends nothing.
    """

    needs = (
        HANDLE,
        CHARACTER,
        MOBS,
        WORLD_MAP,
        POSITION_FUSION,
        MINIMAP_READER,
        CHAT_READER,
    )
    announces = (OBSERVATION_READY,)

    #: Seconds the worker waits before capturing again, after a frame that
    #: repeats the last one.
    IDLE = 0.005
    #: Seconds a repeated frame is waited past: an unchanged screen is still
    #: looked at this often.
    REPEAT_LIMIT = 0.25
    #: Seconds the task rests after a frame that can't be trusted (the client
    #: not in front, minimised, or the capture failing), before the next one.
    UNTRUSTED_REST = 0.1
    #: Seconds of Observations one `perception.rate` record sums up.
    RATE_WINDOW = 1.0

    def __init__(self, *args: Any, **settings: object) -> None:  # noqa: ANN401 - Provider's own
        super().__init__(*args, **settings)
        #: The one thread every Observation is made in.
        self._worker = concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix=f"Perception({self.data.ign})"
        )
        #: What reads the frames. Set by `setup()`.
        self._senses: Senses
        #: The last Observation the worker made. Only the worker touches it.
        self._made: Observation | None = None
        #: What the current `perception.rate` window has seen, on the loop.
        self._window = _RateWindow(time.monotonic())

    def setup(self) -> None:
        """Makes the first Observation, then registers the keys served from it."""
        world_map = self.read(WORLD_MAP)
        fusion = self.read(POSITION_FUSION)
        has_minimap = world_map is not None and world_map.minimap is not None
        self._senses = Senses(
            handle=self.read(HANDLE),
            emit=self.emit,
            mobs=tuple(self.read(MOBS)),
            minimap=self.read(MINIMAP_READER),
            chat=self.read(CHAT_READER),
            world_map=world_map,
            fusion=fusion,
            position=(
                PositionReader(self, self.emit, fusion=lambda: fusion)
                if has_minimap
                else None
            ),
            character=self.read(CHARACTER),
        )
        self.register(OBSERVATION, self._fresh)
        self.register(FRAME, lambda: self.read(OBSERVATION).frame, follows=OBSERVATION)
        self.register(
            ON_SCREEN_POSITION,
            lambda: self.read(OBSERVATION).on_screen,
            follows=OBSERVATION,
        )

    # --- the task ----------------------------------------------------------------

    async def run(self) -> None:
        """Make the next Observation as soon as the last is published, for ever."""
        loop = asyncio.get_running_loop()
        try:
            while True:
                made = await loop.run_in_executor(
                    self._worker, self._next, time.monotonic()
                )
                self._publish(made)
        finally:
            self._worker.shutdown(wait=False, cancel_futures=True)

    def _next(self, asked: float) -> _Pass:
        """In the worker: the next Observation, after a rest if the last frame
        couldn't be trusted."""
        last = self._made
        if last is not None and not last.frame.ok:
            time.sleep(self.UNTRUSTED_REST)
        return self._pass(asked)

    def _fresh(self) -> Observation:
        """
        `OBSERVATION`'s update: an Observation of a frame captured now, made by
        the worker while the loop waits, and announced.
        """
        made = self._worker.submit(self._pass, time.monotonic()).result()
        self._keep_box(made.observation)
        self._record(made)
        if self._signals is not None:  # a Provider built alone has none
            self.announce(OBSERVATION_READY, made.observation)
        return made.observation

    def _pass(self, asked: float) -> _Pass:
        """
        In the worker: capture a new frame and perceive it, timing each stage.

        :param asked: When the pass was asked for, on `time.monotonic()`.
        """
        began = time.monotonic()
        clock = time.perf_counter()
        frame = self._capture()
        stages = {"capture": time.perf_counter() - clock}
        made = perceive(frame, self._senses, self._made, stages)
        self._made = made
        return _Pass(made, time.perf_counter() - clock, stages, began - asked)

    def _capture(self) -> Frame:
        """In the worker: a frame that isn't the last one again, unless the
        screen stays unchanged for `REPEAT_LIMIT`."""
        source, handle = frame_source(), self._senses.handle
        last = self._made
        frame = source.grab(handle)
        if last is None:
            return frame
        until = time.monotonic() + self.REPEAT_LIMIT
        while _repeats(frame, last.frame) and time.monotonic() < until:
            time.sleep(self.IDLE)
            frame = source.grab(handle)
        return frame

    def _publish(self, made: _Pass) -> None:
        """On the loop: serve and announce `made`, unless a refresh served a
        newer one meanwhile."""
        observation = made.observation
        current = self.data.peek(OBSERVATION)
        if current is not None and current.captured_at > observation.captured_at:
            return
        self.store(OBSERVATION, observation)
        self._keep_box(observation)
        self._record(made)
        self.announce(OBSERVATION_READY, observation)

    def _keep_box(self, made: Observation) -> None:
        """
        On the loop: `made`'s box in `ON_SCREEN_POSITION`'s history, so its
        last known value is the last box found. Not yet at setup, before the
        key is registered: its first read takes the first Observation's.
        """
        if self.data.is_provided(ON_SCREEN_POSITION):
            self.store(ON_SCREEN_POSITION, made.on_screen)

    # --- perception.rate -----------------------------------------------------------

    def _record(self, made: _Pass) -> None:
        """On the loop, as `made` is published: count it in the window, and
        emit the window once it is over."""
        now = time.monotonic()
        observation = made.observation
        window = self._window
        if window.last_at is not None:
            window.gaps.append(observation.captured_at - window.last_at)
        window.last_at = observation.captured_at
        window.passes.append(made.took)
        window.ages.append(now - observation.captured_at)
        window.with_mobs += bool(observation.mobs)
        for stage, seconds in made.stages.items():
            window.stages.setdefault(stage, []).append(seconds)
        window.waits["worker"].append(made.waited)
        window.waits["loop"].append(now - made.ended)
        if now - window.since >= self.RATE_WINDOW:
            self.emit(PERCEPTION_RATE, window.payload())
            self._window = _RateWindow(now, last_at=observation.captured_at)


class _RateWindow:
    """The Observations of one `perception.rate` window."""

    def __init__(self, since: float, last_at: float | None = None) -> None:
        self.since = since
        #: The last Observation's `captured_at`, the window before's included.
        self.last_at = last_at
        self.gaps: list[float] = []
        self.passes: list[float] = []
        self.ages: list[float] = []
        self.with_mobs = 0
        self.stages: dict[str, list[float]] = {}
        self.waits: dict[str, list[float]] = {"worker": [], "loop": []}

    def payload(self) -> PerceptionRatePayload:
        return {
            "observations": len(self.passes),
            "gaps_ms": [round(gap * 1000) for gap in self.gaps],
            "pass_median_ms": _ms(statistics.median(self.passes)),
            "pass_max_ms": _ms(max(self.passes)),
            "age_median_ms": _ms(statistics.median(self.ages)),
            "age_max_ms": _ms(max(self.ages)),
            "with_mobs": self.with_mobs,
            "stage_median_ms": _medians(self.stages),
            "stage_max_ms": _maxima(self.stages),
            "wait_median_ms": _medians(self.waits),
            "wait_max_ms": _maxima(self.waits),
        }


def _ms(seconds: float) -> float:
    return round(seconds * 1000, 1)


def _medians(times: dict[str, list[float]]) -> dict[str, float]:
    return {name: _ms(statistics.median(each)) for name, each in times.items()}


def _maxima(times: dict[str, list[float]]) -> dict[str, float]:
    return {name: _ms(max(each)) for name, each in times.items()}


def _repeats(frame: Frame, last: Frame) -> bool:
    """Whether `frame` is `last` again: a copy of an unchanged screen."""
    return not frame.fresh and frame.captured_at <= last.captured_at


async def fresh_observation(decider: DecisionMaker) -> Observation:
    """
    An Observation of what the screen shows after this call, as `refresh(FRAME)`
    gives, awaited while the loop runs (#721): the first captured after it, or
    else the second announced after it. For a decision that must see the effect
    of what it just did; one that polls reads the latest (`OBSERVATION`,
    `FRAME`).

    The second announced is always of a grab made after this call, since the
    pass that made it began after it: when it repeats the last frame, which
    keeps its old `captured_at`, the screen had not changed by then. Waiting
    for a newer `captured_at` instead would wait for ever on a client that
    shows no new frame (review of #725), so this waits two passes at most.

    `decider` reads `OBSERVATION` and awaits `OBSERVATION_READY`.
    """
    since = time.monotonic()
    latest = decider.peek(OBSERVATION)
    if latest is None or latest.captured_at < since:
        latest = await decider.wait_for(OBSERVATION_READY)
        if latest.captured_at < since:
            latest = await decider.wait_for(OBSERVATION_READY)
    return latest


#: The latest Observation: what every DecisionMaker takes from the client.
OBSERVATION: Key[Observation] = Key("observation", PerceptionProvider)
#: What the client shows: the latest Observation's frame.
FRAME: Key[Frame] = Key("frame", PerceptionProvider)
#: The character's box on the client (x1, y1, x2, y2), in client pixels, from
#: the latest Observation; None when it was not found.
ON_SCREEN_POSITION: Key[OnScreenBox | None] = Key(
    "on_screen_position", PerceptionProvider
)
