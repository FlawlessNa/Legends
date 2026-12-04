"""
Perception (#706): `PerceptionProvider` makes one Observation per frame in its
worker thread, and every key a DecisionMaker takes from the client is served
from the latest one.

The Providers are the real ones, built as `MapleBot.child_init` and assembly
build them, on stand-ins for what touches the client: the capture, the minimap
and chat readers, the position fusion, the character's and the mobs' detection.
Each stand-in counts its runs. What isn't checked here is the rate and the pass
time with the game running, nor dxcam's capture from the worker thread.
"""

import asyncio
import dataclasses
import statistics
import threading
import time
from collections import Counter
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from pytest_mock import MockerFixture

from botting.core import BotData, Providers, SignalBoard, WindowProvider, loop_lag
from botting.screen import Frame, Reading, capture
from maple.decision_makers import (
    CheckMobsStillSpawn,
    ensure_mob_still_spawn,
    mobs_hitting,
    perception,
)
from maple.decision_makers.perception import Observation
from maple.decision_makers.providers import (
    FRAME,
    MINIMAP_READING,
    OBSERVATION,
    OBSERVATION_READY,
    ON_SCREEN_POSITION,
    POSITION,
    CharacterProvider,
    ClientProvider,
    MapProvider,
    MinimapProvider,
    MinimapRecovery,
    MobsProvider,
    PerceptionProvider,
    ScreenReadersProvider,
)
from maple.decision_makers.providers import minimap as minimap_provider
from maple.decision_makers.providers.perception import (
    _Pass,  # pyright: ignore[reportPrivateUsage]
)
from maple.decision_makers.providers.sources import hunting_area, smart
from maple.screen.position import Fusion, PositionSource, VirtualPosition
from maple.telemetry_events import PERCEPTION_RATE, PerceptionRatePayload

HANDLE = 7
SIZE = (400, 300)
#: Where the stand-in fusion places the character, while it can.
HERE = (120.0, 40.0)
#: The mob every frame shows, and our character's box, both in client px.
MOB = (10, 10, 30, 40)
OURS = (190, 100, 210, 160)


class _Capture:
    """
    The client's capture: a new frame at each grab. When `gated`, each grab
    waits for a `step`, so a test makes one Observation at a time.
    """

    def __init__(self, *, gated: bool) -> None:
        self.gated = gated
        self.allowed = threading.Semaphore(0)
        self.grabs = 0

    def step(self, passes: int = 1) -> None:
        for _ in range(passes):
            self.allowed.release()

    def grab(self, handle: int) -> Frame:
        if self.gated and not self.allowed.acquire(timeout=5):
            raise TimeoutError("no step came")
        self.grabs += 1
        pixels = np.zeros((SIZE[1], SIZE[0], 3), np.uint8)
        return Frame(pixels, SIZE, time.monotonic(), True, True)


class _Senses:
    """What reads a frame, each a stand-in that counts its runs in `ran`."""

    def __init__(self, delay: float = 0.0) -> None:
        self.ran: Counter[str] = Counter()
        #: Seconds each mob detection takes: a model's run.
        self.delay = delay
        #: Whether the fusion places the character; else it raises for recovery.
        self.places = True
        #: Our box, as the character's detection finds it; None: not found.
        self.ours: tuple[int, ...] | None = OURS
        self.last: Fusion | None = None

    # The minimap's reader.
    def read(self, frame: Frame, minimap: Any = None) -> Any:  # noqa: ANN401 - a reader's or the fusion's
        if minimap is None:
            self.ran["minimap"] += 1
            return Reading.unsure(frame.captured_at, "a stand-in minimap")
        self.ran["fusion"] += 1
        self.last = (
            Fusion(
                Reading.read(VirtualPosition(*HERE, PositionSource.FUSED), 0.0),
                minimap=(1, 1),
            )
            if self.places
            else Fusion(Reading.unsure(frame.captured_at, "minimap absent"))
        )
        return self.last

    # The chat's reader.
    def region(self, frame: Frame) -> None:
        self.ran["chat"] += 1

    # The character's detection, when the fusion chose no box.
    def get_onscreen_position(
        self, *args: object, **kwargs: object
    ) -> tuple[int, ...] | None:
        self.ran["character"] += 1
        return self.ours

    # The mob's detection.
    def get_onscreen_mobs(
        self, *args: object, **kwargs: object
    ) -> list[tuple[int, ...]]:
        self.ran["mobs"] += 1
        time.sleep(self.delay)
        return [MOB]


class _Proxies:
    def instance(self, key: str, primitive_type: str) -> object:
        return getattr(threading, primitive_type)()


class _Waiter:
    """Who waits for the next Observation: as a DecisionMaker declares it."""

    awaits = (OBSERVATION_READY,)


