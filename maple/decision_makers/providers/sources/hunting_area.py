"""
The `hunting_area` destination source, the targeting policy (#571 spec section
7, #708): where the character's attacks reach the most mobs per second of
travel, inside the Hunting Area; else the part of the area seen least
recently; and away from players who have settled.

**The mobs it counts** are the Observation's (#706), as boxes in virtual px
placed through its Camera (a box, not its feet: a narrow band reach at chest
height would count no mob on the character's own platform), whose feet stand
inside the rectangle (`HUNTING_AREA`). A mob is reached from a spot as
`MobsHitting` reaches it on screen (`placed_reach`): its box overlaps the
reach by at least one client px on each axis, converted to virtual px with
that frame's scale (`Camera.scale`); nothing is cut at the chat. Once someone
has settled (`AREA_PRESENCE`), a mob within `NEAR` of one of `others` is not
counted.

**The spots** are, for each stretch of `AREA_STRETCHES` and each counted mob,
the spots on it nearest the mob itself and nearest where each attack of
`ATTACKS`, facing either way, is centred on the mob (#701: a reach that starts
47 px in front of the feet never reaches a mob from right under it), outside
`NEAR` of a settled player. A spot is worth the mobs the earliest attack that
fires there reaches (`fires`), so it carries over to other characters.

**The score** (#708, the spec's D14) is `mobs reached / (travel seconds +
hunt_travel_offset)`. The travel is the foothold graph's, from the character
to every spot in one search (`FootholdGraph.travel_times`), through the
Provider: a spot no Path reaches is not a candidate. The offset, 1 s by
default, keeps the spot the character stands at finite, and sets how much a
group outweighs a nearer lone mob: for one mob, the nearest by travel wins.

**Re-scored on every Observation.** The spot it heads for is scored again
with the others on each, and kept unless another beats it by
`hunt_switch_margin` (0.25 by default: 25% more score), so that a mob moving
a few px does not move the target and one walking away does. A spot where no
attack fires any longer is dropped. On an Observation with no Camera nothing is
scored, and the target is kept.

**Looking around**, when no attack fires anywhere: the middle of the free cell
seen least recently; on a tie, the one on the stretch the character was on
least recently, then the one it was in least recently (never first), then the
nearest. It is kept until the character is within `ARRIVAL` of it, or a mob is
in sight. A cell is seen when its middle is inside the play area, in virtual
px, on an Observation where the Camera is read. The character is on a cell when
its position is within the cell's x and within `ARRIVAL` of its height, on a
read where it is sure. In an area small enough to be all on screen, every cell
is seen at once and ties: the tie-break takes it to another stretch at every
pick while there is one, so it goes around every stretch, not along its own
(#701).

**Abandon**'s point is kept until the character arrives within `ARRIVAL` of
it, whatever is in sight: it was given because the way to the last target
failed.

**Standing is no walk** (#689). While the character is within `ARRIVAL` of its
Target, `DESTINATION` is where it stands (`Target.stand`; the Target itself
when that is near a settled player), so no Path walks it the last few px:
each such walk overshot, and the next walked back, so it tapped left and right
for as long as it stood.

**The fence** (`allows`) is the stretches of `AREA_STRETCHES`, outside `NEAR`
of a settled player: a Target outside it is replaced at once. **Crowded out.**
Once someone has settled and no cell is free of them (`free_share` 0), the
Target is the character's last sure position. It and where the character
stands are the points served that need not be inside the fence.

It decides where to go, never how: Paths are planned to it as to any
destination, on the whole map. It reads the Observation it is given, the map
and the area's keys: it captures and detects nothing. Nothing here pauses,
delays or cancels a cast.

`AreaWanderSource` is the mob-spawn failsafe's wandering inside the area:
random points on `AREA_STRETCHES`.
"""

from __future__ import annotations

import logging
import math
import random
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, ClassVar, Final

