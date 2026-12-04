"""
The Pilot (#709, #710): one decision per Observation, walks as held keys, atomic
moves as Input Sequences, casts at once, replans only for a reason.

A decision runs on a real `PathingProvider` over a fixture map (the lab's
physics), with stand-ins for what is not the Pilot's: the Observations, the
targeting policy (a Target the test sets), the client state Main publishes (a
dict), and Main itself, whose part a test plays by hand: the hold's reports, an
atomic move's end. No game client, no Manager, no Main Process.

What these cannot show is the client: whether walks and corrections look smooth,
the lease against real Observation gaps, a potion or rebuff between hold Steps.
"""

import asyncio
import statistics
import threading
import time
from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any

import pytest
from pytest_mock import MockerFixture

from botting import controller
from botting.controller import HoldReport
from botting.core import (
    ActionRequest,
    BotData,
    TurnGate,
    action_names,
    loop_lag,
)
from botting.core.client_state import state_key
from botting.core.data_keys import resolve_providers
from botting.core.supervisor import resolve_cancels
from botting.screen import Reading
from maple.actions import priorities
from maple.decision_makers.hitting import send_cast
from maple.decision_makers.perception import SeenMob
from maple.decision_makers.pilot import (
    LEASE_MAX,
    LEASE_MIN,
    Pilot,
)
from maple.decision_makers.providers import (
    DESTINATION,
    FACING,
    MINIMAP_SHOWN,
    MOVEMENTS,
    OBSERVATION_READY,
    PATH,
    AttacksProvider,
    DestinationProvider,
    Facing,
    MinimapProvider,
    PathingProvider,
    Target,
)
from maple.decision_makers.recovery import MovementRecovery, escalation_classes
from maple.model.world import WorldMap
from maple.movement_recovery import Reaction, Rung, Symptom
from maple.screen.position import PositionSource, VirtualPosition
from maple.telemetry_events import (
    COMBAT_IN_REACH,
    COMBAT_MOBS_HIT,
    MOVEMENT_PLAN_STARTED,
    PILOT_KEYS,
    PILOT_REPLANNED,
    RECOVERY_STUCK_DETECTED,
)
from tests.test_maple.movement_lab import corpus
from tests.test_maple.movement_lab.fixture_maps import (
    jump_gap,
    ladder_climb,
    walk_corridor,
)
from tests.test_maple.serving import Proxies, observed, override, pathing
from tests.test_maple.test_hitting import CHARACTER_BOX, SWORDSMAN, left_mob

IGN = "Tester"
HOLD = f"Pilot({IGN}) hold"
CAST = f"Pilot({IGN}) cast"
#: One long floor: 0 to 300 at y 0, a slope, 400 to 700 at y -20.
CORRIDOR = WorldMap.from_map_data(walk_corridor())
#: Three platforms 200 px wide, 35 px apart: 0-200, 235-435, 470-670, at y 0.
GAPS = WorldMap.from_map_data(jump_gap())
#: A floor at y 0 and a shelf at y -500 from x 200 to 500, joined by a ladder at
#: x 300 whose top is 2 px under the shelf.
LADDER = WorldMap.from_map_data(ladder_climb())
#: Seconds between two Observations, unless a test says otherwise.
GAP = 0.1


@pytest.fixture(autouse=True)
def key_binds(mocker: MockerFixture) -> None:
    """A Reflex jumps with the profile's jump key: the stand-in's."""
    mocker.patch(
        "maple.decision_makers.recovery.controller.key_binds",
        return_value={"jump": "space"},
    )