class _Rig:
    """A Bot's Providers on the stand-ins, perception and the minimap built."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        mocker: MockerFixture,
        *,
        gated: bool = False,
        delay: float = 0.0,
    ) -> None:
        self.capture = _Capture(gated=gated)
        monkeypatch.setattr(capture, "_source", self.capture)
        mocker.patch.object(minimap_provider, "ensure_minimap_displayed")
        self.emitted: list[tuple[str, Any]] = []
        monkeypatch.setattr(
            PerceptionProvider,
            "emit",
            lambda _, kind, payload=None: self.emitted.append((kind, payload)),
        )
        self.senses = senses = _Senses(delay)
        self.data = data = BotData("Tester")
        self.board = SignalBoard(time.monotonic)
        providers = Providers(data, mocker.Mock(), _Proxies(), {}, signals=self.board)  # pyright: ignore[reportArgumentType] - stand-ins
        providers.add(WindowProvider, handle=HANDLE)
        providers.add(ScreenReadersProvider, sprites=None, minimap=senses, chat=senses)
        world = SimpleNamespace(
            id=1,
            name=None,
            street=None,
            minimap=object(),
            rope_at=lambda _: None,
            platform_at=lambda _: object(),
        )
        providers.add(MapProvider, map_id=1, world_map=world, position_fusion=senses)
        providers.add(CharacterProvider, character_class=lambda *_: senses)
        monkeypatch.setattr(MobsProvider, "_mobs", lambda _: (senses,))
        providers.add(MobsProvider)
        providers.add(ClientProvider, chat_keys={})
        if gated:
            self.capture.step()  # the first Observation, made at setup
        providers.ensure(MinimapProvider)
        [self.provider] = [p for p in providers if isinstance(p, PerceptionProvider)]

    def reads(self) -> None:
        """What DecisionMakers read between Observations, and the helpers'
        callers: each, three times."""
        check = object.__new__(CheckMobsStillSpawn)
        check.data = self.data
        for _ in range(3):
            self.data.read(FRAME)
            self.data.read(POSITION)
            self.data.read(ON_SCREEN_POSITION)
            self.data.read(OBSERVATION)
            self.data.read(MINIMAP_READING)
            check._mob_count()  # pyright: ignore[reportPrivateUsage]

    async def next_observation(self) -> Observation:
        return await self.board.wait_for(OBSERVATION_READY, by=_Waiter())


@pytest.fixture
def released() -> Iterator[list[_Rig]]:
    """Rigs whose gated worker is let go at the end, so no thread waits on."""
    rigs: list[_Rig] = []
    yield rigs
    for rig in rigs:
        rig.capture.gated = False
        rig.capture.step(2)


# --- one pass per frame ---------------------------------------------------------


def test_n_observations_run_each_model_n_times_and_reads_between_run_none(
    monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture, released: list[_Rig]
) -> None:
    rig = _Rig(monkeypatch, mocker, gated=True)
    released.append(rig)
    once = {"minimap": 1, "fusion": 1, "chat": 1, "character": 1, "mobs": 1}
    assert rig.senses.ran == once, "the first Observation, at setup"

    async def scenario() -> None:
        task = asyncio.create_task(rig.provider.run())
        try:
            for n in range(2, 6):
                rig.capture.step()
                made = await rig.next_observation()
                assert rig.data.read(OBSERVATION) is made
                rig.reads()
                assert rig.senses.ran == {kind: n for kind in once}
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


def test_the_detection_helpers_callers_take_the_observations_mobs() -> None:
    """Only perception detects mobs: the four that did take its Observation."""
    for module in (mobs_hitting, hunting_area, smart, ensure_mob_still_spawn):
        assert not hasattr(module, "get_mobs_positions_in_img"), module.__name__
    assert hasattr(perception, "get_mobs_positions_in_img")


def test_the_keys_are_served_from_the_latest_observation(
    monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture
) -> None:
    rig = _Rig(monkeypatch, mocker)
    made = rig.data.read(OBSERVATION)

    assert rig.data.read(FRAME) is made.frame
    assert rig.data.read(ON_SCREEN_POSITION) == OURS
    assert rig.data.read(POSITION) == made.position
    assert made.position.value is not None
    assert (made.position.value.x, made.position.value.y) == HERE
    assert [mob.box for mob in made.mobs] == [MOB]


# --- off the event loop ---------------------------------------------------------


def test_a_200_ms_model_leaves_the_loop_lag_under_20_ms(
    monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture
) -> None:
    """The median of the probe's per-second medians (`botting/core/loop_lag.py`)."""
    rig = _Rig(monkeypatch, mocker, delay=0.2)
    lags: list[dict[str, Any]] = []
    monkeypatch.setattr(
        loop_lag,
        "emit_event",
        lambda _cid, _kind, payload, **_: lags.append(dict(payload)),
    )

    async def scenario() -> None:
        tasks = [
            asyncio.create_task(rig.provider.run()),
            asyncio.create_task(loop_lag.probe_loop_lag("Engine()")),
        ]
        await asyncio.sleep(3.3)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(scenario())

    assert len(lags) >= 3
    assert statistics.median(lag["median_ms"] for lag in lags) < 20
    assert rig.senses.ran["mobs"] >= 10, "the model kept running meanwhile"


# --- refresh and publish --------------------------------------------------------