from botting import PARENT_LOG
from botting.core import Key, StartupRefused
from maple.decision_makers.providers.attacks import ATTACKS, Attack
from maple.decision_makers.providers.hunting_area import (
    AREA_PRESENCE,
    AREA_STRETCHES,
    HUNTING_AREA,
    NOBODY,
    AreaPresence,
    free_cells,
    near,
)
from maple.decision_makers.providers.map import WORLD_MAP
from maple.decision_makers.providers.minimap import POSITION
from maple.model.characters.placed_reach import Placement, Side, counted
from maple.model.characters.reach import Reach
from maple.model.world.hunting_area import (
    HuntingArea,
    Stretch,
    cells,
    on_stretches,
    random_point,
)

from .target import MobBox, Target

if TYPE_CHECKING:
    from maple.decision_makers.perception import Observation
    from maple.decision_makers.providers.destination import DestinationProvider
    from maple.model.navigation import Point
    from maple.screen.position import Camera

logger = logging.getLogger(f"{PARENT_LOG}.{__name__}")

#: How many random points `abandon` tries before it takes a free cell's middle.
_TRIES: Final = 32


@dataclass(frozen=True, slots=True)
class Look:
    """
    What one look at the Observation found.

    :ivar mobs: The mobs counted, as boxes in virtual px: feet inside the
        rectangle, and not within `NEAR` of a settled player.
    :ivar sighted: Whether the Camera was read, so that the mobs are placed;
        when it was not, no mob is counted.
    :ivar scale: The frame's client px per virtual px (`Camera.scale`): what
        one client px of overlap is, in virtual px. 1:1 when nothing is placed.
    """

    mobs: tuple[MobBox, ...] = ()
    sighted: bool = False
    scale: tuple[float, float] = (1.0, 1.0)


#: A look on an Observation whose Camera was not read.
BLIND: Final = Look()


def feet(mob: MobBox) -> Point:
    """The middle of the box's bottom edge: where the mob stands."""
    return ((mob[0] + mob[2]) / 2, mob[3])


def reaches(
    spot: Point, mobs: Sequence[MobBox], reach: Reach, *, scale: tuple[float, float]
) -> int:
    """
    How many of `mobs` a cast from `spot`, the character's feet, reaches: their
    boxes in `reach` placed there (`placed_reach`). A one-sided reach is counted
    facing both ways, and the larger count kept.

    :param scale: Client px per virtual px of the frame the mobs were found on.
    """
    where = Placement.in_virtual_px(spot, scale)
    return max(len(found) for found in counted(reach, mobs, where).values())


def fires(
    spot: Point,
    mobs: Sequence[MobBox],
    attacks: Sequence[Attack],
    *,
    scale: tuple[float, float],
) -> tuple[int, int] | None:
    """
    The earliest attack that fires from `spot`: its place in `attacks` and how
    many mobs it reaches; None when none does.

    :param scale: As `reaches` takes it.
    """
    for index, attack in enumerate(attacks):
        count = reaches(spot, mobs, attack.reach, scale=scale)
        if count >= attack.min_mobs:
            return index, count
    return None


def aimed(
    spot: Point, mobs: Sequence[MobBox], reach: Reach, *, scale: tuple[float, float]
) -> tuple[Side | None, tuple[MobBox, ...]]:
    """
    Which way a cast of `reach` from `spot` faces to reach the most of `mobs`,
    and those it reaches: None, for a two-sided reach, which faces nothing.
    Of two sides reaching as many, left, as `counted` lists it first.

    :param scale: As `reaches` takes it.
    """
    where = Placement.in_virtual_px(spot, scale)
    by_side = counted(reach, mobs, where)
    side = max(by_side, key=lambda s: len(by_side[s]))
    return side, by_side[side]


def spots(stretch: Stretch, mob: MobBox, attacks: Sequence[Attack]) -> list[Point]:
    """
    The spots on `stretch` a cast at `mob` is tried from: the one nearest the
    mob's feet, and for each attack, facing each way, the one nearest where its
    reach is centred on the mob across x. Each once, in that order.
    """
    middle = feet(mob)[0]
    xs = [middle]
    for attack in attacks:
        reach = attack.reach
        # Facing left the reach's centre is this far from the feet; facing
        # right, as far the other way.
        centre = (reach.lt_x + reach.rb_x) / 2
        xs += [middle - centre, middle + centre]
    found: list[Point] = []
    for x in dict.fromkeys(min(max(x, stretch.left), stretch.right) for x in xs):
        y = stretch.y_at(x)
        assert y is not None  # x is within the stretch
        found.append((x, y))
    return found