class _Pilot:
    """
    A Pilot past `setup()`, on `world`, with what it sends, records and plans
    kept, and Main played by hand.
    """

    def __init__(
        self,
        world: WorldMap,
        here: tuple[float, float],
        target: Target,
        *,
        plan_delay: float = 0.0,
    ) -> None:
        self.here: tuple[float, float] | None = here
        self.target = target
        self.at = 100.0
        self.now = 1000.0
        self.metadata: dict[str, Any] = {}
        self.sent: list[ActionRequest] = []
        self.events: list[tuple[str, dict[str, Any]]] = []
        data = BotData(IGN)
        self.planner = pathing(
            world,
            self._reading,
            data=data,
            game_physics=corpus.LAB_PHYSICS_VALUES,
            position_threshold=1e-9,
        )
        data.movement_handler.graph(self.planner.physics())
        override(data, DESTINATION, update_function=lambda: self.target.point)
        data.provide(MINIMAP_SHOWN, object.__new__(MinimapProvider), lambda: True)
        data.provide(FACING, object.__new__(AttacksProvider), lambda: Facing.CLOSEST)
        self.data = data
        self.plans: list[float] = []
        #: Each plan's start and end, on `time.perf_counter`.
        self.spans: list[tuple[float, float]] = []
        planned = self.planner.plan

        def plan(start: Any, point: Any) -> Any:  # noqa: ANN401 - the Provider's own
            began = time.perf_counter()
            self.plans.append(began)
            if plan_delay:
                time.sleep(plan_delay)
            try:
                return planned(start, point)
            finally:
                self.spans.append((began, time.perf_counter()))

        self.planner.plan = plan  # pyright: ignore[reportAttributeAccessIssue] - traced

        pilot = Pilot(self.metadata, data, self)  # pyright: ignore[reportArgumentType] - the pipe is this
        pilot.emit = self._emit  # pyright: ignore[reportAttributeAccessIssue] - recorded
        pilot._clock = lambda: self.now  # pyright: ignore[reportPrivateUsage]
        pilot.gate = TurnGate(threading.Lock())
        pilot._pathing = self.planner  # pyright: ignore[reportPrivateUsage]
        pilot._destination = _Destination(self)  # pyright: ignore[reportAttributeAccessIssue, reportPrivateUsage]
        pilot._recovery.setup(Proxies(), escalation_classes())  # pyright: ignore[reportArgumentType, reportPrivateUsage]
        pilot._recovery._recovery_starts_at = -1e9  # pyright: ignore[reportPrivateUsage] - no grace
        pilot.correlation_id = "decision"
        self.pilot = pilot

    # --- what the Pilot is handed --------------------------------------------------

    def send(self, request: ActionRequest) -> None:
        """The pipe to Main."""
        self.sent.append(request)

    def _emit(
        self,
        event_type: str,
        payload: Mapping[str, object] | None = None,
        correlation_id: str | None = None,
    ) -> None:
        self.events.append((event_type, dict(payload or {})))

    def _reading(self) -> Reading[VirtualPosition]:
        if self.here is None:
            return Reading.unsure(self.at, "a stand-in")
        x, y = self.here
        return Reading.read(VirtualPosition(x, y, PositionSource.FUSED), self.at)

    # --- a decision ----------------------------------------------------------------

    def arm(self) -> None:
        """The profile's attacks: the swordsman's (`test_hitting`)."""
        self.pilot._hitting.attacks = SWORDSMAN  # pyright: ignore[reportPrivateUsage]

    def decide(
        self,
        here: tuple[float, float] | None = None,
        *,
        airborne: bool = False,
        on_rope: bool = False,
        mobs: tuple[tuple[int, int, int, int], ...] = (),
        gap: float = GAP,
    ) -> list[ActionRequest]:
        """One Observation at `here` (where the character was last, if None),
        with `mobs` on screen around the character's box, and the decision on
        it: what it sent."""
        if here is not None:
            self.here = here
        self.at += gap
        self.now += gap
        frame = SimpleNamespace(
            captured_at=self.at, client_size=(800, 600), origin=(0, 0)
        )
        observation = observed(
            frame,
            airborne=airborne,
            on_rope=on_rope,
            on_screen=CHARACTER_BOX,
            mobs=tuple(SeenMob(mob) for mob in mobs),
        )
        sent = len(self.sent)
        self.pilot._observation = observation  # pyright: ignore[reportPrivateUsage]
        self.data.update_attribute("position")
        asyncio.run(self.pilot._decide())  # pyright: ignore[reportPrivateUsage]
        return self.sent[sent:]

    def hold_client(self, priority: int | None) -> None:
        """What Main publishes: the priority of the Action holding the client."""
        entry = self.metadata.get(state_key(IGN), {"facing": None})
        self.metadata[state_key(IGN)] = {**entry, "priority": priority}

    def face(self, facing: str) -> None:
        entry = self.metadata.get(state_key(IGN), {"priority": None})
        self.metadata[state_key(IGN)] = {**entry, "facing": facing}

    def report_hold(self, seconds: float = GAP) -> None:
        """Main's hold reconciled: it reports the keys it kept down."""
        holds = [r for r in self.sent if r.identifier == HOLD]
        if holds:
            keys = frozenset(holds[-1].args[1])
            for report in holds[-1].result_callbacks:
                report(HoldReport(keys, seconds))

    def end_cast(self) -> None:
        """Main ran the cast to its end: it leaves the gate."""
        (cast,) = [r for r in self.sent if r.identifier == CAST][-1:]
        for callback in cast.callbacks:
            callback()

    def end_move(self, steps: int = 5) -> None:
        """Main ran the atomic move to its end: it reports, and leaves the gate."""
        (move,) = [r for r in self.sent if r.identifier == f"Pilot({IGN})"][-1:]
        for report in move.result_callbacks:
            report(steps)
        for callback in move.callbacks:
            callback()

    # --- what it recorded ------------------------------------------------------------

    def replans(self) -> list[str]:
        return [p["reason"] for e, p in self.events if e == PILOT_REPLANNED]

    def keys(self) -> list[list[str]]:
        return [p["keys"] for e, p in self.events if e == PILOT_KEYS]

    def of(self, event_type: str) -> list[dict[str, Any]]:
        return [p for e, p in self.events if e == event_type]