def test_a_refresh_of_the_frame_waits_for_one_captured_after_the_call(
    monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture
) -> None:
    rig = _Rig(monkeypatch, mocker)
    before = rig.data.read(OBSERVATION)
    called = time.monotonic()

    frame = rig.data.refresh(FRAME)

    assert frame.captured_at >= called
    made = rig.data.read(OBSERVATION)
    assert made is not before
    assert made.frame is frame
    announced = rig.board.last(OBSERVATION_READY, by=_Waiter())
    assert announced is not None
    assert announced.payload is made


def test_an_observation_older_than_the_one_served_is_not_published(
    monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture
) -> None:
    """A refresh may serve a newer one while the task's pass was running."""
    rig = _Rig(monkeypatch, mocker)
    served = rig.data.read(OBSERVATION)
    older = dataclasses.replace(
        served,
        frame=dataclasses.replace(served.frame, captured_at=served.captured_at - 1),
    )
    announced = rig.board.last(OBSERVATION_READY, by=_Waiter())

    rig.provider._publish(_Pass(older, 0.01, {}, 0.0))  # pyright: ignore[reportPrivateUsage]

    assert rig.data.read(OBSERVATION) is served
    assert rig.board.last(OBSERVATION_READY, by=_Waiter()) is announced


# --- a failed position read --------------------------------------------------------


def test_a_failed_read_is_returned_and_recovered_only_when_position_is_read(
    monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture
) -> None:
    """
    The worker acts on nothing: its Observation carries why the read failed,
    and a read of `POSITION` on the loop hands it to `MinimapRecovery`, as a
    failed read always has.
    """
    rig = _Rig(monkeypatch, mocker)
    recoveries: list[int] = []

    def recover() -> None:  # shows the minimap again, as the recovery does
        recoveries.append(1)
        rig.senses.places = True
        rig.data.refresh(MINIMAP_READING)

    mocker.patch.object(MinimapRecovery, "__call__", side_effect=recover)
    rig.senses.places = False

    failed = rig.data.refresh(OBSERVATION)

    assert failed.position_failure is not None
    assert "minimap absent" in failed.position_failure
    assert recoveries == []
    position = rig.data.read(POSITION)
    assert recoveries == [1]
    assert position.value is not None
    assert (position.value.x, position.value.y) == HERE


# --- perception.rate --------------------------------------------------------------


def test_perception_rate_sums_up_each_second(
    monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture
) -> None:
    rig = _Rig(monkeypatch, mocker, delay=0.02)

    async def scenario() -> None:
        task = asyncio.create_task(rig.provider.run())
        await asyncio.sleep(1.3)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())

    rates = [payload for kind, payload in rig.emitted if kind == PERCEPTION_RATE]
    assert len(rates) == 1
    [rate] = rates
    assert set(rate) == set(PerceptionRatePayload.__annotations__)
    assert rate["observations"] >= 10
    assert rate["with_mobs"] == rate["observations"]
    # The first window's first Observation has none before it.
    assert len(rate["gaps_ms"]) == rate["observations"] - 1
    assert all(gap >= 20 for gap in rate["gaps_ms"])
    assert 20 <= rate["pass_median_ms"] <= rate["pass_max_ms"]
    assert rate["age_median_ms"] <= rate["age_max_ms"]
    # Each stage of a pass, and the mobs' 20 ms model among them (#721).
    assert list(rate["stage_median_ms"]) == ["capture", *perception.STAGES]
    assert 20 <= rate["stage_median_ms"]["mobs"] <= rate["stage_max_ms"]["mobs"]
    assert set(rate["wait_median_ms"]) == set(rate["wait_max_ms"]) == {"worker", "loop"}


# --- the last box found -------------------------------------------------------------


def test_the_last_box_found_is_kept_when_nothing_reads_it(
    monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture, released: list[_Rig]
) -> None:
    """
    `MobsHitting` and the smart source fall back on `peek(ON_SCREEN_POSITION)`
    when an Observation has no box, and only peek it: each Observation's box
    is kept as it is published, by the task or by a refresh.
    """
    rig = _Rig(monkeypatch, mocker, gated=True)
    released.append(rig)
    here = (50, 60, 70, 120)
    refreshed = (300, 60, 320, 120)
    # By refreshes: not the setup pass's box, then none.
    rig.capture.step(2)
    rig.senses.ours = refreshed
    rig.data.refresh(FRAME)
    rig.senses.ours = None
    rig.data.refresh(FRAME)
    assert rig.data.read(OBSERVATION).on_screen is None
    assert rig.data.peek(ON_SCREEN_POSITION) == refreshed

    # By the task.
    async def scenario() -> None:
        task = asyncio.create_task(rig.provider.run())
        try:
            rig.senses.ours = here
            rig.capture.step()
            assert (await rig.next_observation()).on_screen == here
            rig.senses.ours = None
            rig.capture.step()
            assert (await rig.next_observation()).on_screen is None
            assert rig.data.peek(ON_SCREEN_POSITION) == here
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())
