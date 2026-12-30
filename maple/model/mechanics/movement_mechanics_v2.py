"""
Movement Plans in virtual px, and their compilation into Input Sequences.

`MovementHandler` plans a `Path` on the map's `FootholdGraph`, from the
character's virtual position to a virtual target (`compute_path`), and turns
its moves into a Movement Plan (`path_into_movements`): one component per
move, except that consecutive walks (and consecutive climbs) the same way are
one component, cut into pieces of at most `_MAX_TRAVEL_LENGTH`.
`compile_movements` compiles a Movement Plan into an Input Sequence, at
dispatch (ADR 0002).

**Units.** A component's `length` is in virtual px. A walk or a climb lasts its
length at the physics' walk or climb speed; every other move lasts what the
graph says it takes (`_MovementComponent.duration`): a jump its flight, a drop
its fall, a portal its planning time. No compile time is a fixed number of
seconds of its own.

**Where a walk stops** (#503). Given the walk's acceleration and deceleration,
`compile_movements` times two walks by where the character comes to rest
rather than by length alone (`_time_walks`): the plan's last walk, which ends
in a key release, stops short by the slide after the release; and a first walk
whose key is already down is shortened by how far the character has walked
since the frame its position was read on (`read_at`), up to the moment of
compiling.

**Where a jump takes off** (#515). A sideways jump the character walks into,
the same way, presses its jump key as the walk reaches the take-off: no
release goes before it (`_walks_into`), nor before a walk on from a narrow
landing (`_walks_on`), since the next press would undo it one Step later. And
a cut at the Action duration cap that the character would follow into an
edge-departure jump sooner than the next plan can press it is moved past that
jump (`_jump_to_finish`). The pieces of a walk cut at `_MAX_TRAVEL_LENGTH`
each hold to their end on the plan's clock (`_piece_duration`, #521), so the
jump key after them goes down at most one Step past the walk's time, however
many pieces it was cut into.

**A jump walked into against a held key** (#521). When the plan's first walk
goes against a direction key still down (a Continuation the other way) and
runs straight into a jump its way, the character is moving the wrong way at
the walk speed, and how fast it turns with the new key down is not modelled.
So the compile releases that key, waits out the slide (`walk_stop_slide`'s
time, `speed ÷ deceleration`), and walks from rest the read-to-stop distance
further (`_reversal`, `_time_walks`): the take-off is then timed as from rest,
which errs short, by the acceleration's cost, rather than past the edge. Live,
pressing the new key at once took off 46 to 69 px short, in the air once.

**A jump straight up stands still first** (#530). The graph traces a `JUMP`
up with no sideways speed, but the client carries the walk's speed into the
air. A jump straight up off a platform therefore goes down with no direction
key held, once the character has stopped: the walk into it is timed to come
to rest at the take-off (`walk_press_time`, from rest after a reversal), its
key comes up, and the jump key waits out the slide (`_stand_still`). Live,
with the walk's key still down, every such jump of the records took off at
the walk speed (149 px/s) and flew 40 to 50 px sideways: off the open end
of the platform it was to land on, or under a part of it too high to reach.
A jump up into a rope's bottom releases its keys already (`jump_up_on_rope`).

**A vertical take-off the plan opens on, a key still down** (#540). A plan
that opens on a jump straight up or a drop starts where its frame was read;
with a direction key down, the character walked on from there until the
compile and slides on after the release. So the compile walks it back first
(`_walk_back`): the key comes up, the slide is waited out, and a walk the
other way covers that distance from rest, as a walk against a held key into
such a take-off does (`_reversal`, which a drop now joins). Live (runs 28 and
29), all 12 such take-offs went down 28 to 55 px off their spot. A plan that
opens on a walk, its key down, shorter than the character walked since the
read, into a jump straight up turns back the same way (`_turn_back`, #560):
shortened to nothing instead, its 5 tries on runs 30 to 36 went down 34 to
56 px past their spot, and all missed.

**A sideways jump off a rope releases its climb key first** (#561). A climb
cut at the Action cap leaves `down` (or `up`) down, and a plan may open on a
jump off the rope, or climb into one. With `down` held the client climbs on
down the rope and takes no jump: on the descents of runs 29 to 36, 56 of 64
such jumps never left the rope, and 7 of the 8 others left it at its bottom,
not by the jump. So the climb key comes up first, and the jump key waits the gap
`jump_on_rope` leaves after its releases (`single_jump`'s `off_rope`). Off a
platform nothing changes: a jump that grabs a rope has its own shape, and a
release there would only delay a take-off the character walks into.

**A portal is entered on an `up` keydown** (#533). The client takes a portal
on an `up` keydown, a press or a typematic repeat, made within its reach; `up`
merely held enters nothing (runs 28 to 32: walks of 35 to 70 px through or
toward the portal with `up` down and no keydown in reach never entered, and
every `up` held across Actions that owned typematic entered on the next
Action's first repeats). So the walk into a portal presses `up` again when it
is down already but would not own typematic, as when the walk's own key goes
down after it (`_press_up_again`), and so does a portal the plan opens on.
A walk into a portal against a held direction key is a reversal
(`_reversal`), as one into a jump is. A walk into a portal, its key down, that
the character has walked past since the read turns back (`_turn_back`): the
key comes up, the slide is waited out, and the walk the other way, from rest,
covers what the read's age and the slide carried it past.

**No walk inside the read** (#516). A Path that is only a walk no longer than
the start's own uncertainty (half a canvas px on a coarse read) is planned as
no move (`compute_path`'s `resolution`).

**A climb tops out** (#722). A climb up that ends on the Platform at the
rope's or ladder's top (`tops_out`) holds `up` for `climb_top_margin` virtual
px past the top, at the climb speed (`CLIMB_TOP_MARGIN`). The calibrated climb
speed is the steady one; the climb's start is slower, so a climb held for its
length at it stops short. Live (R2, `logs/2026-12-04_12-47-13`), climbs of 31
to 78 px ended 2 to 4 px under the top, on the ladder's tip, where a walk moves
nothing: one stood there holding `right` for 3.5 s until `ladder_reset`. And a
climb of the 2 to 3 px left held `up` for 6 to 18 ms, and moved nothing. Past
the top `up` does nothing on the Platform (a portal within reach of the top
aside: a typematic repeat of `up` would enter it), so the margin costs only its
time.
A climb that stays on the rope (to a jump off it) and a climb down get none: a
rope that goes on below a Platform would carry the character past it.

**Onto a rope from above.** A walk whose next move climbs down onto a rope
holds `down` from its first Step, and its direction stays down through the
climb: the down key grabs the rope as soon as the character is within reach
of it (`ROPE_GRAB_REACH`), wherever the read put the walk's end.

**Which graph moves become which component.**

- `WALK` left or right: `WALK_LEFT`/`WALK_RIGHT`, its length along x. A walk
  across a join adds nothing.
- `FALL` off a platform's end: the walk the same way, since the direction is
  held through the fall. Its length is its drift, `|landing x - take-off x|`,
  which is the walk speed times the fall's time.
- `FALL` off a rope's bottom: `CLIMB_DOWN`, its length the drop, lasting the
  fall's time.
- `CLIMB` up or down: `CLIMB_UP`/`CLIMB_DOWN`, its length along y.
- `JUMP` left, right or up: `JUMP_LEFT`/`JUMP_RIGHT`/`JUMP`, lasting its flight;
  `grabs_rope` when it ends on a rope, `leaves_rope` when it starts on one.
- `DROP`: `JUMP_DOWN`, lasting its fall.
- `TELEPORT`: `TELEPORT_*`; consecutive teleports the same way are one
  component of that many `casts`, as the teleport builder casts them.
- `PORTAL`: `ENTER_PORTAL`.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable, Sequence
from enum import IntEnum
from functools import lru_cache
from itertools import pairwise
from typing import TYPE_CHECKING, Literal, NamedTuple

from botting import PARENT_LOG
from botting.controller import (
    EVENTS,
    NO_COMPONENT,
    OPPOSITES,
    InputState,
    KeyboardInputWrapper,
    get_held_movement_keys,
    key_binds,
    random_delay,
)
from botting.models_abstractions import Skill
from game_data.catalogue import Rope
from maple.actions import movements_v2
from maple.model.navigation.moves import Direction as MoveDirection
from maple.model.navigation.moves import Move, MoveKind, Path, Point
from maple.model.world import Platform

from .physics import walk_press_time, walk_stop_slide

if TYPE_CHECKING:
    from maple.model.navigation.foothold_graph import FootholdGraph
    from maple.model.navigation.foothold_graphs import FootholdGraphs
    from maple.model.world import WorldMap

    from .physics import VRPhysics

logger = logging.getLogger(f"{PARENT_LOG}.{__name__}")

Direction = Literal["left", "right", "up", "down"]

# A `MovementTypes` member's name carries its direction as a suffix, but
# `.name.split("_")[-1].lower()` is a plain `str` to the type checker where every
# builder takes a `Direction`. Going through this table narrows it without a cast, and
# raises on a movement type whose suffix is not a direction.
_DIRECTIONS: dict[str, Direction] = {
    "left": "left",
    "right": "right",
    "up": "up",
    "down": "down",
}


class MovementTypes(IntEnum):
    """
    Enum to hold the different types of movements.
    """

    WALK_LEFT = 1
    WALK_RIGHT = 2
    CLIMB_UP = 3
    CLIMB_DOWN = 4
    JUMP = 5
    JUMP_LEFT = 6
    JUMP_RIGHT = 7
    JUMP_DOWN = 8
    ENTER_PORTAL = 9
    TELEPORT_LEFT = 10
    TELEPORT_RIGHT = 11
    TELEPORT_UP = 12
    TELEPORT_DOWN = 13
    FLASH_JUMP_LEFT = 14
    FLASH_JUMP_RIGHT = 15
    CROUCH = 16
    END_OF_MOVEMENT = 99  # Last movement, used to release any remaining held key.


#: Virtual px a walk or a climb component may be at most: a longer one is cut
#: into equal pieces. Was `_MAX_WALK_SIZE`, 5 minimap px; at 16 virtual px per
#: minimap px (every MSCW minimap, `mag` 4) that is 80.
_MAX_TRAVEL_LENGTH = 80.0

#: Virtual px a climb up that tops out (`_MovementComponent.tops_out`) holds
#: `up` past the top for, at the climb speed (#722): the shortfall of a climb
#: timed at the steady climb speed. R2's climbs stopped up to 4 px under the top
#: (most by 2 to 3); 6 px covers that with a read's noise to spare, about 50 ms
#: at the calibrated climb speed. The default only: `compile_movements` takes
#: its own, so a Trial batch can sweep it.
CLIMB_TOP_MARGIN = 6.0

#: Platforms this narrow (virtual px, right end minus left end) get a
#: direction-stop after a jump or teleport lands on them. Was 5 minimap px;
#: at 16 virtual px each that is 80. The default only: `MovementHandler` carries
#: its own, so a Trial batch can sweep it as a Knob without touching
#: production's value.
_NARROW_PLATFORM_THRESHOLD = 80.0

#: A jump or teleport that takes off this close (virtual px) to its platform's
#: end, in the travel direction, gets the edge-departure flag (PM3). Was 5
#: minimap px, 80 virtual px. Same shape as the threshold above: module default
#: only, `MovementHandler` carries its own per-instance value.
_EDGE_DEPARTURE_THRESHOLD = 80.0

_PRECISION_PRE_STOP = frozenset(
    {
        MovementTypes.JUMP,
        MovementTypes.JUMP_LEFT,
        MovementTypes.JUMP_RIGHT,
        MovementTypes.JUMP_DOWN,
        MovementTypes.ENTER_PORTAL,
    }
)

_JUMPS = frozenset(
    {
        MovementTypes.JUMP,
        MovementTypes.JUMP_LEFT,
        MovementTypes.JUMP_RIGHT,
        MovementTypes.JUMP_DOWN,
    }
)

_CLIMBS = frozenset({MovementTypes.CLIMB_UP, MovementTypes.CLIMB_DOWN})

_TELEPORTS = frozenset(
    {
        MovementTypes.TELEPORT_LEFT,
        MovementTypes.TELEPORT_RIGHT,
        MovementTypes.TELEPORT_UP,
        MovementTypes.TELEPORT_DOWN,
    }
)

#: Walks: the moves the walk's acceleration and slide apply to.
_WALKS = frozenset({MovementTypes.WALK_LEFT, MovementTypes.WALK_RIGHT})

#: Components that are travel along a surface: merged and cut by length.
_TRAVEL = _WALKS | _CLIMBS

# Landing width (PM2) applies to any jump, drop or teleport that lands on a platform.
_NARROW_KINDS = frozenset({MoveKind.JUMP, MoveKind.DROP, MoveKind.TELEPORT})

# Edge departure (PM3) only has a "travel direction" sense for horizontal gestures -
# a platform has a left/right end, not an up/down one.
_EDGE_DEPARTURE_KINDS = frozenset({MoveKind.JUMP, MoveKind.TELEPORT})

_SIDEWAYS = {
    MoveDirection.LEFT: "LEFT",
    MoveDirection.RIGHT: "RIGHT",
    MoveDirection.UP: "UP",
    MoveDirection.DOWN: "DOWN",
}


class _MovementComponent(NamedTuple):
    """
    One component of a Movement Plan.

    :ivar length: Virtual px: along x for a walk (a fall's drift included) and
        for a jump or a sideways teleport, along y for a climb, a fall off a
        rope and an up or down teleport; 0 for a jump straight up, a drop and
        a portal.
    :ivar narrow: This jump, drop or teleport lands on a platform at most
        `narrow_platform_threshold` virtual px wide.
    :ivar edge_departure: This sideways jump or teleport takes off within
        `edge_departure_threshold` virtual px of its platform's end, in the
        travel direction.
    :ivar duration: Seconds it lasts, when that is not its length at the
        physics' speed: a jump's flight (to its landing, or to the rope it
        grabs), a drop's or a fall's time, a portal's planning time. `None`
        for a walk or a climb.
    :ivar grabs_rope: This jump ends on a rope.
    :ivar casts: How many teleports, back to back, a `TELEPORT_*` component is;
        1 for every other component.
    :ivar start: Where it takes off, virtual px; `None` for a plan built by
        hand.
    :ivar end: Where it ends, likewise.
    :ivar leaves_rope: This jump takes off from a rope or a ladder (#561).
    :ivar tops_out: This climb up ends on the Platform at its rope's top: it
        holds `up` past the top by `climb_top_margin` (#722).
    """

    movement_type: MovementTypes
    length: float
    narrow: bool = False
    edge_departure: bool = False
    duration: float | None = None
    grabs_rope: bool = False
    casts: int = 1
    start: Point | None = None
    end: Point | None = None
    leaves_rope: bool = False
    tops_out: bool = False


def _flight(move: _MovementComponent) -> float:
    """
    The seconds a jump's keys are held for: its flight, as the graph traced it.

    :raises ValueError: The component carries none. A jump's hold is never a
        fixed number of seconds.
    """
    if move.duration is None:
        raise ValueError(
            f"{move.movement_type.name} has no duration: a jump lasts its flight, "
            f"which its Movement Plan component carries from the graph's move"
        )
    return move.duration


def compile_movements(
    initial_state: InputState | None,
    *,
    movements: tuple[_MovementComponent, ...],
    handle: int,
    ign: str,
    speed: float,
    climb_speed: float | None = None,
    teleport: Skill | None = None,
    total_duration: float | None = None,
    always_release: bool = False,
    walk_acceleration: float = math.inf,
    walk_deceleration: float = math.inf,
    read_at: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    correlation_id: str | None = None,
    climb_top_margin: float = CLIMB_TOP_MARGIN,
    input_latency: float = 0.0,
) -> KeyboardInputWrapper | None:
    """
    Compiles a Movement Plan into an Input Sequence.

    Module-level and keyed only on plain data so it can be pickled into an
    ActionRequest and run at dispatch (see `controller.compile_and_send`) - a
    `MovementHandler` cannot, since its per-instance `lru_cache` wrappers are not
    picklable. `MovementHandler.movements_into_action` delegates here, so the offline
    lab and the live path compile through the exact same code.

    :param initial_state: The keyboard state before compilation starts - the movement
        keys held, which key owns typematic, and how long it has owned. Passed through
        to the first builder call (the only one that would otherwise query live Win32
        state). Live callers feed it the Held-Keys Ledger; the offline lab feeds it a
        fixture. None falls back to the live query, which is only correct in Main
        Process.
    :param movements: The Movement Plan to compile.
    :param speed: The walk speed, virtual px/s (`VRPhysics.walk_speed`): a walk
        lasts its length at it.
    :param climb_speed: The climb speed, virtual px/s (`VRPhysics.climb_speed`);
        `speed` when not given.
    :param total_duration: When given, compilation stops once the sequence reaches it.
    :param always_release: Force-release every key still held at the end of the
        sequence. This is the flag form of what `_always_release_keys_on_actions`
        used to do by post-processing a compiled Action in the Engine process.
    :param walk_acceleration: Virtual px/s² from rest (`VRPhysics`). With
        `walk_deceleration`, it times the first and last walks by where the
        character stops (`_time_walks`); both infinite (the default), a walk
        lasts its length at `speed`.
    :param walk_deceleration: Virtual px/s² sliding to a stop (`VRPhysics`).
    :param read_at: When the frame the plan's start was read on was captured,
        on `clock`. The character has walked since, when the first walk's key
        is already down. `None`: no lead.
    :param clock: The frames' clock, `time.monotonic`; a test passes its own.
    :param correlation_id: The `_decide()` call's Correlation ID, baked into the
        partial (ADR 0001) and stamped on the Input Sequence, whose key records
        carry it (#538). It changes no Step.
    :param climb_top_margin: Virtual px a climb that tops out holds `up` past
        the top for, at the climb speed (#722).
    :param input_latency: Seconds added to the read's age (`read_at`): the
        screen shows the client late, and the client acts on a key late, so
        the character is that much further along than the capture time says.
        Ignored with no `read_at`.
    :return: The Input Sequence, or None when the plan compiles to nothing.
    :raises ValueError: A jump carries no `duration`, a drop grabs a rope, or a
        teleport is planned with no teleport skill.
    """
    climb = speed if climb_speed is None else climb_speed
    since_read = (
        None if read_at is None else max(0.0, clock() - read_at) + input_latency
    )
    structure = None
    # Components compiled ahead of the plan's own (`_walk_back`): every Step
    # keeps the index of the plan's component it serves, its Provenance.
    shift = 0
    if since_read is not None or not (
        math.isinf(walk_acceleration) and math.isinf(walk_deceleration)
    ):
        held_keys = _held_keys(handle, initial_state)
        back = None if since_read is None else _walk_back(movements, held_keys)
        if back is not None:
            movements, shift = (back, *movements), 1
        turned = (
            None
            if since_read is None
            else _turn_back(movements, held_keys, speed * since_read)
        )
        if turned is not None:
            movements = turned
        against = _reversal(movements, held_keys)
        movements = _time_walks(
            movements,
            held_keys,
            # A walk turned back is measured from where the character is now,
            # not from the read: the read's age is in its length already.
            since_read=0.0 if turned is not None else since_read,
            speed=speed,
            acceleration=walk_acceleration,
            deceleration=walk_deceleration,
            reversal=against is not None,
        )
        if against is not None:
            # The key the first walk goes against comes up first, and the walk
            # waits out the slide: its builder appends to this (#521).
            structure = KeyboardInputWrapper(
                handle,
                [against],
                ["keyup"],
                [_stop_time(speed, walk_deceleration)],
                initial_state=initial_state,
            )
    if (
        structure is None
        and movements
        and _standing(movements[0])
        and {"left", "right"} & _held_keys(handle, initial_state)
    ):
        # The plan opens on a jump straight up with a direction key still down
        # (a Continuation): the character stops before it takes off (#530).
        structure = _stand_still(
            KeyboardInputWrapper(handle, [], [], [], initial_state=initial_state),
            speed,
            walk_deceleration,
        )
    # Where the sequence is cut: the Action duration cap, moved to the end of a
    # jump compiled past it (`_jump_to_finish`).
    cut_at = total_duration
    finishing: int | None = None
    # Where the walk being compiled ends on the plan's clock (`_piece_duration`).
    walk_end: float | None = None
    for origin, (move, upcoming_move) in enumerate(pairwise(movements)):
        # Provenance: every Step the builders below emit belongs to component `origin`.
        # The cursor moves here, ahead of the build, because a builder appends and
        # inserts as it goes and the wrapper stamps each Step as it lands - no
        # after-the-fact tail-fill, which an `insert` in the middle of a component
        # would misalign. The first component is the exception: its builder
        # *constructs* the wrapper, so there is no object to set the cursor on until it
        # returns, and its Steps are stamped `NO_COMPONENT` by default. `attribute`
        # below claims them.
        if structure is not None:
            structure.current_origin = max(0, origin - shift)
        move_type = move.movement_type
        match move_type:
            case MovementTypes.WALK_LEFT | MovementTypes.WALK_RIGHT:
                direction = _direction_of(move)
                secondary: Direction | None = None
                if upcoming_move.movement_type in (
                    MovementTypes.ENTER_PORTAL,
                    MovementTypes.CLIMB_UP,
                ):
                    secondary = "up"
                    release_keys = "down"
                    # TODO - See if duration needs to be extended
                elif upcoming_move.movement_type is MovementTypes.CLIMB_DOWN:
                    # TODO - See if duration needs to be extended
                    secondary = "down"
                    release_keys = "up"
                else:
                    release_keys = ["up", "down"]
                if upcoming_move.movement_type is MovementTypes.ENTER_PORTAL:
                    structure = _press_up_again(
                        handle, structure, initial_state, direction
                    )
                duration, walk_end = _piece_duration(
                    movements, origin, structure, walk_end, speed
                )
                structure = movements_v2.move(
                    handle,
                    direction,
                    secondary,
                    duration=duration,
                    structure=structure,
                    release_keys=release_keys,
                    initial_state=initial_state,
                )

            case MovementTypes.CLIMB_UP | MovementTypes.CLIMB_DOWN:
                direction = _direction_of(move)
                secondary = None
                # A climb carries the next walk's direction, so the character steps
                # off the rope's end straight into it. A fall off a rope's bottom
                # (a climb with a duration) does not: held in the air, the
                # direction would carry it sideways off its landing.
                if move.duration is None:
                    if upcoming_move.movement_type is MovementTypes.WALK_LEFT:
                        secondary = "left"
                    elif upcoming_move.movement_type is MovementTypes.WALK_RIGHT:
                        secondary = "right"
                duration = _seconds(move, climb)
                if move.tops_out:
                    # Past the top, so the character steps off the tip (#722).
                    duration += climb_top_margin / climb
                structure = movements_v2.move(
                    handle,
                    direction,
                    secondary,
                    duration=duration,
                    structure=structure,
                    initial_state=initial_state,
                )

            case (
                MovementTypes.JUMP | MovementTypes.JUMP_LEFT | MovementTypes.JUMP_RIGHT
            ):
                jump_key = key_binds(ign)["jump"]
                flight = _flight(move)
                if move.grabs_rope and move_type is MovementTypes.JUMP:
                    # Straight up into a rope's bottom (#111): its own shape, which
                    # holds `up` into the climb.
                    structure = movements_v2.jump_up_on_rope(
                        handle,
                        jump_key,
                        structure=structure,
                        initial_state=initial_state,
                        duration=flight,
                    )
                elif move.grabs_rope:
                    side: Literal["left", "right"] = (
                        "left" if move_type is MovementTypes.JUMP_LEFT else "right"
                    )
                    structure = movements_v2.jump_on_rope(
                        handle,
                        side,
                        jump_key,
                        structure=structure,
                        initial_state=initial_state,
                        duration=flight,
                    )
                else:
                    direction = (
                        "up" if move_type is MovementTypes.JUMP else _direction_of(move)
                    )
                    structure = movements_v2.single_jump(
                        handle,
                        direction,
                        jump_key,
                        structure=structure,
                        initial_state=initial_state,
                        duration=flight,
                        off_rope=move.leaves_rope,
                    )
                    if not _walks_on(move, upcoming_move):
                        structure = _narrow_stop(structure, move)

            case MovementTypes.JUMP_DOWN:
                if move.grabs_rope:
                    raise ValueError(
                        "JUMP_DOWN grabs a rope: a drop lands on a platform only"
                    )
                jump_key = key_binds(ign)["jump"]
                structure = movements_v2.single_jump(
                    handle,
                    "down",
                    jump_key,
                    structure=structure,
                    initial_state=initial_state,
                    duration=_flight(move),
                )
                structure = _narrow_stop(structure, move)

            case MovementTypes.ENTER_PORTAL:
                structure = _press_up_again(handle, structure, initial_state)
                structure = movements_v2.move(
                    handle,
                    "up",
                    duration=_seconds(move, speed),
                    structure=structure,
                    initial_state=initial_state,
                )

            case (
                MovementTypes.TELEPORT_LEFT
                | MovementTypes.TELEPORT_RIGHT
                | MovementTypes.TELEPORT_UP
                | MovementTypes.TELEPORT_DOWN
            ):
                if teleport is None:
                    raise ValueError(
                        f"{move_type.name} is in the Movement Plan, but no teleport "
                        f"skill was supplied to compile it with."
                    )
                direction = _direction_of(move)
                repeat_key = None
                if upcoming_move.movement_type in (
                    MovementTypes.ENTER_PORTAL,
                    MovementTypes.CLIMB_UP,
                ):
                    repeat_key = "up"
                structure = movements_v2.teleport(
                    handle,
                    ign,
                    direction,
                    teleport,
                    move.casts,
                    structure=structure,
                    repeat_key=repeat_key,
                    initial_state=initial_state,
                )
            case (
                MovementTypes.FLASH_JUMP_LEFT
                | MovementTypes.FLASH_JUMP_RIGHT
                | MovementTypes.CROUCH
            ):
                raise NotImplementedError(f"{move_type.name} builder not implemented")
            case _:
                raise NotImplementedError(f"Unhandled movement type {move_type!r}")

        structure.attribute(max(0, origin - shift))

        if finishing is not None and origin >= finishing:
            # The jump compiled past the cap has taken off: the cut moves to
            # the end of its flight, and another jump may follow it too near.
            # When nothing follows, the plan ends there: no cut, so its keys
            # come up as any plan's do.
            finishing = None
            cut_at = (
                None
                if upcoming_move.movement_type is MovementTypes.END_OF_MOVEMENT
                else structure.duration
            )
        if finishing is None and cut_at is not None and structure.duration >= cut_at:
            finishing = _jump_to_finish(
                movements,
                origin,
                structure.duration - cut_at,
                since_read,
                speed,
                structure.keys_held,
            )
        # Else just consider current move and disregard previous.
        if (
            finishing is None
            and cut_at is not None
            and structure.duration >= cut_at
            and not _finish_instead_of_cut(
                movements,
                origin,
                structure.duration - cut_at,
                since_read,
                walk_stop_slide(speed, walk_deceleration) / speed,
            )
        ):
            structure = structure.truncate(cut_at)
            # The cut lands mid-walk with the horizontal key still down, and the
            # next chunk opens on a jump or a portal - a move that misses unless
            # the character is standing still. Release the direction so the next
            # chunk starts from a stopped position.
            #
            # Appended to the *truncated* copy, not to `structure` ahead of the
            # cut: `truncate` copies Steps `while result.duration < limit`, and
            # this branch is only reached once the duration has already passed
            # the limit, so a release appended before the call is past the budget
            # by construction and is never copied. That is issue #100 - the
            # pre-stop had never emitted a Step on any path.
            #
            # Reading `keys_held` off the copy rather than off the full sequence
            # also keeps the release honest: a direction whose keydown fell past
            # the cut is not down, and releasing it would be a phantom release
            # (**A6**).
            #
            # The zero-delay Step still costs `OVERHEAD`, so the sequence
            # overshoots `total_duration` by ~1ms. `truncate` already overshoots
            # by the delay of the Step that crosses the limit, so this stays
            # inside the existing contract rather than widening it.
            if (
                upcoming_move.movement_type in _PRECISION_PRE_STOP
                or upcoming_move.edge_departure
            ):
                held_dir = _held_direction(structure)
                if held_dir:
                    structure.append(held_dir, "keyup", 0)
            break
        elif upcoming_move.edge_departure:
            # An edge departure wants the same stop even when no cut lands here -
            # unlike `_PRECISION_PRE_STOP`, which only ever fires as a side effect
            # of truncation. Safe to append directly to `structure` (not a
            # truncated copy): this branch is only reached when no truncation
            # happened this iteration, so the append issue #100 guards against
            # does not apply here.
            held_dir = _held_direction(structure)
            if held_dir and not _walks_into(upcoming_move, held_dir):
                structure.append(held_dir, "keyup", 0)
        elif _standing(upcoming_move):
            structure = _stand_still(structure, speed, walk_deceleration)
    else:
        # Loop ran to completion (no truncation): release any keys still held
        # so the last Step satisfies the Terminal Release invariant. `move`
        # never reaches the END_OF_MOVEMENT sentinel appended by
        # `_path_into_movements_uncached` (zip stops one short of it), so this
        # can't be handled as a movement-type case in the loop body above.
        if structure is not None:
            keys = [
                key
                for key in structure.keys_held
                if key not in structure.forced_key_releases
            ]
            if keys:
                events: list[EVENTS] = ["keyup"] * len(keys)
                # No component produced this release - it closes the sequence, not a
                # gesture - so it carries the sentinel rather than inheriting the last
                # component the cursor named. Same reasoning as the precision pre-stop,
                # whose cursor `truncate` resets for it.
                structure.current_origin = NO_COMPONENT
                structure.append(keys, events, 0)

    if always_release and structure is not None:
        for key in structure.keys_held:
            if key not in structure.forced_key_releases:
                structure.forced_key_releases.append(key)
    if structure is not None:
        structure.correlation_id = correlation_id
    return structure


def _piece_duration(
    movements: tuple[_MovementComponent, ...],
    origin: int,
    structure: KeyboardInputWrapper | None,
    walk_end: float | None,
    speed: float,
) -> tuple[float, float]:
    """
    How long walk `movements[origin]`'s builder holds its key, and where the
    walk ends on the plan's clock (#521).

    A walk the planner cut into pieces (`_cut`) is one walk: each piece holds
    until its end on the plan's clock, not for its own time from where the
    piece before it ended. A builder's last repeat runs up to one Step past
    its limit, so pieces timed from the sequence's own end would add that up,
    one Step per piece: the jump key of a two-piece walk into an edge jump
    went down up to two Steps late, against the one `TAKEOFF_STEP` allows.
    """
    move = movements[origin]
    duration = _seconds(move, speed)
    now = 0.0 if structure is None else structure.duration
    previous = movements[origin - 1] if origin > 0 else None
    if (
        walk_end is not None
        and previous is not None
        and previous.movement_type is move.movement_type
    ):
        end = walk_end + duration
        return max(0.0, end - now), end
    return duration, now + duration


def _seconds(move: _MovementComponent, speed: float) -> float:
    """How long `move` lasts: its `duration`, or else its length at `speed`."""
    return move.length / speed if move.duration is None else move.duration


def _held_keys(handle: int, initial_state: InputState | None) -> set[str]:
    """The movement keys down as the sequence starts, as `movements_v2` reads them."""
    if initial_state is not None:
        return set(initial_state.held_keys)
    return set(get_held_movement_keys(handle))


def _press_up_again(
    handle: int,
    structure: KeyboardInputWrapper | None,
    initial_state: InputState | None,
    direction: Direction | None = None,
) -> KeyboardInputWrapper | None:
    """
    Release `up` ahead of a portal's press when it is down already but would
    not own typematic, so the builder after this presses it anew (#533):
    the walk into the portal (its key `direction`) or the portal itself.

    The client enters a portal on an `up` keydown, a press or a repeat, in
    its reach. A key down that does not own typematic repeats nothing
    (`KeyboardInputWrapper.fill`, A7), so an `up` held from an earlier
    Action, with a direction key pressed after it (or any key released
    since), sends no keydown at the portal: five tries of runs 28 to 32
    walked through the portal so, `up` down all along, and none entered.

    `up` that owns typematic, its walk's key down already, is left alone:
    the walk's fill repeats it, which is how every such held `up` of those
    runs entered. Returns `structure` with the release appended, or a new
    one holding it when there was none yet; `structure` unchanged when `up`
    is up, or down and repeating.
    """
    if structure is None:
        held = _held_keys(handle, initial_state)
        owner = initial_state.typematic_owner if initial_state is not None else None
    else:
        held, owner = structure.keys_held, structure.typematic_owner
    if "up" not in held:
        return structure
    if owner == "up" and (direction is None or direction in held):
        return structure
    if structure is None:
        return KeyboardInputWrapper(
            handle, ["up"], ["keyup"], [next(random_delay)], initial_state=initial_state
        )
    structure.append("up", "keyup", next(random_delay))
    return structure


def _reversal(
    movements: Sequence[_MovementComponent], held_keys: set[str]
) -> str | None:
    """
    The direction key to release before the plan's first walk, which goes
    against it and runs straight into a sideways jump its own way (#521),
    into a jump straight up (#530), a drop (#540) or a portal (#533); `None`
    when the plan does not start so.

    A Continuation the other way leaves the character walking the wrong way
    at the walk speed. With the walk's key pressed at once, how fast it turns
    is not modelled, and the take-off it walks into lands wherever the turn
    put it: live, 46 to 69 px short of its point, once in the air off a
    slope's end. Released instead, it slides to rest at the walk's
    deceleration, and the walk after it is timed from rest (`_time_walks`).
    """
    run = _walk_run(movements, 0, 1)
    if not run or run.stop >= len(movements):
        return None
    way = _direction_of(movements[0])
    against = OPPOSITES[way]
    if way in held_keys or against not in held_keys:
        return None
    upcoming = movements[run.stop]
    # A jump straight up after the walk wants the character at rest on its
    # take-off, as much as a sideways one wants it walking into it (#530); a
    # drop wants it on its take-off, which the turn left untimed missed by 52
    # to 90 px on run 29 (#540). A portal wants its `up` keydowns in its reach:
    # with the turn untimed they went 29 to 66 px short of it, three times in
    # runs 28 and 31 (#533).
    return (
        against
        if _walks_into(upcoming, way)
        or _standing(upcoming)
        or upcoming.movement_type
        in (MovementTypes.JUMP_DOWN, MovementTypes.ENTER_PORTAL)
        else None
    )


def _turn_back(
    movements: Sequence[_MovementComponent], held_keys: set[str], lead: float
) -> tuple[_MovementComponent, ...] | None:
    """
    The plan, its first walk turned around, when that walk runs into a portal
    (#533) or a jump straight up (#560) with its key down and the character
    has walked further since the read than the walk is long (`lead`, the walk
    speed times the read's age): it is past the take-off already. `None` when
    the plan does not start so.

    A walk into a jump straight up longer than the lead by less than the
    slide still stops past its take-off, by what is left of the slide (up to
    14 px at the records' physics): its key comes up at once, and the jump
    waits the slide out (`_stand_still`). It is not turned back: no record
    has that shape, so it is left as it was until a live run shows it.

    Each piece of the walk becomes one the other way, together as long as
    the character is past the take-off now. The walk then goes against the
    held key, a reversal (`_reversal`): the key comes up, the slide is
    waited out, and the walk back, from rest, is timed from where the
    character is at the compile (`_time_walks`, with no read age left).

    Kept on, the walk ends at once and the take-off comes where the
    character already is, past it. A portal's `up` keydowns: on run 32 (C1
    and C2's first tries, read 0.34 and 0.38 s before the keys), 22 to 41 px
    past, out of its reach both times. A jump straight up, once the slide is
    waited out (`_stand_still`): on runs 30, 31 and 36, walks of 0.1 to 22.8
    px read 0.11 to 0.35 s before the compile, 34 to 56 px past, and all 5
    missed the platform above.
    """
    if not movements or movements[0].movement_type not in _WALKS:
        return None
    run = _walk_run(movements, 0, 1)
    if run.stop >= len(movements):
        return None
    upcoming = movements[run.stop]
    if not (
        upcoming.movement_type is MovementTypes.ENTER_PORTAL or _standing(upcoming)
    ):
        return None
    way = _direction_of(movements[0])
    if way not in held_keys or OPPOSITES[way] in held_keys:
        return None
    length = sum(movements[i].length for i in run)
    if lead <= length or length <= 0:
        return None
    back = MovementTypes.WALK_LEFT if way == "right" else MovementTypes.WALK_RIGHT
    past = lead - length
    turned = tuple(
        movements[i]._replace(
            movement_type=back,
            length=past * movements[i].length / length,
            duration=None,
        )
        for i in run
    )
    return (*turned, *movements[run.stop :])


def _walk_back(
    movements: Sequence[_MovementComponent], held_keys: set[str]
) -> _MovementComponent | None:
    """
    The walk back to a vertical take-off the plan opens on, while a direction
    key is down (a Continuation): a walk of no length the other way, which
    `_reversal` and `_time_walks` then time from the read (#540). `None` when
    the plan does not open so.

    The plan starts where the frame was read. With a direction key down, the
    character has walked on from there at `speed` until the compile, the
    read's age, and slides on once the key comes up: a jump straight up
    (#530) or a drop then goes down that far from its take-off. On runs 28
    and 29, all 12 such take-offs were 28 to 55 px off their spot, more with
    an older read; walked to (a walk from rest, or with its key down), 16 of
    17 vertical take-offs were within 15 px. Walked back, the key comes
    up, the slide is waited out, and the walk covers the read-to-stop
    distance from rest (`_time_walks`'s reversal), as a walk against a held
    key into such a take-off already does.

    A sideways jump is not walked back: one the character walks into is
    already past its take-off (only a new plan from where it is could
    help), and one the other way would become such a reversal, whose
    take-off ran 26 to 41 px short on run 29, as far as pressing it at once
    did (#540's report). Nor is a take-off with a climb key down: on a rope,
    a direction key moves nothing.
    """
    if not movements:
        return None
    first = movements[0]
    if not (_standing(first) or first.movement_type is MovementTypes.JUMP_DOWN):
        return None
    sideways = held_keys & {"left", "right"}
    if len(sideways) != 1 or held_keys & {"up", "down"}:
        return None
    way = OPPOSITES[next(iter(sideways))]
    walk = MovementTypes.WALK_LEFT if way == "left" else MovementTypes.WALK_RIGHT
    return _MovementComponent(walk, 0.0, start=first.start, end=first.start)


def _walk_run(movements: Sequence[_MovementComponent], start: int, step: int) -> range:
    """
    The indices of the walks the same way as `movements[start]`, from `start`
    on, forwards (`step` 1) or backwards (-1): one walk the planner cut into
    pieces. Empty when `movements[start]` is no walk.
    """
    first = movements[start]
    if first.movement_type not in _WALKS:
        return range(start, start)
    end = start
    while (
        0 <= end + step < len(movements)
        and movements[end + step].movement_type is first.movement_type
    ):
        end += step
    return range(min(start, end), max(start, end) + 1)


def _time_walks(
    movements: tuple[_MovementComponent, ...],
    held_keys: set[str],
    *,
    since_read: float | None,
    speed: float,
    acceleration: float,
    deceleration: float,
    reversal: bool = False,
) -> tuple[_MovementComponent, ...]:
    """
    The plan, with its first and last walks timed by where the character
    comes to rest (#503), as a `duration` on each of their pieces.

    - **The last walk**, which the sequence's final release ends, holds its
      key only until the slide after the release carries the character the
      rest of the way (`walk_press_time`).
    - **The first walk, its key already down** (a Continuation): the character
      has walked at `speed` from the frame its position was read on until now,
      `since_read` seconds, so that much less is left to walk. Without it, a
      plan compiled from a read 0.2 to 0.4 s old walks 30 to 60 px past its
      end (the live record of #503).
    - **The first walk, against a held key** (`reversal`, #521): the compile
      releases that key and waits out the slide before the walk's key goes
      down (`_reversal`). The character walked the wrong way at `speed` from
      the read until now, then slides `walk_stop_slide` further, so the walk,
      from rest, is that much longer. A jump or a drop follows that walk, so
      it is never also the last. The walk may have no length of its own: the
      walk back to a vertical take-off the plan opens on (`_walk_back`). A
      walk turned back to a portal the character has passed (`_turn_back`)
      is measured from where it is at the compile: it comes with no
      `since_read`, so only the slide is added.

    - **A walk into a jump straight up** (#530) holds its key, as the last
      walk does, only until the slide carries the character to the take-off:
      the jump goes down once it stands there (`_stand_still`). As the plan's
      first walk, it is shortened by the walk since the read when its key is
      down already, and timed from rest, the read-to-stop distance longer,
      after a reversal.

    When the first walk is also the last, both apply. The last walk starts
    from rest only when it is the plan's first move and its key is up; after
    any other move it counts as moving, which errs short, by at most the
    acceleration's cost (`speed² ÷ 2 acceleration`), rather than long. A
    walk into a jump straight up counts the same way.

    Every other component is left as it was: a walk lasting its length at
    `speed`.
    """
    if len(movements) < 2:
        return movements
    timed = list(movements)
    first = _walk_run(movements, 0, 1)
    held = bool(first) and _direction_of(movements[0]) in held_keys
    lead = speed * since_read if held and since_read is not None else 0.0
    # How far behind the read, the wrong way, a walk after a reversal starts.
    back = (
        speed * (since_read or 0.0) + walk_stop_slide(speed, deceleration)
        if first and reversal
        else 0.0
    )
    # The END_OF_MOVEMENT sentinel closes every plan: the last move is before it.
    last = _walk_run(movements, len(movements) - 2, -1)

    def length(run: range) -> float:
        return sum(movements[i].length for i in run)

    def spread(run: range, seconds: float) -> None:
        total = length(run)
        for i in run:
            share = movements[i].length / total if total > 0 else 1 / len(run)
            timed[i] = movements[i]._replace(duration=seconds * share)

    def press(distance: float, *, moving: bool) -> float:
        return walk_press_time(
            distance,
            speed=speed,
            acceleration=acceleration,
            deceleration=deceleration,
            moving=moving,
        )

    if first and first == last:
        spread(first, press(length(first) - lead, moving=held))
        return tuple(timed)
    if first and held:
        spread(first, max(0.0, length(first) - lead) / speed)
    elif first and reversal:
        spread(first, (length(first) + back) / speed)
    if last:
        spread(last, press(length(last), moving=last.start > 0 or held))
    for index, move in enumerate(movements):
        if not _standing(move) or index == 0:
            continue
        run = _walk_run(movements, index - 1, -1)
        if not run:
            continue
        if run == first and reversal:
            spread(run, press(length(run) + back, moving=False))
        elif run == first:
            spread(run, press(length(run) - lead, moving=held))
        else:
            spread(run, press(length(run), moving=True))
    return tuple(timed)


def _standing(move: _MovementComponent) -> bool:
    """
    Whether `move` is a jump straight up off a platform, which the character
    must make standing still (#530). One into a rope's bottom is not:
    `jump_up_on_rope` releases its keys itself.
    """
    return move.movement_type is MovementTypes.JUMP and not move.grabs_rope


def _stand_still(
    structure: KeyboardInputWrapper, speed: float, deceleration: float
) -> KeyboardInputWrapper:
    """
    Release the direction key still down before a jump straight up, and wait
    out the slide before the jump key: `speed ÷ deceleration`, the time to
    stop from the walk speed (#530). The client carries the speed the
    character has at take-off through the jump, which the graph's straight-up
    arc does not.
    """
    held: list[str] = sorted(k for k in structure.keys_held if k in ("left", "right"))
    if held:
        events: list[EVENTS] = ["keyup"] * len(held)
        structure.append(held, events, _stop_time(speed, deceleration))
    return structure


def _stop_time(speed: float, deceleration: float) -> float:
    """Seconds to slide to a stop from `speed`; none with no deceleration given."""
    return 0.0 if math.isinf(deceleration) else speed / deceleration


def _finish_instead_of_cut(
    movements: tuple[_MovementComponent, ...],
    origin: int,
    overrun: float,
    since_read: float | None,
    slide_time: float,
) -> bool:
    """
    Whether to compile the plan to its end rather than cut it at the Action
    duration cap, because the cut lands in its last walk too near the stop for
    the next plan to make it (#503).

    A cut leaves the direction key down (a Continuation), and the next plan
    can release it only once the next position is read and compiled: about
    `since_read` seconds, what this plan's own read took. If less of the last
    walk is left after the cut than that, plus the slide's worth of walk
    (`slide_time`), the character walks past the target before anything can
    stop it: the live record walked 60 to 70 px past it that way. Finishing
    the walk here instead stops it where `_time_walks` timed it to.

    :param origin: The component being compiled when the cap was reached.
    :param overrun: Seconds the sequence runs past the cap so far.
    """
    if since_read is None:
        return False
    last = _walk_run(movements, len(movements) - 2, -1)
    if origin not in last:
        return False
    left = overrun + sum(movements[i].duration or 0.0 for i in last if i > origin)
    return left < since_read + slide_time


def _jump_to_finish(
    movements: tuple[_MovementComponent, ...],
    origin: int,
    overrun: float,
    since_read: float | None,
    speed: float,
    held: set[str],
) -> int | None:
    """
    The edge-departure jump to compile past the Action duration cap rather
    than cut before, because the character walks into it and the next plan
    could not press its jump key in time (#515); `None` to cut as usual.

    A cut leaves the direction key down (a Continuation), and the character
    walks on. The next plan presses keys only once a frame captured after the
    cut is read and compiled: up to one read after the cut until that frame,
    then one read more, each about `since_read`. A frame captured in the air
    plans nothing, so when the cut lands in a jump's flight, only the walk
    after its landing counts. If the character reaches the jump's take-off
    sooner than that, it walks past it, off the platform's end when the
    take-off lies near it (live: cut to next keys 0.25 s at a `since_read` of
    0.13, and the next plan's jump went down in the air). Finishing the jump
    here takes off where the plan times it.

    :param origin: The component being compiled when the cap was reached.
    :param overrun: Seconds the sequence runs past the cap so far.
    :param held: The keys down at the end of component `origin`.
    :return: The index of that jump in `movements`.
    """
    if since_read is None:
        return None
    left = overrun if movements[origin].movement_type in _WALKS else 0.0
    for index in range(origin + 1, len(movements)):
        move = movements[index]
        if move.movement_type in _WALKS:
            if _direction_of(move) not in held:
                return None
            left += _seconds(move, speed)
            continue
        if (
            move.edge_departure
            and any(_walks_into(move, key) for key in held)
            and left < 2 * since_read
        ):
            return index
        return None
    return None


def _walks_into(move: _MovementComponent, held_dir: str) -> bool:
    """
    Whether `move` is a sideways jump the character walks straight into: its
    direction is `held_dir`, the key already down (#515).

    Such a jump takes off where its jump key goes down, so the key goes down
    as the walk reaches the take-off, with no stop before it. The edge
    departure's release (PM3) would come straight back up as the jump presses
    its direction again, one Step later: a release the game never sees, which
    only delays the take-off by one input delay (five for a jump onto a rope,
    `jump_on_rope`). At the walk speed, the take-off then lands past its
    point; at a platform's open end, past the end, and the jump never happens.
    """
    match move.movement_type:
        case MovementTypes.JUMP_LEFT:
            return held_dir == "left"
        case MovementTypes.JUMP_RIGHT:
            return held_dir == "right"
        case _:
            return False


def _walks_on(jump: _MovementComponent, upcoming: _MovementComponent) -> bool:
    """
    Whether the plan walks on from `jump`'s landing the way it jumped (#515).

    The narrow landing's stop is then left out: the walk presses the
    direction again one Step after its release, a release the game never
    sees. Left in, it only makes the walk a fresh press, whose last repeat
    can run one Step past its time and so carry a jump after it past its
    take-off; and it hides that the character walks into that jump
    (`_jump_to_finish`).
    """
    return upcoming.movement_type in _WALKS and _walks_into(
        jump, _direction_of(upcoming)
    )


def _direction_of(move: _MovementComponent) -> Direction:
    """The direction key `move`'s type ends in: a walk's, a climb's, a sideways
    jump's or a teleport's."""
    return _DIRECTIONS[move.movement_type.name.split("_")[-1].lower()]


def _held_direction(structure: KeyboardInputWrapper) -> str | None:
    """A horizontal direction key `structure` leaves down, if any."""
    return next((k for k in structure.keys_held if k in ("left", "right")), None)


def _narrow_stop(
    structure: KeyboardInputWrapper, move: _MovementComponent
) -> KeyboardInputWrapper:
    """
    Narrow platform: release the horizontal key on landing so the character
    doesn't walk off the edge after touching down.
    """
    if move.narrow:
        held_dir = _held_direction(structure)
        if held_dir:
            structure.append(held_dir, "keyup", 0)
    return structure


class MovementHandler:
    """
    Plans Paths on a map's `FootholdGraph` and turns them into Movement Plans.

    **The graph follows the character's stats.** Its jump ranges and times
    depend on the jump arc, so the graph is built per `VRPhysics`: a path is
    planned on the graph of the physics it is asked with. A change of speed or
    jump stat is a new `VRPhysics`, and the next Path is planned on its graph.

    **The graphs are built off the decision loop** (`FootholdGraphs`, #430).
    `ready_graph` never blocks: while the graph of the current physics builds,
    it returns `None` and the live planner holds. `graph` and `compute_path`
    block until the graph is built, for offline callers.
    """

    _CACHE_MAXSIZE = 256  # bounded: plans for stale positions age out

    def __init__(
        self,
        handle: int,
        world_map: WorldMap,
        ign: str,
        teleport: Skill | None = None,
        *,
        narrow_platform_threshold: float | None = None,
        edge_departure_threshold: float | None = None,
        graphs: FootholdGraphs | None = None,
    ) -> None:
        """
        :param world_map: The map the paths are planned on.
        :param teleport: The character's teleport skill: with it, the graph
            holds teleport moves.
        :param narrow_platform_threshold: Platform width (virtual px) at or
            below which a jump, drop or teleport onto it is marked `narrow`, so
            compilation adds the landing direction-stop. `None` is the module
            default, which is what production wants. It is per-instance because
            it is a **Knob** a Trial batch sweeps (`maple.calibration.specs.Knobs`),
            and it shapes the Movement Plan here, in the Engine -
            `compile_movements` reads the component's `narrow` flag and never the
            threshold, so the send path is untouched.
        :param edge_departure_threshold: Distance (virtual px) from a platform's
            end, in the travel direction, within which a jump or teleport's
            take-off is marked `edge_departure`, so compilation adds the
            pre-departure stop. Same shape as `narrow_platform_threshold`: `None`
            is the module default, per-instance because it is a Knob, and read by
            `compile_movements` only through the component's `edge_departure` flag.
        :param graphs: The map's graphs, shared with the other handlers of the
            Bot so a graph is built once however many DecisionMakers plan
            (`BotData.foothold_graphs`). `None` keeps graphs of its own.
        :raises ValueError: `graphs` are another map's, or disagree with
            `teleport`.
        """
        # Imported here: `maple.model.navigation` imports this package's
        # `physics`, so a module-level import would be circular.
        from maple.model.navigation.foothold_graphs import FootholdGraphs

        if graphs is None:
            graphs = FootholdGraphs(world_map, teleport=teleport is not None)
        elif graphs.world_map is not world_map or graphs.teleport != (
            teleport is not None
        ):
            raise ValueError(
                "the graphs given are another map's, or disagree on teleport"
            )
        self.graphs = graphs
        self.handle = handle
        self.world_map = world_map
        self.ign = ign
        self.teleport = teleport
        self.narrow_platform_threshold = (
            _NARROW_PLATFORM_THRESHOLD
            if narrow_platform_threshold is None
            else narrow_platform_threshold
        )
        self.edge_departure_threshold = (
            _EDGE_DEPARTURE_THRESHOLD
            if edge_departure_threshold is None
            else edge_departure_threshold
        )
        # Per-instance, bounded caches: an `@lru_cache` on the method itself would key
        # on `self`, pinning every handler ever created in memory for the process
        # lifetime. Binding the cache here scopes it to this instance, so it's freed
        # when the handler is.
        self._compute_path = lru_cache(maxsize=self._CACHE_MAXSIZE)(
            self._compute_path_uncached
        )
        self.path_into_movements = lru_cache(maxsize=self._CACHE_MAXSIZE)(
            self._path_into_movements_uncached
        )

    def graph(self, physics: VRPhysics) -> FootholdGraph:
        """The graph of `physics`; blocks until it is built (offline callers)."""
        return self.graphs.graph(physics)

    def ready_graph(self, physics: VRPhysics) -> FootholdGraph | None:
        """
        The graph of `physics` if it is built; otherwise `None`, and it is
        built off the caller's thread. Never blocks on a build.
        """
        return self.graphs.ready(physics)

    def compute_path(
        self,
        start: Point,
        goal: Point,
        physics: VRPhysics,
        *,
        graph: FootholdGraph | None = None,
        resolution: float = 0.0,
    ) -> Path | None:
        """
        The quickest Path from `start` to `goal`, in virtual px, on the graph of
        `physics`.

        **No walk inside the read** (#516). A Path that is nothing but a walk
        no longer than `resolution` is planned as no move (`Path(())`): the
        start is known only to that, so the read cannot tell the character
        from the goal, and the walk carries it to the read's other side. The
        live record walked 7 and 9 px either side of a ladder's x for minutes,
        each walk flipping a coarse read from one side to the other.

        :param graph: That graph, as `ready_graph` returned it: the live
            planner passes it, so the Path is planned on it even if it has
            since been dropped from the kept graphs. `None` blocks until the
            graph of `physics` is built (offline callers).
        :param resolution: How far off `start`'s x may be, virtual px: half a
            canvas px for a coarse read, 0 for an exact one.
        :return: `None` when no path joins them, or when either lies on no
            platform or rope (the character in the air, say): the caller plans
            again from its next position.
        """
        return self._compute_path(
            (float(start[0]), float(start[1])),
            (float(goal[0]), float(goal[1])),
            physics,
            graph,
            float(resolution),
        )

    def _compute_path_uncached(
        self,
        start: Point,
        goal: Point,
        physics: VRPhysics,
        graph: FootholdGraph | None,
        resolution: float,
    ) -> Path | None:
        # Per-cycle pathing traces, so DEBUG is the honest level.
        logger.debug("Computing path from %s to %s", start, goal)
        if graph is None:
            graph = self.graph(physics)
        try:
            path = graph.path(start, goal)
        except ValueError as error:
            logger.debug("No path: %s", error)
            return None
        if path is not None and _walk_within(path, resolution):
            logger.debug("No move: the walk is within the read (%s px).", resolution)
            return Path(())
        return path

    def _path_into_movements_uncached(
        self, path: Path | None
    ) -> tuple[_MovementComponent, ...]:
        """
        The Movement Plan of `path`, ending with the `END_OF_MOVEMENT` sentinel;
        empty for no path.
        """
        if path is None:
            return ()
        components = [self._component(move) for move in path.moves]
        logger.debug("Movements: %s", components)
        plan = _cut(_merge(components))
        plan.append(_MovementComponent(MovementTypes.END_OF_MOVEMENT, 0))
        return tuple(plan)

    def _component(self, move: Move) -> _MovementComponent:
        dx = abs(move.end[0] - move.start[0])
        dy = abs(move.end[1] - move.start[1])
        side = _SIDEWAYS[move.direction] if move.direction is not None else None
        match move.kind:
            case MoveKind.WALK:
                return self._travel(MovementTypes[f"WALK_{side}"], dx, move)
            case MoveKind.FALL if move.direction is MoveDirection.DOWN:
                return _MovementComponent(
                    MovementTypes.CLIMB_DOWN,
                    dy,
                    duration=move.duration,
                    start=move.start,
                    end=move.end,
                )
            case MoveKind.FALL:
                return self._travel(MovementTypes[f"WALK_{side}"], dx, move)
            case MoveKind.CLIMB:
                return self._travel(MovementTypes[f"CLIMB_{side}"], dy, move)._replace(
                    tops_out=move.tops_out
                )
            case MoveKind.JUMP:
                name = "JUMP" if move.direction is MoveDirection.UP else f"JUMP_{side}"
                return self._gesture(
                    MovementTypes[name],
                    dx,
                    move,
                    grabs_rope=isinstance(move.end_on, Rope),
                )
            case MoveKind.DROP:
                return self._gesture(MovementTypes.JUMP_DOWN, dx, move)
            case MoveKind.TELEPORT:
                return self._gesture(
                    MovementTypes[f"TELEPORT_{side}"],
                    dy if side in ("UP", "DOWN") else dx,
                    move,
                    timed=False,
                )
            case MoveKind.PORTAL:
                return _MovementComponent(
                    MovementTypes.ENTER_PORTAL,
                    0.0,
                    duration=move.duration,
                    start=move.start,
                    end=move.end,
                )
        raise NotImplementedError(f"Unhandled graph move {move.kind!r}")

    def _travel(
        self, movement_type: MovementTypes, length: float, move: Move
    ) -> _MovementComponent:
        return _MovementComponent(movement_type, length, start=move.start, end=move.end)

    def _gesture(
        self,
        movement_type: MovementTypes,
        length: float,
        move: Move,
        *,
        grabs_rope: bool = False,
        timed: bool = True,
    ) -> _MovementComponent:
        """A jump, a drop or a teleport, with its precision flags."""
        narrow = (
            move.kind in _NARROW_KINDS
            and isinstance(move.end_on, Platform)
            and move.end_on.right - move.end_on.left <= self.narrow_platform_threshold
        )
        edge_departure = False
        if move.kind in _EDGE_DEPARTURE_KINDS and isinstance(move.start_on, Platform):
            if move.direction is MoveDirection.RIGHT:
                edge_departure = (
                    move.start_on.right - move.start[0] <= self.edge_departure_threshold
                )
            elif move.direction is MoveDirection.LEFT:
                edge_departure = (
                    move.start[0] - move.start_on.left <= self.edge_departure_threshold
                )
        return _MovementComponent(
            movement_type,
            length,
            narrow=narrow,
            edge_departure=edge_departure,
            duration=move.duration if timed else None,
            grabs_rope=grabs_rope,
            start=move.start,
            end=move.end,
            leaves_rope=isinstance(move.start_on, Rope),
        )

    def movements_into_action(
        self,
        movements: tuple[_MovementComponent, ...],
        physics: VRPhysics,
        total_duration: float | None = None,
        initial_state: InputState | None = None,
    ) -> KeyboardInputWrapper | None:
        """
        Offline/tooling entry point. The live path compiles at dispatch through
        `compile_movements` directly - see `controller.compile_and_send`.
        :param initial_state: The keyboard state before compilation starts - held
            movement keys, typematic owner, and how long it has owned.
        """
        return compile_movements(
            initial_state,
            movements=movements,
            handle=self.handle,
            ign=self.ign,
            speed=physics.walk_speed,
            climb_speed=physics.climb_speed,
            teleport=self.teleport,
            total_duration=total_duration,
        )


def _walk_within(path: Path, resolution: float) -> bool:
    """Whether `path` is one or more walks, `resolution` virtual px long at most."""
    if not path.moves or any(m.kind is not MoveKind.WALK for m in path.moves):
        return False
    return abs(path.moves[-1].end[0] - path.moves[0].start[0]) <= resolution


def _merge(components: list[_MovementComponent]) -> list[_MovementComponent]:
    """
    Consecutive walks the same way are one walk, whichever platforms they
    cross, and consecutive climbs the same way one climb; a walk of no length
    (across a join) is dropped once merged. A component with a duration of its
    own (a fall off a rope's bottom) merges with nothing. Consecutive teleports
    the same way are one component of that many casts: it departs from the
    first's take-off (`edge_departure`) and lands where the last lands
    (`narrow`).
    """
    merged: list[_MovementComponent] = []
    for component in components:
        last = merged[-1] if merged else None
        if (
            last is not None
            and component.movement_type in _TELEPORTS
            and last.movement_type is component.movement_type
        ):
            merged[-1] = last._replace(
                length=last.length + component.length,
                casts=last.casts + component.casts,
                narrow=component.narrow,
                end=component.end,
            )
        elif (
            last is not None
            and component.movement_type in _TRAVEL
            and last.movement_type is component.movement_type
            and last.duration is None
            and component.duration is None
        ):
            merged[-1] = last._replace(
                length=last.length + component.length,
                end=component.end,
                tops_out=component.tops_out,
            )
        else:
            merged.append(component)
    walks = _TRAVEL - _CLIMBS
    return [c for c in merged if c.movement_type not in walks or c.length > 0]


def _cut(components: list[_MovementComponent]) -> list[_MovementComponent]:
    """
    Each walk or climb longer than `_MAX_TRAVEL_LENGTH` cut into the fewest
    equal pieces no longer than it, each with its share of the take-off and
    landing (interpolated along the straight line between them).
    """
    cut: list[_MovementComponent] = []
    for component in components:
        if (
            component.movement_type not in _TRAVEL
            or component.duration is not None
            or component.length <= _MAX_TRAVEL_LENGTH
        ):
            cut.append(component)
            continue
        pieces = math.ceil(component.length / _MAX_TRAVEL_LENGTH)
        for k in range(pieces):
            cut.append(
                component._replace(
                    length=component.length / pieces,
                    start=_between(component.start, component.end, k / pieces),
                    end=_between(component.start, component.end, (k + 1) / pieces),
                    # Only the piece that reaches the top steps off it.
                    tops_out=component.tops_out and k == pieces - 1,
                )
            )
    return cut


def _between(a: Point | None, b: Point | None, share: float) -> Point | None:
    if a is None or b is None:
        return None
    return (a[0] + (b[0] - a[0]) * share, a[1] + (b[1] - a[1]) * share)