class _Destination:
    """The targeting policy: the Target the test sets."""

    def __init__(self, harness: _Pilot) -> None:
        self.harness = harness

    def target(self) -> Target:
        return self.harness.target


def _pilot(
    world: WorldMap = CORRIDOR,
    here: tuple[float, float] = (50.0, 0.0),
    target: Target | None = None,
    **kwargs: Any,  # noqa: ANN401 - the harness's
) -> _Pilot:
    return _Pilot(world, here, target or Target((250.0, 0.0), "mobs"), **kwargs)


def _holds(sent: list[ActionRequest]) -> list[frozenset[str]]:
    return [frozenset(r.args[1]) for r in sent if r.identifier == HOLD]


# --- what it declares -------------------------------------------------------------


def test_it_reads_every_key_its_recovery_reads_and_waits_for_observations() -> None:
    assert set(MovementRecovery.reads) <= set(Pilot.reads)
    assert Pilot.awaits == (OBSERVATION_READY,)


def test_its_actions_are_its_moves_its_hold_and_its_casts() -> None:
    assert action_names(Pilot, IGN) == [f"Pilot({IGN})", HOLD, CAST]
    assert resolve_cancels([Pilot])[Pilot] == {Pilot}


def test_assembly_builds_its_destination_and_its_pathing() -> None:
    built = resolve_providers([Pilot])

    assert built.index(MinimapProvider) < built.index(DestinationProvider)
    assert built.index(DestinationProvider) < built.index(PathingProvider)


# --- walking ------------------------------------------------------------------------


def test_a_walk_is_its_direction_held_and_its_plan_is_served() -> None:
    h = _pilot()

    sent = h.decide()

    (hold,) = sent
    assert hold.identifier == HOLD
    assert hold.procedure is controller.hold_keys
    assert hold.supersedes_itself
    assert hold.priority == priorities.ROTATION
    assert hold.callbacks == []  # no Turn Gate for a hold
    assert hold.args[1] == frozenset({"right"})
    assert h.replans() == ["target"]
    assert h.keys() == [["right"]]
    # `PATH` and `MOVEMENTS` are the Pilot's plan, recorded once.
    (replanned,) = h.of(PILOT_REPLANNED)
    assert replanned["start"] == [50.0, 0.0]
    assert replanned["target"] == [250.0, 0.0]
    assert replanned["frame_at"] == h.at
    path = h.data.peek(PATH)
    assert path is not None
    assert path.moves[0].start == (50.0, 0.0)
    assert h.data.peek(MOVEMENTS)
    (started,) = h.of(MOVEMENT_PLAN_STARTED)
    assert (started["from_vx"], started["from_vy"]) == (50.0, 0.0)
    assert started["read_at"] == h.at


