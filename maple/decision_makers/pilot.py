"""
The Pilot: the one DecisionMaker that moves the character and hits mobs (#709,
#710, spec #705 § "3 · Decision" and "4 · Action"). It replaced Rotation and
the DecisionMaker that hit mobs: its hitting is `hitting.Hitting`.

**Once per Observation.** It waits for `OBSERVATION_READY` (`pace`) and decides
on that Observation, in this order:

1. **An atomic move or a cast is in flight** (a jump, a drop, a climb, a
   teleport, a portal; or its own cast): it waits for its callback, which
   leaves its Turn Gate from Main Process, and then plans once, for
   `move_ended` or `cast_ended`. A climb up onto a Platform finishes first
   (#722): when an Observation after it still shows the character on the rope
   or ladder, it climbs the rest once more before it walks, stands or plans,
   since a walk on the ladder's tip moves nothing (no cast is sent on a rope).
2. **The client is held** by an Action of a higher priority than its moves (the
   client state Main publishes, `read_client_state`): it sends nothing and plans
   nothing. Once the client is released, it plans once, for `resumed`.
3. **An attack is ready** on this Observation, and the character is neither on
   a rope nor in the air (`Hitting.look`): it sends the cast at once, through
   its Turn Gate, preempting its own hold (D2). An attack never cuts an atomic
   move: the move is in flight, and step 1 waits for it. It looks at every
   Observation before step 1, so the reaction is measured from the first one
   that offers an attack, even when steps 1 or 2 make the cast wait (#711).
4. **At the target's spot** (within `ARRIVAL` of its x, on its Platform): it
   asks for no direction key. There is no facing tap while it stands: the last
   walk to the spot ends facing the Target's mobs instead (`_arrival_keys`).
5. **Otherwise it moves**, along the Path it planned last:
   - a walk is its direction held (`hold_keys`, its lease 3 times the p90 of
     the last 20 Observation gaps, from 300 ms to 1.5 s);
   - an atomic move at its take-off is an Input Sequence
     (`controller.compile_and_send`), with the walk left to its take-off when
     that walk would be over before the next Observation.

**Planning is off the loop.** The Target (`DestinationProvider.target()`, whose
travel times the targeting policy searches) and, when a reason calls for one,
the Path and its Movement Plan (`PathingProvider.plan`) are made in a worker
thread, while the keys held stay held. The Path it planned is what `PATH` and
`MOVEMENTS` serve (`PathingProvider.serve`), and each plan is recorded as
`movement.plan_started`.

**It replans only for a reason** (`Reason`): `target`, the Target changed;
`off_path`, the character is more than `OFF_PATH` from the move it is on, or on
another Platform; `move_ended`, `cast_ended`, `resumed` and `recovery`, a rung
of Movement recovery. Each plan is `pilot.replanned`, and each change of the keys it asks
for is `pilot.keys`. While the character is in the air (a fall, a knockback),
nothing is judged: the keys it holds stay held.

**Its Actions.** The hold is `Pilot(<ign>) hold`, superseded by each newer
request (`supersedes_itself`); the atomic moves are `Pilot(<ign>)`, through its
Turn Gate, and each cancels the hold first, which releases its keys (D2). Both
are at `priorities.ROTATION`. The casts are `Pilot(<ign>) cast`, at
`priorities.HITTING`, through the same Turn Gate, and each cancels the hold
first too. Whatever cancels the Pilot's Actions names all three
(`action_names`, `side_actions`).

**What its planning worker touches** (`_think`, in a thread): the targeting
policy (`DestinationProvider.target()`, which refreshes `DESTINATION`, emits
`destination.target` and reads `AREA_PRESENCE` and the graph's travel times)
and `PathingProvider.plan`. One `_think` runs at a time (`_thinking`), even
when a Pause cancelled the decision that started one and a resume starts the
next. Hitting is never in the worker: it reads the Observation and the keys on
the loop.

**Movement recovery** is `MovementRecovery`'s, fed once per Observation:
"delivered" is the hold's reports and the atomic moves' Steps, and only a replan
enters Plan Churn's ring. A rung makes it plan again (`recovery`), and Abandon
reaches the policy's `abandon()`.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import multiprocessing.connection
import multiprocessing.managers
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Final, Literal

from botting import PARENT_LOG, controller
from botting.core import ActionRequest, BotData, DecisionMaker, TurnGate
from botting.core.client_state import ClientState, read_client_state
from maple.actions import priorities
from maple.model.navigation import Direction, Move, MoveKind, Path, Point
from maple.model.world import Platform, WorldMap
from maple.movement_recovery import Rung
from maple.screen.chat import CHAT
from maple.screen.minimap import MINIMAP
from maple.screen.name_tag import NAME_TAGS
from maple.screen.position import marker_of_feet
from maple.telemetry_events import (
    MOVEMENT_PLAN_STARTED,
    PILOT_KEYS,
    PILOT_REPLANNED,
    PilotKeysPayload,
    PilotReplannedPayload,
    plan_started_payload,
)

from .hitting import Hitting, Offer
from .perception import Observation
from .providers import (
    ATTACKS,
    CHAT_READER,
    DESTINATION,
    FACING,
    HANDLE,
    MOBS,
    MOVEMENTS,
    OBSERVATION_READY,
    ON_SCREEN_POSITION,
    POSITION,
    WORLD_MAP,
    DestinationProvider,
    PathingProvider,
    Target,
    pathing,
    position_or_unsure,
)
from .providers.pathing import Plan
from .providers.sources.hunting_area import HuntingAreaSource
from .recovery import ESCALATION_TARGETS, MovementRecovery, escalation_classes

if TYPE_CHECKING:
    from botting.screen import Reading
    from maple.screen.position import VirtualPosition

logger = logging.getLogger(f"{PARENT_LOG}.{__name__}")

#: Why the Pilot plans again. Nothing else makes it plan.
type Reason = Literal[
    "target", "off_path", "move_ended", "cast_ended", "resumed", "recovery"
]
#: What the Pilot sent through its Turn Gate and waits on.
type Flight = Literal["move", "cast"]

#: Virtual px, in x, within which the character is at the Target's spot: the
#: targeting policy's own arrival (`hunting_area`).
ARRIVAL: Final = HuntingAreaSource.ARRIVAL
#: Virtual px from the move it is on past which the character is off its Path.
OFF_PATH: Final = 32.0
#: The lease on the held keys: `LEASE_FACTOR` times the p90 of the last
#: `LEASE_GAPS` Observation gaps, within `LEASE_MIN` and `LEASE_MAX` seconds.
LEASE_GAPS: Final = 20
LEASE_FACTOR: Final = 3.0
LEASE_MIN: Final = 0.3
LEASE_MAX: Final = 1.5
#: The Observation gap assumed before two Observations were seen, in seconds.
GAP_UNKNOWN: Final = 0.2

#: The direction keys a walk holds, by its move's direction.
_WALK_KEYS: Final = {Direction.LEFT: "left", Direction.RIGHT: "right"}


class Pilot(DecisionMaker):
    """
    Moves the character to the Target the profile's targeting policy decides,
    and hits the mobs in reach, once per Observation: walks as held keys,
    atomic moves as Input Sequences, casts at once. The module docstring has
    the order a decision takes.
    """

    #: The chat and the name tags place a reach on screen (`Hitting`).
    screen_readers = (MINIMAP, CHAT, NAME_TAGS)
    #: `MOBS` is read by perception, which detects them; it stays declared so
    #: the Bot builds the map's mobs (`MapleBot`). The attacks come first: a
    #: weapon-based one reads the weapon before perception starts.
    reads = (
        HANDLE,
        ATTACKS,
        FACING,
        ON_SCREEN_POSITION,
        MOBS,
        CHAT_READER,
        WORLD_MAP,
        POSITION,
        DESTINATION,
        MOVEMENTS,
        *MovementRecovery.reads,
    )
    awaits = (OBSERVATION_READY,)
    #: What an Escalate stops until a human resumes, itself included.
    pauses = ESCALATION_TARGETS
    #: An atomic move and a cast preempt its hold, and a recovery rung all.
    cancels = ("maple.decision_makers.pilot.Pilot",)
    #: Its hold, `Pilot(<ign>) hold`, and its casts, `Pilot(<ign>) cast`.
    side_actions = ("hold", "cast")

    def __init__(
        self,
        metadata: multiprocessing.managers.DictProxy,
        data: BotData,
        pipe: multiprocessing.connection.Connection,
        clock: Callable[[], float] = time.perf_counter,
        **kwargs: object,
    ) -> None:
        """
        :param clock: Seconds, monotonic, on Movement recovery's clock.
        :param kwargs: The profile's settings. `movements_duration` and
            `disable_teleport` configure `PathingProvider`, and the rotation's
            `DestinationProvider`: none is read here.
        """
        super().__init__(metadata, data, pipe)
        self._clock = clock
        self._recovery = MovementRecovery(self, physics=lambda: self._pathing.physics())
        self._hitting = Hitting(self, clock=lambda: self._clock())
        #: Held by `_think`: one planning worker at a time.
        self._thinking = threading.Lock()
        #: Its turn on the client, for atomic moves and casts. Made by `setup()`.
        self.gate: TurnGate
        #: The Bot's pathing and destination. Set by `setup()`.
        self._pathing: PathingProvider
        self._destination: DestinationProvider
        #: The Observation this decision is made on, set by `pace`.
        self._observation: Observation | None = None
        #: The gaps between the last Observations, for the lease.
        self._gaps: deque[float] = deque(maxlen=LEASE_GAPS)
        self._last_at: float | None = None
        self._started = False
        self._reset()

    def _reset(self) -> None:
        """What a stopped run leaves behind, forgotten."""
        #: The Path it follows, and the Target it was planned to.
        self._route: Route | None = None
        #: The keys it last asked to be down; None when it doesn't know what is
        #: held (at a start, and after an atomic move).
        self._desired: frozenset[str] | None = None
        #: What it sent through its gate and whose callback has not come, if any.
        self._in_flight: Flight | None = None
        #: The climb onto a Platform last sent, until a decision judged whether
        #: it topped out (#722).
        self._climb: Move | None = None
        #: The client was held on the last decision.
        self._held = False
        #: The reason the next plan is for, from an event; None for none yet.
        self._pending: Reason | None = None

    def setup(self) -> None:
        """
        :raises StartupRefused: the profile lists attacks, and the Bot has no
            chat reader (`Hitting.setup`).
        """
        self._hitting.setup()
        self.gate = TurnGate(self._proxies.instance(repr(self), "Lock"))
        self._pathing = pathing(self.data)
        providers = self.data.providers
        assert providers is not None, "the Bot attaches its Providers to its data"
        self._destination = providers.get(DestinationProvider)
        self._recovery.setup(self._proxies, escalation_classes())

    def on_start(self) -> None:
        self._recovery.restart_grace_period()
        self.gate.reset()
        self._reset()
        if self._started:
            # Resumed from a Pause: wherever the character is now.
            self._pending = "resumed"
        self._started = True

    def on_stop(self) -> None:
        """A Pause, or the Bot ending: the hold lets its keys go at once."""
        if self._desired:
            with contextlib.suppress(Exception):  # the pipe closes with the Bot
                self.send(self._hold_request(frozenset()))

    async def pace(self) -> None:
        """Wait for the next Observation: each decision is made on one."""
        self._observation = await self.wait_for(OBSERVATION_READY)

    # --- a decision ---------------------------------------------------------------

    async def _decide(self) -> None:
        observation = self._observation
        if observation is None:
            return
        self._count_gap(observation)
        reading = position_or_unsure(self)
        decision = _Decision(
            observation, reading, read_client_state(self.metadata, self.data.ign)
        )
        if reading.value is not None:
            decision.here = (float(reading.value.x), float(reading.value.y))
            decision.platform = self._world_map().platform_at(decision.here)
        # Every Observation is looked at, before anything can make the decision
        # wait, so a run of reach starts on the first one that shows it (#711).
        free = not (observation.on_rope or observation.airborne)
        decision.offer = self._hitting.look(observation, free=free)

        if self._in_flight is not None:
            if not self._flight_ended():
                self._recover(decision)
                return
            ended: Reason = "cast_ended" if self._in_flight == "cast" else "move_ended"
            self._in_flight = None
            self._desired = None
            self._pending = self._pending or ended
        if self._client_held(decision.state):
            self._recover(decision)
            return
        if self._hit(decision):
            self._recover(decision)
            return
        here = decision.here
        if here is None:
            # Unsure: moving a character the bot can't place would be a guess.
            self._recover(decision)
            return
        if observation.airborne:
            # A fall, a knockback: judged once it lands.
            if self._desired:
                self.send(self._hold_request(self._desired))
            self._recover(decision)
            return

        finish = self._unfinished_climb(decision)
        if finish is not None:
            self._send_atomic(Path((finish,)), decision, finish=True)
            self._recover(decision)
            return

        thought = await asyncio.to_thread(self._think, decision, self._fits(decision))
        decision.target = thought.target
        if thought.arrived:
            self._pending = None
            decision.at_target = True
            self._ask(self._arrival_keys(thought.target, decision), decision)
        else:
            if thought.plan is not None:
                self._adopt(thought.plan, thought, decision)
            self._move(decision)
        self._recover(decision)

    def _fits(self, decision: _Decision) -> bool:
        """
        Whether the character is still on its Path. A Path with no move, or
        none at all (nothing joins it to the target), has nothing to be off.
        """
        route = self._route
        if route is None or route.path is None or not route.path.moves:
            return True
        assert decision.here is not None
        move = route.locate(
            decision.here, decision.platform, on_rope=decision.observation.on_rope
        )
        return move is not None

    def _think(self, decision: _Decision, fits: bool) -> _Thought:
        """
        In the worker thread: the Target on this Observation, whether the
        character is at its spot, and, when a reason calls for one, the plan.
        One at a time: a worker a cancelled decision left running is waited on.
        """
        with self._thinking:
            return self._think_alone(decision, fits)

    def _think_alone(self, decision: _Decision, fits: bool) -> _Thought:
        target = self._destination.target()
        assert decision.here is not None
        if self._at_spot(target, decision.here, decision.platform):
            return _Thought(target, arrived=True)
        reason = self._pending
        if reason is None:
            if self._route is None or not target.same_as(self._route.target):
                reason = "target"
            elif not fits:
                reason = "off_path"
        if reason is None:
            return _Thought(target)
        began = time.perf_counter()
        plan = self._pathing.plan(decision.reading, target.point)
        took = time.perf_counter() - began
        speed = self._pathing.physics().walk_speed if plan is not None else 0.0
        return _Thought(
            target, reason=reason, plan=plan, plan_seconds=took, walk_speed=speed
        )

    def _adopt(self, plan: Plan, thought: _Thought, decision: _Decision) -> None:
        """On the loop: make `plan` the one followed and served, and record it."""
        assert thought.reason is not None
        self._pending = None
        path = plan.planned.path
        self._route = Route(path, thought.target, walk_speed=thought.walk_speed)
        self._pathing.serve(plan)
        decision.replanned = True
        start = plan.planned.start
        payload: PilotReplannedPayload = {
            "reason": thought.reason,
            "frame_at": decision.observation.captured_at,
            "start": [round(start[0], 1), round(start[1], 1)],
            "target": _xy(thought.target.point),
            "plan_ms": round(thought.plan_seconds * 1000, 2),
            "found": path is not None,
        }
        self.emit(PILOT_REPLANNED, payload)
        logger.debug("%s replanned for %s.", self, thought.reason)
        self._emit_plan_started(plan, thought.target.point)

    def _move(self, decision: _Decision) -> None:
        """Along the Path: hold a walk's key, or send an atomic move."""
        route = self._route
        here = decision.here
        assert here is not None
        move = None
        if route is not None:
            move = route.locate(
                here, decision.platform, on_rope=decision.observation.on_rope
            )
        if route is None or move is None:
            # Nothing planned (the graph builds), no Path joins the character
            # to its target, its Path has no move left, or it is off its Path
            # and no plan came: it stands, and recovery judges.
            self._ask(frozenset(), decision)
            return
        if move.kind is MoveKind.WALK or _sideways_fall(move):
            atomic = route.next_atomic()
            if atomic is not None and self._takes_off_before_next(route, move, here):
                self._send_atomic(Path((_rest_of(move, here), atomic)), decision)
            else:
                self._ask(frozenset({_WALK_KEYS[_direction(move)]}), decision)
            return
        self._send_atomic(Path(route.atomic(move)), decision)

    # --- hitting ------------------------------------------------------------------

    def _hit(self, decision: _Decision) -> bool:
        """
        Cast the attack this Observation offers, if any, through the gate:
        it preempts the hold (D2). Whether it sent one.
        """
        observation, offer = decision.observation, decision.offer
        if offer is None or not self.gate.try_enter():
            return False
        procedure, args = self._hitting.hit(
            offer, observation.frame.origin, self.read(HANDLE)
        )
        self.send(
            ActionRequest(
                f"{self} cast",
                procedure,
                ign=self.data.ign,
                priority=priorities.HITTING,
                # A cast blocked now is stale by the time it would be retried.
                requeue_if_not_scheduled=False,
                block_lower_priority=True,
                # The hold's keys go up first (D2); never an atomic move, which
                # is never in flight here.
                cancel_tasks=[f"{self} hold"],
                callbacks=[self.gate.releaser],
                args=args,
            )
        )
        self._in_flight = "cast"
        self._desired = None
        # Off the rope (a cast is never sent on one): the climb topped out.
        self._climb = None
        return True

    # --- the keys -----------------------------------------------------------------

    def _ask(self, keys: frozenset[str], decision: _Decision) -> None:
        """
        Ask for `keys` to be down: a hold request, unless nothing is asked and
        nothing is held, by what it asked last.
        """
        if not keys and self._desired == keys:
            return
        changed = keys != self._desired
        self.send(self._hold_request(keys))
        if changed:
            self._desired = keys
            payload: PilotKeysPayload = {
                "keys": sorted(keys),
                "frame_at": decision.observation.captured_at,
                "position": [] if decision.here is None else _xy(decision.here),
                "spot": [] if decision.target is None else _xy(decision.target.point),
            }
            self.emit(PILOT_KEYS, payload)

    def _hold_request(self, keys: frozenset[str]) -> ActionRequest:
        """The request for `keys` held: the running hold takes it, if any."""
        return ActionRequest(
            f"{self} hold",
            controller.hold_keys,
            ign=self.data.ign,
            priority=priorities.ROTATION,
            supersedes_itself=True,
            requeue_if_not_scheduled=False,
            result_callbacks=[self._recovery.delivered],
            args=(self.read(HANDLE), keys, self.lease()),
        )

    def lease(self) -> float:
        """
        Seconds the held keys last past the last request: `LEASE_FACTOR` times
        the p90 of the last `LEASE_GAPS` Observation gaps, within `LEASE_MIN`
        and `LEASE_MAX`, so slow perception doesn't drop keys mid-walk, and a
        stalled Engine never leaves one down for long.
        """
        return min(max(LEASE_FACTOR * self._gap_p90(), LEASE_MIN), LEASE_MAX)

    def _arrival_keys(self, target: Target, decision: _Decision) -> frozenset[str]:
        """
        At the spot: no key, once the last walk faces the Target's mobs. A walk
        the other way goes on to the spot's x, then turns to them; standing, it
        never turns (a cast's own facing tap does that).
        """
        wanted = target.facing
        walking = self._walking()
        if wanted is None or walking is None or walking == wanted:
            return frozenset()
        if decision.state.facing == wanted:
            return frozenset()
        assert decision.here is not None
        here, spot = decision.here, target.point[0]
        short = here[0] < spot if walking == "right" else here[0] > spot
        return frozenset({walking if short else wanted})

    def _walking(self) -> str | None:
        """The horizontal key it asked for last, if any."""
        held = self._desired or frozenset()
        return next((key for key in ("left", "right") if key in held), None)

    # --- atomic moves -------------------------------------------------------------

    def _send_atomic(
        self, path: Path, decision: _Decision, *, finish: bool = False
    ) -> None:
        """
        Send `path`, ending with an atomic move, as one Input Sequence.

        :param finish: It finishes a climb (`_unfinished_climb`), whose own end
            is not judged again: one finish per climb.
        """
        if not self.gate.try_enter():
            return
        movements = self._pathing.movements_of(path)
        compiler = self._pathing.compiler(
            self.correlation_id,
            movements=movements,
            read_at=decision.observation.captured_at,
            capped=False,
        )
        self.send(
            ActionRequest(
                f"{self}",
                controller.compile_and_send,
                ign=self.data.ign,
                priority=priorities.ROTATION,
                requeue_if_not_scheduled=False,
                # The hold's keys go up first (D2): the sequence presses its own.
                cancel_tasks=[f"{self} hold"],
                callbacks=[self.gate.releaser],
                # The Delivery Gate's input: `compile_and_send` returns the
                # number of Steps that reached the client.
                result_callbacks=[self._recovery.delivered],
                args=(self.read(HANDLE), compiler),
            )
        )
        self._in_flight = "move"
        self._desired = None
        last = path.moves[-1] if path.moves else None
        tops_out = last is not None and last.tops_out and not finish
        self._climb = last if tops_out else None

    def _unfinished_climb(self, decision: _Decision) -> Move | None:
        """
        The rest of the climb up last sent, once, when the Observation after it
        still shows the character on its rope or ladder: a walk on the
        ladder's tip moves nothing (#722).

        No height tells the tip from the Platform: live (R2), reads on the tip
        were 1.9 to 3.4 px under the top, and reads on the Platform beside it
        down to 2.1. So a character that did top out, and stands within
        `rope_at`'s reach of the rope, climbs once more for nothing: `up` for
        `CLIMB_TOP_MARGIN`, about 50 ms, which does nothing on the Platform.
        """
        climb, self._climb = self._climb, None
        here = decision.here
        if climb is None or here is None or not decision.observation.on_rope:
            return None
        top = climb.end
        if abs(here[0] - top[0]) > OFF_PATH or here[1] < top[1]:
            # On another rope, or above this one's top.
            return None
        return replace(climb, start=(top[0], here[1]))

    def _flight_ended(self) -> bool:
        """Whether what is in flight ended: its callback left the gate."""
        if not self.gate.try_enter():
            return False
        self.gate.leave_now()
        return True

    def _takes_off_before_next(self, route: Route, walk: Move, here: Point) -> bool:
        """
        Whether the walk left to the take-off is over before the next
        Observation, at the character's walk speed: then the take-off is sent
        now, with that walk, timed at dispatch.
        """
        left = abs(walk.end[0] - here[0])
        return left <= route.walk_speed * self._gap_p90()

    # --- the client, the gaps, recovery ---------------------------------------------

    def _client_held(self, state: ClientState) -> bool:
        """
        Whether an Action of a higher priority than its moves holds the client.
        The first decision after one did plans, for `resumed`. Its own cast
        holds it too, but is waited on before this (`_in_flight`).
        """
        held = state.priority is not None and state.priority > priorities.ROTATION
        if held and not self._held:
            self._pending = self._pending or "resumed"
            self._desired = None
        self._held = held
        return held

    def _count_gap(self, observation: Observation) -> None:
        at = observation.captured_at
        if self._last_at is not None and at > self._last_at:
            self._gaps.append(at - self._last_at)
        self._last_at = at

    def _gap_p90(self) -> float:
        if len(self._gaps) < 2:
            return GAP_UNKNOWN
        ordered = sorted(self._gaps)
        return ordered[math.ceil(0.9 * len(ordered)) - 1]

    def _recover(self, decision: _Decision) -> None:
        """Hand the Observation to Movement recovery; a rung makes it replan."""
        route = self._route
        remaining = None
        if route is not None and decision.here is not None:
            remaining = route.remaining(decision.here, decision.platform)
        reaction = self._recovery.check(
            self._clock(),
            remaining=remaining,
            replanned=decision.replanned,
            at_target=decision.at_target and not self._desired,
        )
        if reaction is not None and reaction.rung in (Rung.REFLEX, Rung.ABANDON):
            self._pending = "recovery"
            self._desired = None

    # --- reading ---------------------------------------------------------------------

    def _at_spot(self, target: Target, here: Point, platform: Platform | None) -> bool:
        """Within `ARRIVAL` of the Target's x, on its Platform."""
        if abs(here[0] - target.point[0]) > ARRIVAL or platform is None:
            return False
        return platform == self._world_map().platform_at(target.point)

    def _world_map(self) -> WorldMap:
        world_map = self.read(WORLD_MAP)
        if world_map is None or world_map.minimap is None:
            raise ValueError(
                "no map to plan on: the bot's map isn't known, or has no minimap"
            )
        return world_map

    def _emit_plan_started(self, plan: Plan, target: Point) -> None:
        """
        Record the plan made, as `movement.plan_started` has since Rotation: the
        start is the read the Path was planned from, with its frame's capture
        time (#699).
        """
        transform = self._world_map().minimap
        assert transform is not None
        start = plan.planned.start
        virtual_target = (float(target[0]), float(target[1]))
        self.emit(
            MOVEMENT_PLAN_STARTED,
            plan_started_payload(
                plan.movements,
                marker_of_feet(transform, start),
                marker_of_feet(transform, virtual_target),
                virtual_position=start,
                virtual_target=virtual_target,
                scale=transform.scale,
                read_at=plan.planned.read_at,
            ),
        )


