"""
The real-time loop's records (#699): `decision.cycle` for each slow decision
and `decision.cycles` once a second (#711), from every decision loop,
`engine.loop_lag` from each Engine's probe, and `detection.pass` from every
detection model call.

Everything is faked: no Session, no model, no client. What cannot be checked
here is their volume and cost in a live Session, nor that the probe doesn't
itself delay the loop.
"""

import asyncio
import threading
import time
from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from ultralytics.engine.results import Results

from botting.core import decision_maker as decision_maker_module
from botting.core import engine as engine_module
from botting.core import loop_lag
from botting.core.action_data import ActionRequest
from botting.core.decision_maker import DecisionMaker
from botting.core.engine import Engine
from botting.core.errors import DecisionMakerCrashed
from botting.telemetry_events import (
    DECISION_CYCLE,
    DECISION_CYCLES,
    DETECTION_PASS,
    ENGINE_LOOP_LAG,
)
from botting.visuals import in_game_visuals
from botting.visuals.in_game_visuals import InGameDetectionVisuals

Emitted = list[tuple[str, dict[str, Any], str | None]]


class _Clock:
    """Seconds only the test moves."""

    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


class _Pipe:
    def __init__(self) -> None:
        self.sent: list[object] = []

    def send(self, item: object) -> None:
        self.sent.append(item)


# --- decision.cycle --------------------------------------------------------------


class _Maker(DecisionMaker):
    """A DecisionMaker with no Session, whose decisions are the test's steps."""

    def __init__(self, *steps: Any) -> None:  # noqa: ANN401 - async callables  # pyright: ignore[reportMissingSuperCall] - no Session
        self.correlation_id = None
        self._cycles = {}
        self._cycle_window = None
        self._throttle = None
        self._logger_name = __name__
        self.data = SimpleNamespace(ign="Bot")  # pyright: ignore[reportAttributeAccessIssue] - its repr's
        self.pipe = _Pipe()  # pyright: ignore[reportAttributeAccessIssue] - a stand-in
        self.records: Emitted = []
        self._steps = iter(steps)

    def emit(
        self,
        event_type: str,
        payload: Mapping[str, Any] | None = None,
        correlation_id: str | None = None,
    ) -> None:
        self.records.append(
            (event_type, dict(payload or {}), correlation_id or self.correlation_id)
        )

    async def _decide(self) -> None:
        await next(self._steps)(self)

    def cycles(self) -> list[tuple[dict[str, Any], str | None]]:
        return [(p, cid) for kind, p, cid in self.records if kind == DECISION_CYCLE]


def _request() -> ActionRequest:
    async def nothing() -> None:
        pass

    return ActionRequest("Bot - x", nothing, ign="Bot")


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    clock = _Clock()
    monkeypatch.setattr(decision_maker_module, "time", SimpleNamespace(monotonic=clock))
    return clock


@pytest.fixture
def windows(monkeypatch: pytest.MonkeyPatch) -> Emitted:
    """Every `decision.cycles`, which goes out with no decision's Correlation ID."""
    emitted: Emitted = []
    monkeypatch.setattr(
        decision_maker_module,
        "emit_event",
        lambda cid, event_type, payload, logger_name: emitted.append(
            (event_type, dict(payload), cid)
        ),
    )
    return emitted


def _steps(clock: _Clock, *decisions: tuple[float, bool]) -> list[Any]:
    """Decisions of so many seconds each, sending an Action or not; then a stop."""

    def step(seconds: float, sends: bool) -> Any:  # noqa: ANN401 - an async callable
        async def decide(maker: _Maker) -> None:
            clock.now += seconds
            if sends:
                maker.send(_request())

        return decide

    async def stops(maker: _Maker) -> None:
        raise asyncio.CancelledError

    return [*(step(s, sends) for s, sends in decisions), stops]


def test_only_a_decision_over_50_ms_is_recorded_on_its_own(
    clock: _Clock, windows: Emitted
) -> None:
    """#711: `decision.cycle` flooded the log, one record per decision."""
    maker = _Maker(*_steps(clock, (0.012, True), (0.050, False), (0.061, True)))

    asyncio.run(maker._decision_loop("loop", maker._decide))

    [(slow, slow_id)] = maker.cycles()
    assert slow == {
        "decision_maker": "_Maker",
        "started": 100.062,
        "elapsed_ms": 61.0,
        "sent": True,
    }
    # It carries its own decision's Correlation ID, the one its request got.
    *_, request = maker.pipe.sent  # pyright: ignore[reportAttributeAccessIssue] - the stand-in's
    assert isinstance(request, ActionRequest)
    assert slow_id == request.correlation_id
    # The cancelled last decision is not recorded, and leaves nothing in flight.
    assert maker._cycles == {}
    assert windows == [], "under a second: no window yet"