def test_observations_on_the_path_give_no_replan() -> None:
    h = _pilot()
    h.decide()

    for x in (70.0, 95.0, 130.0, 160.0, 180.0):
        sent = h.decide((x, 0.0))
        # Each renews the hold's lease: the running hold takes it, sending
        # nothing when it agrees with the ledger.
        assert _holds(sent) == [frozenset({"right"})]

    assert h.replans() == ["target"]
    assert h.keys() == [["right"]]


def test_at_the_spot_nothing_is_sent_once_the_ledger_agrees() -> None:
    h = _pilot()
    h.decide()

    assert _holds(h.decide((200.0, 0.0))) == [frozenset()]
    for x in (205.0, 207.0, 208.0):
        assert h.decide((x, 0.0)) == []

    assert h.keys() == [["right"], []]
    assert h.replans() == ["target"]


def test_a_character_read_a_px_or_two_off_its_platform_is_at_the_spot() -> None:
    """#689's second run: fused reads 1 to 2 px below the platform's line."""
    h = _pilot()
    h.decide()

    assert _holds(h.decide((246.0, 1.8))) == [frozenset()]


def test_in_the_air_it_keeps_its_keys_and_judges_nothing() -> None:
    """A knockback far off the Path: judged once it lands."""
    h = _pilot()
    h.decide()

    sent = h.decide((5.0, -60.0), airborne=True)

    assert _holds(sent) == [frozenset({"right"})]
    assert h.replans() == ["target"]


def test_an_unsure_position_sends_nothing_and_plans_nothing() -> None:
    h = _pilot()
    h.decide()
    h.here = None

    assert h.decide() == []
    assert h.replans() == ["target"]


def test_the_lease_is_three_p90_gaps_within_its_bounds() -> None:
    for gap, lease in ((0.05, LEASE_MIN), (0.3, 0.9), (1.0, LEASE_MAX)):
        h = _pilot(target=Target((600.0, -20.0), "mobs"))
        sent: list[ActionRequest] = []
        for step in range(21):
            sent = h.decide((50.0 + 10 * step, 0.0), gap=gap)
            h.report_hold(gap)
        assert [r.args[2] for r in sent if r.identifier == HOLD] == [
            pytest.approx(lease)
        ]


def test_a_pause_lets_the_held_keys_go_at_once() -> None:
    h = _pilot()
    h.decide()

    h.pilot.on_stop()

    assert _holds(h.sent[-1:]) == [frozenset()]


# --- facing on arrival ------------------------------------------------------------------


def test_the_last_walk_ends_facing_the_targets_mobs() -> None:
    """Walking right to mobs on its left: on to the spot, then turn to them."""
    h = _pilot(target=Target((250.0, 0.0), "mobs", facing="left"))
    h.decide()
    h.face("right")

    assert _holds(h.decide((200.0, 0.0))) == [frozenset({"right"})]
    assert _holds(h.decide((252.0, 0.0))) == [frozenset({"left"})]
    h.face("left")
    assert _holds(h.decide((256.0, 0.0))) == [frozenset()]
    assert h.decide((255.0, 0.0)) == []
    assert h.keys() == [["right"], ["left"], []]


def test_a_walk_towards_the_mobs_ends_without_a_turn() -> None:
    h = _pilot(target=Target((250.0, 0.0), "mobs", facing="right"))
    h.decide()
    h.face("right")

    assert _holds(h.decide((200.0, 0.0))) == [frozenset()]


def test_standing_it_never_turns() -> None:
    """R1: a mob behind is turned to by the cast's own facing tap."""
    h = _pilot(here=(240.0, 0.0), target=Target((250.0, 0.0), "mobs"))
    h.face("right")
    # The first decision tells Main what it wants, knowing nothing held.
    assert _holds(h.decide()) == [frozenset()]

    h.target = Target((250.0, 0.0), "mobs", facing="left")

    assert h.decide() == []


# --- atomic moves -------------------------------------------------------------------------


def _jumper() -> _Pilot:
    """At the right end of the first platform of `GAPS`, for the middle one."""
    return _pilot(GAPS, here=(195.0, 0.0), target=Target((330.0, 0.0), "mobs"))