@dataclass
class _Decision:
    """What one decision has learned so far."""

    observation: Observation
    reading: Reading[VirtualPosition]
    #: The client state Main published, read once per decision.
    state: ClientState
    #: The attack the Observation offers (`Hitting.look`); None for none.
    offer: Offer | None = None
    here: Point | None = None
    platform: Platform | None = None
    target: Target | None = None
    replanned: bool = False
    at_target: bool = False


@dataclass(frozen=True)
class _Thought:
    """What the worker found: the Target, and the plan when it made one."""

    target: Target
    arrived: bool = False
    reason: Reason | None = None
    plan: Plan | None = None
    plan_seconds: float = 0.0
    #: The character's walk speed when it was planned, virtual px/s.
    walk_speed: float = 0.0


@dataclass
class Route:
    """
    The Path the Pilot follows, the Target it was planned to, and the move the
    character was last on. Only its walks and its first atomic move are ever
    followed: an atomic move's end plans again (`move_ended`).

    :ivar path: The Path; None when none joins the start to the target.
    :ivar target: The Target it was planned to.
    :ivar walk_speed: The character's walk speed it was planned at, virtual
        px/s: how far a walk goes before the next Observation.
    :ivar index: The move the character was last found on.
    """

    path: Path | None
    target: Target
    walk_speed: float = 0.0
    index: int = 0

    def locate(
        self, here: Point, platform: Platform | None, *, on_rope: bool
    ) -> Move | None:
        """
        The move the character is on, past the walks it finished; None when it
        is off the Path: more than `OFF_PATH` from the move it is on, or on
        another Platform. A Path with no move, or one walked to its end, has
        none either.
        """
        moves = () if self.path is None else self.path.moves
        index = self.index
        while index < len(moves):
            move = moves[index]
            following = moves[index + 1] if index + 1 < len(moves) else None
            if move.kind is MoveKind.WALK or _sideways_fall(move):
                if _on_walk(move, here, platform):
                    if following is not None and _walked(move, here):
                        index += 1
                        continue
                    self.index = index
                    return move
                if following is not None and _at_takeoff(
                    following, here, platform, on_rope=on_rope
                ):
                    index += 1
                    continue
                return None
            if _at_takeoff(move, here, platform, on_rope=on_rope):
                self.index = index
                return move
            return None
        return None

    def atomic(self, move: Move) -> tuple[Move, ...]:
        """
        The moves sent for atomic `move`: a climb up with the step off the
        rope's top onto the Platform that follows it (`Move.tops_out`), which
        `move` alone stops short of.
        """
        moves = () if self.path is None else self.path.moves
        following = moves[self.index + 1] if self.index + 1 < len(moves) else None
        if following is not None and move.kind is MoveKind.CLIMB and following.tops_out:
            return (move, following)
        return (move,)

    def next_atomic(self) -> Move | None:
        """The atomic move right after the move the character is on, if any."""
        moves = () if self.path is None else self.path.moves
        if self.index + 1 >= len(moves):
            return None
        following = moves[self.index + 1]
        if following.kind is MoveKind.WALK or _sideways_fall(following):
            return None
        return following

    def remaining(self, here: Point, platform: Platform | None) -> float | None:
        """
        The seconds left of the Path from `here`, by the graph's own times: the
        Stagnation scalar, which falls as the character walks. None with no
        Path.
        """
        if self.path is None:
            return None
        moves = self.path.moves
        if self.index >= len(moves):
            return 0.0
        move = moves[self.index]
        rest = sum(m.duration for m in moves[self.index + 1 :])
        if move.kind is MoveKind.WALK or _sideways_fall(move):
            length = abs(move.end[0] - move.start[0])
            left = min(abs(move.end[0] - here[0]), length)
            share = 1.0 if length == 0 else left / length
            return rest + share * move.duration
        del platform
        return rest + move.duration