def test_once_a_second_every_decision_is_summed_up(
    clock: _Clock, windows: Emitted
) -> None:
    """
    `decision.cycles`: the window closes on the first decision to end a second
    or more after it opened, and counts it; the next opens there.
    """
    decisions = [(0.010, True), (0.020, False), (0.030, False), (0.950, True)]
    maker = _Maker(*_steps(clock, *decisions, (0.004, False), (1.0, False)))

    asyncio.run(maker._decision_loop("loop", maker._decide))

    assert windows == [
        (
            DECISION_CYCLES,
            {
                "decision_maker": "_Maker",
                "cycles": 4,
                "sent": 2,
                "median_ms": 25.0,
                "max_ms": 950.0,
            },
            None,
        ),
        (
            DECISION_CYCLES,
            {
                "decision_maker": "_Maker",
                "cycles": 2,
                "sent": 0,
                "median_ms": 502.0,
                "max_ms": 1000.0,
            },
            None,
        ),
    ]
    assert [p["elapsed_ms"] for p, _ in maker.cycles()] == [950.0, 1000.0]


def test_a_slow_decision_that_raises_is_recorded_before_the_crash(
    clock: _Clock, windows: Emitted
) -> None:
    async def raises(maker: _Maker) -> None:
        clock.now += 0.5
        raise ValueError("broken")

    maker = _Maker(raises)

    with pytest.raises(DecisionMakerCrashed):
        asyncio.run(maker._decision_loop("loop", maker._decide))

    [(cycle, _)] = maker.cycles()
    assert cycle["elapsed_ms"] == 500.0
    assert cycle["sent"] is False
    assert maker.records[0][0] == DECISION_CYCLE


def test_a_send_for_a_decision_already_over_marks_no_decision(
    clock: _Clock, windows: Emitted
) -> None:
    """A task an earlier decision started sends under that decision's id."""

    async def sends_late(maker: _Maker) -> None:
        clock.now += 0.1
        maker.send(_request(), correlation_id="an earlier decision")

    async def stops(maker: _Maker) -> None:
        raise asyncio.CancelledError

    maker = _Maker(sends_late, stops)

    asyncio.run(maker._decision_loop("loop", maker._decide))

    [(cycle, _)] = maker.cycles()
    assert cycle["sent"] is False
    assert maker._cycles == {}


# --- engine.loop_lag -------------------------------------------------------------


def test_the_probe_reports_each_window_s_median_and_max_lateness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _Clock()
    emitted: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        loop_lag,
        "emit_event",
        lambda cid, event_type, payload, logger_name: emitted.append(
            (event_type, dict(payload))
        ),
    )
    # How late each sleep wakes, in seconds: two windows of 0.2 s at 0.05 s.
    late = iter([0.0, 0.01, 0.002, 0.03, 0.0, 0.0, 0.0])

    async def sleep(seconds: float) -> None:
        try:
            clock.now += seconds + next(late)
        except StopIteration:
            raise asyncio.CancelledError from None

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            loop_lag.probe_loop_lag(
                "Engine(Bot)", interval=0.05, window=0.2, clock=clock, sleep=sleep
            )
        )

    assert emitted[0] == (
        ENGINE_LOOP_LAG,
        {"engine": "Engine(Bot)", "median_ms": 6.0, "max_ms": 30.0, "samples": 4},
    )
    assert len(emitted) == 1  # the second window never filled