def test_an_atomic_move_at_its_take_off_is_an_input_sequence_through_the_gate() -> None:
    h = _jumper()

    (move,) = h.decide()

    assert move.identifier == f"Pilot({IGN})"
    assert move.procedure is controller.compile_and_send
    assert move.priority == priorities.ROTATION
    # It preempts its own hold first (D2), and leaves the gate from Main.
    assert move.cancel_tasks == [HOLD]
    assert move.callbacks == [h.pilot.gate.releaser]
    compiler = move.args[1]
    names = [c.movement_type.name for c in compiler.keywords["movements"]]
    assert "JUMP_RIGHT" in names
    assert compiler.keywords["total_duration"] is None  # never cut
    assert compiler.keywords["read_at"] == h.at


def test_while_an_atomic_move_is_in_flight_nothing_is_sent() -> None:
    h = _jumper()
    h.decide()

    for x in (200.0, 220.0, 250.0):
        assert h.decide((x, -30.0)) == []

    assert h.replans() == ["target"]


# --- a climb tops out (#722) ---------------------------------------------------------------


def _climber() -> _Pilot:
    """On `LADDER`'s ladder, 100 px under the shelf, for a spot on the shelf."""
    return _pilot(LADDER, here=(300.0, -400.0), target=Target((400.0, -500.0), "mobs"))


def _climbs(request: ActionRequest) -> list[Any]:
    movements = request.args[1].keywords["movements"]
    return [c for c in movements if c.movement_type.name == "CLIMB_UP"]


def test_a_climb_is_sent_with_its_step_off_the_ladder_onto_the_platform() -> None:
    """
    The ladder's top is 2 px under the shelf: the climb sent goes on to the
    shelf, and its last piece tops out, so it holds `up` past the top.
    """
    h = _climber()

    (move,) = h.decide(on_rope=True)

    *pieces, last = _climbs(move)
    assert last.end == (300.0, -500.0)
    assert last.tops_out
    assert not any(piece.tops_out for piece in pieces)


def test_a_climb_left_on_the_ladder_finishes_before_it_walks() -> None:
    """
    R2: a climb stopped on the ladder's tip, read 6 px off the ladder, which
    the planner puts on the Platform: the Pilot held `right` there for 3.5 s.
    The Observation after the climb still shows the rope: it climbs the rest
    first, once, and only then walks.
    """
    h = _climber()
    h.decide(on_rope=True)
    h.end_move()

    (finish,) = h.decide((294.0, -497.0), on_rope=True)

    assert finish.identifier == f"Pilot({IGN})"
    (climb,) = _climbs(finish)
    assert (climb.start, climb.end) == ((300.0, -497.0), (300.0, -500.0))
    assert climb.tops_out
    assert h.keys() == []

    h.end_move()
    # Topped out, still within the rope's reach: no second finish.
    sent = h.decide((300.0, -500.0), on_rope=True)

    assert _holds(sent) == [frozenset({"right"})]
    assert h.replans() == ["target", "move_ended"]


def test_a_climb_that_topped_out_walks_at_once() -> None:
    h = _climber()
    h.decide(on_rope=True)
    h.end_move()

    sent = h.decide((300.0, -500.0))

    assert _holds(sent) == [frozenset({"right"})]


# --- replanning: each reason, once ---------------------------------------------------------


def test_a_new_target_replans_once() -> None:
    h = _pilot()
    h.decide()
    h.target = Target((600.0, -20.0), "mobs")

    h.decide((60.0, 0.0))
    h.decide((70.0, 0.0))

    assert h.replans() == ["target", "target"]


def test_a_rescore_of_the_same_target_is_no_replan() -> None:
    h = _pilot()
    h.decide()
    h.target = Target((250.0, 0.0), "mobs", score=9.0)

    h.decide((60.0, 0.0))

    assert h.replans() == ["target"]


def test_off_the_path_replans_once() -> None:
    h = _pilot()
    h.decide()

    h.decide((10.0, 0.0))  # 40 px behind the walk's start
    h.decide((20.0, 0.0))

    assert h.replans() == ["target", "off_path"]