def _sideways_fall(move: Move) -> bool:
    """A fall off a platform's end, walked into: its key is held, as a walk's."""
    return move.kind is MoveKind.FALL and move.direction in _WALK_KEYS


def _direction(move: Move) -> Direction:
    assert move.direction is not None, "a walk goes left or right"
    return move.direction


def _on_walk(move: Move, here: Point, platform: Platform | None) -> bool:
    """On the walk's Platform, within `OFF_PATH` of its stretch in x."""
    if platform is None or platform not in (move.start_on, move.end_on):
        return False
    low, high = sorted((move.start[0], move.end[0]))
    return low - OFF_PATH <= here[0] <= high + OFF_PATH


def _walked(move: Move, here: Point) -> bool:
    """Whether the character reached the walk's end, in its direction."""
    if _direction(move) is Direction.RIGHT:
        return here[0] >= move.end[0]
    return here[0] <= move.end[0]


def _at_takeoff(
    move: Move, here: Point, platform: Platform | None, *, on_rope: bool
) -> bool:
    """On the move's start surface, within `OFF_PATH` of its take-off."""
    if isinstance(move.start_on, Platform):
        on_surface = platform == move.start_on
    else:
        on_surface = on_rope and abs(here[1] - move.start[1]) <= OFF_PATH
    return on_surface and abs(here[0] - move.start[0]) <= OFF_PATH


def _rest_of(walk: Move, here: Point) -> Move:
    """The walk from `here` to its end: what is left of it."""
    length = abs(walk.end[0] - walk.start[0])
    left = abs(walk.end[0] - here[0])
    duration = walk.duration if length == 0 else walk.duration * left / length
    return replace(walk, start=here, duration=duration)


def _xy(point: Point) -> list[float]:
    return [round(float(point[0]), 1), round(float(point[1]), 1)]