def candidates(
    stretches: Sequence[Stretch],
    mobs: Sequence[MobBox],
    attacks: Sequence[Attack],
    others: Sequence[Point] = (),
    *,
    scale: tuple[float, float],
) -> list[tuple[Point, int, int]]:
    """
    The `spots` on each stretch for each mob, outside `NEAR` of `others`, where
    an attack fires, each once: the spot, the place in `attacks` of the earliest
    attack that fires there, and how many mobs it reaches.

    :param scale: As `reaches` takes it.
    """
    found: list[tuple[Point, int, int]] = []
    tried: set[Point] = set()
    for stretch in stretches:
        for mob in mobs:
            for spot in spots(stretch, mob, attacks):
                if spot in tried or near(spot, others):
                    continue
                tried.add(spot)
                fired = fires(spot, mobs, attacks, scale=scale)
                if fired is not None:
                    found.append((spot, *fired))
    return found


def score(mobs: int, travel: float, offset: float) -> float:
    """A spot's worth: `mobs` reached per second of `travel` plus `offset`."""
    return mobs / (travel + offset)


class HuntingAreaSource:
    """
    The targeting policy inside the Hunting Area: towards the spot whose
    attacks reach the most mobs per second of travel, else around the area,
    and away from settled players. See the module's docstring.

    Refuses a profile with no `attacks`, as `smart` does: with none, no spot is
    worth going to.
    """

    #: What it reads through the Provider: the map, the position, the area
    #: and where in it the character may go, who has settled, and the attacks.
    #: The Observation is handed to it.
    needs: ClassVar[tuple[Key[Any], ...]] = (
        WORLD_MAP,
        POSITION,
        HUNTING_AREA,
        AREA_STRETCHES,
        AREA_PRESENCE,
        ATTACKS,
    )

    #: Arrival, in virtual px: smart rotation's, 4 minimap px.
    ARRIVAL = 64.0

    def __init__(self, provider: DestinationProvider) -> None:
        """
        :raises StartupRefused: The profile has no `attacks`.
        """
        if provider.read(ATTACKS) is None:
            raise StartupRefused(
                f"{provider} hunts a Hunting Area, and the profile has no "
                "attacks: list them, or rotate another way."
            )
        self.provider = provider
        self.rng = random.Random()
        #: The Target it heads for, and whether arrival there was recorded.
        self._target: Target | None = None
        self._arrived = False
        #: Whether it is crowded out.
        self._crowded = False
        #: The character's last sure position.
        self._last_sure: Point | None = None
        #: When each cell was last seen, by its middle.
        self._seen: dict[Point, float] = {}
        #: When the character was last on each cell, by its middle.
        self._been_in: dict[Point, float] = {}
        #: When the character was last on each stretch, by its middle.
        self._been_on: dict[Point, float] = {}

    # --- DestinationSource -------------------------------------------------------

    def target(self, observation: Observation) -> Target:
        """
        The Target on `observation`: the best-scored spot, kept against another
        unless that one beats it by the margin; else a look around. See the
        module's docstring.
        """
        now = self.provider.data.clock()
        here = self._here()
        self._mark_seen(observation.camera, now)
        stretches = self._stretches()
        self._mark_been(here, stretches, now)
        presence = self._presence()
        others = presence.others if presence.settled else ()
        if self._crowded_out(presence, stretches, others):
            return self._crowd_out()
        current = self._target
        if self._crowded:
            # Room again: pick at once.
            self._crowded = False
            current = None
        if current is not None and not self._allowed(current.point, stretches, others):
            current = None
        arrived = False
        if current is not None and here is not None:
            arrived = math.dist(here, current.point) <= self.ARRIVAL
            if arrived and not self._arrived:
                self._arrived = True
                self.provider.target_reached(here, current.point)
        look = self._look(observation, others)
        chosen = self._choose(current, arrived, here, stretches, others, look)
        return self._head_for(chosen, here, others)

    def abandon(self, observation: Observation) -> Target:
        """
        Movement recovery's Abandon: a random point on `AREA_STRETCHES`, outside
        `NEAR` of a settled player, kept until the character arrives; the
        character's last sure position while crowded out.
        """
        presence = self._presence()
        stretches = self._stretches()
        others = presence.others if presence.settled else ()
        if self._crowded_out(presence, stretches, others):
            return self._crowd_out()
        free = free_cells(stretches, others)
        destination = next(
            (
                point
                for point in (random_point(free, self.rng) for _ in range(_TRIES))
                if not near(point, others)
            ),
            None,
        )
        if destination is None:
            destination = self.rng.choice(free).middle
        return self._head_for(Target(destination, "abandon"), None, others)

    def allows(self, point: Point) -> bool:
        """
        The fence: whether `point` is on a stretch of `AREA_STRETCHES`, outside
        `NEAR` of a settled player.
        """
        presence = self._presence()
        others = presence.others if presence.settled else ()
        return self._allowed(point, self._stretches(), others)

    # --- its reads ---------------------------------------------------------------

    def _here(self) -> Point | None:
        """The character's position, None when unsure; the last sure one kept."""
        reading = self.provider.position()
        if reading.value is None:
            return None
        self._last_sure = (reading.value.x, reading.value.y)
        return self._last_sure

    def _presence(self) -> AreaPresence:
        return self.provider.read(AREA_PRESENCE) or NOBODY

    def _stretches(self) -> tuple[Stretch, ...]:
        stretches = self.provider.read(AREA_STRETCHES)
        assert stretches, "with `rotation: hunting_area`, the area holds a stretch"
        return stretches

    def _served(self) -> Point:
        """The destination the Provider serves now."""
        # Imported here: the destination module imports this one.
        from maple.decision_makers.providers.destination import DESTINATION

        return self.provider.read(DESTINATION)

    def _area(self) -> HuntingArea:
        area = self.provider.read(HUNTING_AREA)
        assert area is not None, "with `rotation: hunting_area`, there is an area"
        return area

    def _attacks(self) -> tuple[Attack, ...]:
        attacks = self.provider.read(ATTACKS)
        assert attacks is not None, "the start is refused without attacks"
        return attacks

    # --- looking -----------------------------------------------------------------

    def _look(self, observation: Observation, others: Sequence[Point]) -> Look:
        """
        The mobs of `observation` (#706), placed through its Camera, whose feet
        are inside the rectangle and not near `others`. `BLIND` when the
        Camera is not read.
        """
        camera = observation.camera
        if camera is None or not observation.frame.ok:
            return BLIND
        area = self._area()
        mobs = tuple(
            mob.virtual
            for mob in observation.mobs
            if mob.virtual is not None
            and area.contains(feet(mob.virtual))
            and not near(feet(mob.virtual), others)
        )
        return Look(mobs, sighted=True, scale=camera.scale(observation.client_size))

    def _mark_seen(self, camera: Camera | None, now: float) -> None:
        """Every cell whose middle is inside the Camera's play area is seen now."""
        if camera is None:
            return
        left, top = camera.x, camera.y
        right, bottom = left + camera.play_area[0], top + camera.play_area[1]
        for cell in cells(self._stretches()):
            x, y = cell.middle
            if left <= x <= right and top <= y <= bottom:
                self._seen[cell.middle] = now

    def _mark_been(
        self, here: Point | None, stretches: Sequence[Stretch], now: float
    ) -> None:
        """
        Note the cell the character is on, and its stretch, as been on now:
        the nearest cell whose x it is within, within `ARRIVAL` of its height.
        Nothing when it is unsure, or on none.
        """
        if here is None:
            return
        x, y = here
        on: tuple[float, Stretch, Stretch] | None = None
        for stretch in stretches:
            for cell in cells((stretch,)):
                height = cell.y_at(x)
                if height is None or abs(height - y) > self.ARRIVAL:
                    continue
                if on is None or abs(height - y) < on[0]:
                    on = (abs(height - y), stretch, cell)
        if on is not None:
            self._been_on[on[1].middle] = now
            self._been_in[on[2].middle] = now

    # --- choosing ----------------------------------------------------------------

    def _choose(
        self,
        current: Target | None,
        arrived: bool,
        here: Point | None,
        stretches: Sequence[Stretch],
        others: Sequence[Point],
        look: Look,
    ) -> Target:
        """
        The Target to head for: Abandon's until arrival; the best-scored spot,
        unless `current`'s re-scored one is within the margin of it; with no
        spot firing, the look around under way until arrival, else a new one.
        Blind, `current` is kept, a look around's until arrival.
        """
        if current is not None and current.why == "abandon" and not arrived:
            return current
        if not look.sighted:
            if current is not None and (current.why == "mobs" or not arrived):
                return current
            return self._look_around(here, stretches, others)
        best, kept = self._scored(current, here, stretches, others, look)
        if best is not None:
            margin = self.provider.switch_margin
            assert best.score is not None
            if (
                kept is not None
                and kept.score is not None
                and best.score <= kept.score * (1 + margin)
            ):
                return kept
            return best
        if current is not None and current.why == "look_around" and not arrived:
            return current
        return self._look_around(here, stretches, others)

    def _scored(
        self,
        current: Target | None,
        here: Point | None,
        stretches: Sequence[Stretch],
        others: Sequence[Point],
        look: Look,
    ) -> tuple[Target | None, Target | None]:
        """
        The best-scored spot where an attack fires, and `current`'s spot
        scored again on `look`, when it is a `mobs` Target where an attack
        still fires and a Path reaches; None for each that is not. On a tie,
        the spot nearest the character in a straight line wins.
        """
        attacks = self._attacks()
        found = candidates(stretches, look.mobs, attacks, others, scale=look.scale)
        keep = None
        if current is not None and current.why == "mobs":
            fired = fires(current.point, look.mobs, attacks, scale=look.scale)
            if fired is not None:
                keep = (current.point, *fired)
        tried = found + ([keep] if keep is not None else [])
        if not tried:
            return None, None
        start = here or self._last_sure
        travel = (
            [0.0] * len(tried)
            if start is None
            else self.provider.travel_times(start, [spot for spot, _, _ in tried])
        )
        offset = self.provider.travel_offset
        best: tuple[float, float, Point, int] | None = None
        for (spot, index, count), seconds in zip(found, travel, strict=False):
            if seconds is None:
                continue
            worth = score(count, seconds, offset)
            distance = 0.0 if start is None else math.dist(spot, start)
            if best is None or (worth, -distance) > (best[0], -best[1]):
                best = (worth, distance, spot, index)
        kept = None
        if keep is not None and travel[-1] is not None:
            kept = self._aim(keep[0], keep[1], score(keep[2], travel[-1], offset), look)
        if best is None:
            return None, kept
        return self._aim(best[2], best[3], best[0], look), kept

    def _aim(self, spot: Point, index: int, worth: float, look: Look) -> Target:
        """The `mobs` Target at `spot`, aimed as the attack at `index` fires."""
        facing, mobs = aimed(
            spot, look.mobs, self._attacks()[index].reach, scale=look.scale
        )
        return Target(spot, "mobs", mobs, facing, worth)

    def _look_around(
        self, here: Point | None, stretches: Sequence[Stretch], others: Sequence[Point]
    ) -> Target:
        """
        The middle of the free cell seen least recently; on a tie, the one on
        the stretch the character was on least recently, then the one it was
        in least recently, then the nearest. See the module's docstring.
        """
        start = here or self._last_sure
        free = free_cells(stretches, others)
        assert free, "a pick is made only while a cell is free"
        never = -math.inf

        def stretch_been(cell: Stretch) -> float:
            x = cell.middle[0]
            return next(
                (
                    self._been_on.get(s.middle, never)
                    for s in stretches
                    if s.platform == cell.platform and s.left <= x <= s.right
                ),
                never,
            )

        cell = min(
            free,
            key=lambda c: (
                self._seen.get(c.middle, never),
                stretch_been(c),
                self._been_in.get(c.middle, never),
                0.0 if start is None else math.dist(c.middle, start),
            ),
        )
        return Target(cell.middle, "look_around")

    def _allowed(
        self, destination: Point, stretches: Sequence[Stretch], others: Sequence[Point]
    ) -> bool:
        """On a stretch of `AREA_STRETCHES`, outside `NEAR` of a settled player."""
        return on_stretches(destination, stretches) and not near(destination, others)

    def _crowded_out(
        self,
        presence: AreaPresence,
        stretches: Sequence[Stretch],
        others: Sequence[Point],
    ) -> bool:
        """Someone has settled, and no cell is free of them."""
        return presence.settled and (
            presence.free_share == 0.0 or not free_cells(stretches, others)
        )

    def _crowd_out(self) -> Target:
        """
        Stay where the character last surely was, from becoming crowded out
        on. Before any sure read, the destination it has.
        """
        if not self._crowded or self._target is None:
            self._crowded = True
            current = None if self._target is None else self._target.point
            stay = self._last_sure or current or self._served()
            return self._head_for(Target(stay, "crowded_out"), None, ())
        return self._target

    def _head_for(
        self, target: Target, here: Point | None, others: Sequence[Point]
    ) -> Target:
        """
        Make `target` the one it heads for; once the character is within
        `ARRIVAL` of it, record arrival there once, and stand where it is
        (`Target.stand`), unless that is within `NEAR` of `others`.
        """
        previous = self._target
        if previous is None or target.point != previous.point:
            self._arrived = False
            self.provider.store_platform(target.point)
        stand = None
        if here is not None and math.dist(here, target.point) <= self.ARRIVAL:
            if not self._arrived:
                self._arrived = True
                self.provider.target_reached(here, target.point)
            if not near(here, others):
                stand = here
        target = replace(target, stand=stand)
        if not target.same_as(previous):
            logger.debug("%s heads for %s.", self, target)
        self._target = target
        return target