def test_the_end_of_an_atomic_move_replans_once() -> None:
    h = _jumper()
    h.decide()
    h.decide((250.0, 0.0))  # landed on the middle platform, 80 px short

    h.end_move()
    h.decide((250.0, 0.0))
    h.decide((255.0, 0.0))

    assert h.replans() == ["target", "move_ended"]


def test_a_held_client_gives_no_send_and_no_plan_then_one_resumed() -> None:
    """Another Action of priority 2 holds the client: nothing is sent."""
    h = _pilot()
    h.decide()
    plans = len(h.plans)
    h.hold_client(2)

    for x in (60.0, 70.0):
        assert h.decide((x, 0.0)) == []
    assert len(h.plans) == plans

    h.hold_client(None)
    assert _holds(h.decide((80.0, 0.0))) == [frozenset({"right"})]
    h.decide((90.0, 0.0))

    assert h.replans() == ["target", "resumed"]


def test_its_own_actions_holding_the_client_do_not_hold_it() -> None:
    h = _pilot()
    h.decide()
    h.hold_client(priorities.ROTATION)

    assert _holds(h.decide((60.0, 0.0))) == [frozenset({"right"})]


def test_a_recovery_rung_replans_once(mocker: MockerFixture) -> None:
    h = _pilot()
    h.decide()
    reflex = Reaction(Symptom.STALL, Rung.REFLEX, (250.0, 0.0))
    mocker.patch.object(h.pilot._recovery, "check", side_effect=[reflex, None, None])  # pyright: ignore[reportPrivateUsage]

    h.decide((60.0, 0.0))
    h.decide((70.0, 0.0))
    h.decide((80.0, 0.0))

    assert h.replans() == ["target", "recovery"]


def test_a_resume_from_a_pause_replans_once() -> None:
    h = _pilot()
    h.pilot.on_start()
    h.decide()
    h.pilot.on_stop()

    h.pilot.on_start()
    h.decide((60.0, 0.0))
    h.decide((70.0, 0.0))

    assert h.replans() == ["target", "resumed"]


# --- movement recovery, fed by the Pilot ---------------------------------------------------


def test_a_key_held_against_a_wall_trips_stall() -> None:
    """The hold's reports are delivery: the Stall clock runs while it holds."""
    h = _pilot()

    for _ in range(int(4.0 / 0.2) + 2):
        h.decide(gap=0.2)
        h.report_hold(0.2)

    (stuck,) = h.of(RECOVERY_STUCK_DETECTED)
    assert stuck["symptom"] == "stall"
    (reflex,) = [r for r in h.sent if r.identifier.endswith("- Reflex")]
    assert HOLD in reflex.cancel_tasks
    h.decide()
    assert h.replans()[-1] == "recovery"


def test_four_repeats_of_one_cell_and_plan_in_twelve_replans_trip_plan_churn() -> None:
    """
    A jump that lands back where it took off, again and again: each landing
    replans the same plan from the same cell. A replan enters the ring once
    something was delivered since the last Observation: from the second on.
    """
    h = _jumper()

    for _ in range(4):
        h.decide((195.0, 0.0))
        h.end_move()
        assert h.of(RECOVERY_STUCK_DETECTED) == []
    h.decide((195.0, 0.0))

    assert h.replans() == ["target", *["move_ended"] * 4]
    (stuck,) = h.of(RECOVERY_STUCK_DETECTED)
    assert stuck["symptom"] == "plan_churn"


def test_observations_that_do_not_replan_never_fill_the_churn_ring() -> None:
    """Per cycle, 20 Observations of one plan were 20 repeats; now none is."""
    h = _pilot()

    for _ in range(20):
        h.decide((50.0, 0.0), gap=0.01)
        h.report_hold(0.01)

    assert h.of(RECOVERY_STUCK_DETECTED) == []


# --- off the loop -----------------------------------------------------------------------------