def test_the_engine_runs_the_probe_and_stops_it_with_itself(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probed: list[str] = []

    async def probe(engine: str) -> None:
        probed.append(engine)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            probed.append("stopped")
            raise

    monkeypatch.setattr(engine_module, "probe_loop_lag", probe)

    class _MainPipe(_Pipe):
        closed = False

        def poll(self) -> bool:
            return True

        def recv(self) -> None:
            return None  # Main Process says stop at once

    engine: Any = object.__new__(Engine)
    engine.pipe = _MainPipe()
    engine.metadata = {"debug": False}
    engine.bots = []
    engine.bot_tasks = []
    engine.main_listener = None
    engine.barrier = None

    async def run() -> None:
        await engine._cycle_forever()
        await asyncio.sleep(0)  # the cancellation reaches the probe

    asyncio.run(run())

    assert probed == ["Engine()", "stopped"]


# --- detection.pass --------------------------------------------------------------


class _Detected(InGameDetectionVisuals):
    """A visual whose model is a stand-in that returns one empty result."""

    def __init__(self) -> None:  # pyright: ignore[reportMissingSuperCall] - no model registry
        pass

    def _preprocess_img(self, image: np.ndarray) -> np.ndarray:
        return image


def test_a_model_run_and_a_cache_hit_each_record_a_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    emitted: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        in_game_visuals,
        "emit_event",
        lambda cid, event_type, payload, logger_name: emitted.append(
            (event_type, dict(payload))
        ),
    )
    image = np.zeros((40, 60, 3), np.uint8)
    runs: list[int] = []

    def model(img: np.ndarray, **kwargs: object) -> list[Results]:
        runs.append(1)
        return [Results(orig_img=img, path="", names={0: "_Detected"})]

    monkeypatch.setattr(_Detected, "detection_model", model)
    InGameDetectionVisuals.register_cache_id(4321)

    _Detected.run_detection_model(4321, image)
    _Detected.run_detection_model(4321, image)

    assert len(runs) == 1
    (kind, ran), (_, hit) = emitted
    assert kind == DETECTION_PASS
    assert ran["model"] == "_Detected"
    assert (ran["width"], ran["height"]) == (60, 40)
    assert ran["cached"] is False
    assert isinstance(ran["elapsed_ms"], float)
    assert hit == {
        "model": "_Detected",
        "width": 60,
        "height": 40,
        "cached": True,
        "elapsed_ms": None,
    }


def test_the_cache_answers_the_same_pixels_and_not_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The cache is keyed on the pixels and the threshold, compared rather than
    hashed (#721): the same array or an equal copy is a hit; one changed pixel,
    or another threshold, runs the model again.
    """
    monkeypatch.setattr(in_game_visuals, "emit_event", lambda *_, **__: None)
    runs: list[int] = []

    def model(img: np.ndarray, **kwargs: object) -> list[Results]:
        runs.append(1)
        return [Results(orig_img=img, path="", names={0: "_Detected"})]

    monkeypatch.setattr(_Detected, "detection_model", model)
    InGameDetectionVisuals.register_cache_id(4322)
    image = np.zeros((40, 60, 3), np.uint8)
    changed = image.copy()
    changed[39, 59, 2] = 1

    for shown, threshold in (
        (image, 0.5),
        (image, 0.5),
        (image.copy(), 0.5),
        (changed, 0.5),
        (changed, 0.6),
    ):
        _Detected.run_detection_model(4322, shown, threshold)

    assert len(runs) == 3


def test_two_threads_detecting_one_frame_run_the_model_once_one_after_the_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Perception's worker and a reader on the loop may detect at once (#706): the
    lock over `run_detection_model` lets one in at a time, so the second finds
    the first's result in the cache instead of running the model beside it.
    """
    monkeypatch.setattr(in_game_visuals, "emit_event", lambda *_, **__: None)
    image = np.zeros((40, 60, 3), np.uint8)
    inside: list[int] = []
    most = 0
    runs = 0
    guard = threading.Lock()

    def model(img: np.ndarray, **kwargs: object) -> list[Results]:
        nonlocal most, runs
        with guard:
            inside.append(1)
            most = max(most, len(inside))
            runs += 1
        time.sleep(0.05)
        with guard:
            inside.pop()
        return [Results(orig_img=img, path="", names={0: "_Detected"})]

    monkeypatch.setattr(_Detected, "detection_model", model)
    InGameDetectionVisuals.register_cache_id(4322)
    start = threading.Barrier(2)
    results: list[Results] = []

    def detect() -> None:
        start.wait()
        results.append(_Detected.run_detection_model(4322, image))

    threads = [threading.Thread(target=detect) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert (runs, most) == (1, 1)
    assert len(results) == 2
    assert results[0] is results[1]