class AreaWanderSource:
    """
    The mob-spawn failsafe's wandering inside the Hunting Area: a random point
    on `AREA_STRETCHES`, drawn again once the character is within `ARRIVAL` of
    it, or once it is no longer on one. What `wander_in_area` claims
    `DESTINATION` with.
    """

    #: What it reads through the Provider: the position, and the stretches.
    needs: ClassVar[tuple[Key[Any], ...]] = (WORLD_MAP, POSITION, AREA_STRETCHES)

    #: Arrival, in virtual px: the `random` source's.
    ARRIVAL = 160.0

    def __init__(self, provider: DestinationProvider) -> None:
        self.provider = provider
        self.rng = random.Random()
        self._destination: Point | None = None

    def target(self, observation: Observation) -> Target:
        """
        The current point until the character is within `ARRIVAL` of it, or it
        is off `AREA_STRETCHES`; then a new one. An unsure position holds it.
        It looks at no mob: every Target is `look_around`.
        """
        stretches = self._stretches()
        target = self._destination
        if target is None or not on_stretches(target, stretches):
            return Target(self._draw(stretches), "look_around")
        reading = self.provider.position()
        if reading.value is None:
            return Target(target, "look_around")
        position = (reading.value.x, reading.value.y)
        if math.dist(position, target) > self.ARRIVAL:
            return Target(target, "look_around")
        self.provider.target_reached(position, target)
        return Target(self._draw(stretches), "look_around")

    def abandon(self, observation: Observation) -> Target:
        """A fresh random point on `AREA_STRETCHES`."""
        return Target(self._draw(self._stretches()), "abandon")

    def allows(self, point: Point) -> bool:
        """Whether `point` is on a stretch of `AREA_STRETCHES`."""
        return on_stretches(point, self._stretches())

    def _stretches(self) -> tuple[Stretch, ...]:
        stretches = self.provider.read(AREA_STRETCHES)
        assert stretches, "wandering in the area needs a Hunting Area"
        return stretches

    def _draw(self, stretches: Sequence[Stretch]) -> Point:
        self._destination = random_point(stretches, self.rng)
        self.provider.store_platform(self._destination)
        return self._destination