def test_a_200_ms_planner_leaves_the_loop_lag_under_20_ms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The median of the probe's per-second medians (`botting/core/loop_lag.py`)."""
    h = _pilot(plan_delay=0.2)
    lags: list[dict[str, Any]] = []
    monkeypatch.setattr(
        loop_lag,
        "emit_event",
        lambda _cid, _kind, payload, **_: lags.append(dict(payload)),
    )
    targets = [Target((250.0, 0.0), "mobs"), Target((600.0, -20.0), "mobs")]

    async def scenario() -> None:
        probe = asyncio.create_task(loop_lag.probe_loop_lag("Engine()"))
        began = time.monotonic()
        turn = 0
        while time.monotonic() - began < 3.3:
            # A new target on every Observation: every decision plans.
            h.target = targets[turn % 2]
            turn += 1
            h.at += GAP
            frame = SimpleNamespace(captured_at=h.at, client_size=(800, 600))
            h.pilot._observation = observed(frame)  # pyright: ignore[reportPrivateUsage]
            h.data.update_attribute("position")
            await h.pilot._decide()  # pyright: ignore[reportPrivateUsage]
        probe.cancel()
        await asyncio.gather(probe, return_exceptions=True)

    asyncio.run(scenario())

    assert len(lags) >= 3
    assert statistics.median(lag["median_ms"] for lag in lags) < 20
    assert len(h.plans) >= 10, "it kept planning meanwhile"


def test_one_planning_worker_at_a_time() -> None:
    """
    #717's review: a decision cancelled mid-plan (a Pause) leaves its worker
    running; the next decision's worker waits for it instead of planning
    beside it.
    """
    h = _pilot(plan_delay=0.2)

    async def scenario() -> None:
        h.at += GAP
        frame = SimpleNamespace(captured_at=h.at, client_size=(800, 600))
        h.pilot._observation = observed(frame)  # pyright: ignore[reportPrivateUsage]
        first = asyncio.create_task(h.pilot._decide())  # pyright: ignore[reportPrivateUsage]
        async with asyncio.timeout(5):
            while not h.plans:  # its worker is planning
                await asyncio.sleep(0.01)
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        h.target = Target((600.0, -20.0), "mobs")
        h.pilot._reset()  # pyright: ignore[reportPrivateUsage] - as `on_start` does
        h.at += GAP
        frame = SimpleNamespace(captured_at=h.at, client_size=(800, 600))
        h.pilot._observation = observed(frame)  # pyright: ignore[reportPrivateUsage]
        await h.pilot._decide()  # pyright: ignore[reportPrivateUsage]

    asyncio.run(scenario())

    (a_start, a_end), (b_start, _) = sorted(h.spans)
    assert b_start >= a_end, "the second plan began before the first ended"
    assert a_start < b_start


# --- hitting (#710) ------------------------------------------------------------------------

#: A mob in Power Strike's reach, on the character's left (`test_hitting`).
IN_REACH = (left_mob(340),)


def _casts(sent: list[ActionRequest]) -> list[ActionRequest]:
    return [r for r in sent if r.identifier == CAST]


def test_a_mob_in_reach_while_walking_is_cast_at_once() -> None:
    """The cast is the next Action sent, and preempts its own hold (D2)."""
    h = _pilot()
    h.arm()
    assert _holds(h.decide()) == [frozenset({"right"})]

    sent = h.decide((70.0, 0.0), mobs=IN_REACH)

    (cast,) = sent
    assert cast.identifier == CAST
    assert cast.procedure is send_cast
    assert cast.priority == priorities.HITTING
    assert cast.block_lower_priority is True
    assert cast.requeue_if_not_scheduled is False
    # Its hold, never an atomic move.
    assert cast.cancel_tasks == [HOLD]
    # Through the Turn Gate, left from Main Process.
    assert cast.callbacks == [h.pilot.gate.releaser]
    assert cast.args[1].keywords["direction"] == "left"
    assert cast.args[1].keywords["correlation_id"] == "decision"


def test_while_a_cast_is_in_flight_nothing_is_sent() -> None:
    h = _pilot()
    h.arm()
    h.decide()
    h.decide((70.0, 0.0), mobs=IN_REACH)

    for _ in range(3):
        assert h.decide((70.0, 0.0), mobs=IN_REACH) == []


@pytest.mark.parametrize("in_the_air", [True, False], ids=["mid-jump", "landed"])
def test_an_atomic_move_in_flight_holds_the_cast_until_its_callback(
    in_the_air: bool,
) -> None:
    """An attack never cuts a jump: the cast waits for the move's callback."""
    h = _jumper()
    h.arm()
    (move,) = h.decide()
    assert move.identifier == f"Pilot({IGN})"

    assert h.decide((215.0, -30.0), airborne=in_the_air, mobs=IN_REACH) == []
    assert h.decide((240.0, 0.0), mobs=IN_REACH) == []

    h.end_move()
    (cast,) = h.decide((250.0, 0.0), mobs=IN_REACH)
    assert cast.identifier == CAST


def test_the_reach_starts_on_the_first_observation_while_a_move_is_in_flight() -> None:
    """
    #711 (review of #724): it looks before it waits for its move, so
    `combat.in_reach` is the Observation that first offered the attack, not
    the one it could cast on, and the reaction counts the wait.
    """
    h = _jumper()
    h.arm()
    h.decide()
    h.decide((240.0, 0.0), mobs=IN_REACH)
    first_offer = h.at

    h.end_move()
    (cast,) = h.decide((250.0, 0.0), mobs=IN_REACH)

    assert cast.identifier == CAST
    assert [p["frame_at"] for p in h.of(COMBAT_IN_REACH)] == [first_offer]
    [hit] = h.of(COMBAT_MOBS_HIT)
    assert hit["frame_at"] > first_offer
    assert hit["in_reach"] is not None, "the cast names that run"


def test_the_reach_starts_on_the_first_observation_while_the_client_is_held() -> None:
    h = _pilot()
    h.arm()
    h.decide()
    h.hold_client(priorities.HITTING + 1)
    assert h.decide((60.0, 0.0), mobs=IN_REACH) == []
    first_offer = h.at

    h.hold_client(None)
    assert len(_casts(h.decide((60.0, 0.0), mobs=IN_REACH))) == 1

    assert [p["frame_at"] for p in h.of(COMBAT_IN_REACH)] == [first_offer]


def test_on_a_rope_or_in_the_air_it_does_not_cast() -> None:
    h = _pilot()
    h.arm()
    h.decide()

    assert _casts(h.decide((70.0, 0.0), on_rope=True, mobs=IN_REACH)) == []
    assert _casts(h.decide((80.0, -40.0), airborne=True, mobs=IN_REACH)) == []
    assert len(_casts(h.decide((90.0, 0.0), mobs=IN_REACH))) == 1


def test_after_the_cast_one_cast_ended_replan() -> None:
    """
    Its own cast holds the client (priority 2) while it runs, and Main may
    publish the release a decision after the callback: still `cast_ended`,
    once, never `resumed`.
    """
    h = _pilot()
    h.arm()
    h.decide()
    h.decide((70.0, 0.0), mobs=IN_REACH)
    h.hold_client(priorities.HITTING)
    h.decide((70.0, 0.0))

    h.end_cast()
    assert h.decide((70.0, 0.0)) == []  # the release not published yet
    h.hold_client(None)
    assert _holds(h.decide((70.0, 0.0))) == [frozenset({"right"})]
    h.decide((80.0, 0.0))

    assert h.replans() == ["target", "cast_ended"]


def test_a_profile_with_no_attacks_moves_and_never_casts() -> None:
    h = _pilot()

    for x in (50.0, 70.0, 90.0):
        sent = h.decide((x, 0.0), mobs=IN_REACH)
        assert _holds(sent) == [frozenset({"right"})]
        assert _casts(sent) == []


def test_at_the_spot_with_a_mob_in_reach_it_casts_instead_of_standing() -> None:
    h = _pilot(here=(240.0, 0.0))
    h.arm()

    (cast,) = h.decide(mobs=IN_REACH)

    assert cast.identifier == CAST


def test_while_the_failsafe_wanders_a_mob_in_reach_is_hit() -> None:
    """R5: `CheckMobsStillSpawn` claims `DESTINATION` and pauses nothing."""
    h = _pilot(target=Target((250.0, 0.0), "claimed"))
    h.arm()
    h.decide()

    (cast,) = h.decide((70.0, 0.0), mobs=IN_REACH)

    assert cast.identifier == CAST
