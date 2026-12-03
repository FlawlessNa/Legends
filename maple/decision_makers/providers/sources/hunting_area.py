"""
The `hunting_area` destination source: every destination inside the Hunting
Area (#571, spec section 7). Where an attack fires, else the part of the area
seen least recently, and away from players who have settled.

**The mobs it counts** are the ones found on the current frame, as boxes in
virtual px placed through that frame's Camera (a box, not its feet: a narrow
band reach at chest height would count no mob on the character's own platform),
whose feet stand inside the rectangle (`HUNTING_AREA`). A mob is reached from a
spot as `MobsHitting` reaches it on screen (`placed_reach`): its box overlaps
the reach by at least one client px on each axis, converted to virtual px with
that frame's scale (`Camera.scale`); nothing is cut at the chat. Once someone
has settled (`AREA_PRESENCE`), a mob within `NEAR` of one of `others` is not
counted.

**What it picks**, each time it has to: for each stretch of `AREA_STRETCHES`
and each counted mob, the spots on it nearest the mob itself and nearest where
each attack of `ATTACKS`, facing either way, is centred on the mob (#701: a
reach that starts 47 px in front of the feet never reaches a mob from right
under it); of those where an attack fires, the one where the earliest attack
does wins, then the one where that attack reaches the most mobs, then the
nearest to the character.

**Looking around**, when no attack fires anywhere: the middle of the free cell
seen least recently; on a tie, the one on the stretch the character was on
least recently, then the one it was in least recently (never first), then the
nearest. A cell is seen when its middle is inside the play area, in virtual
px, on a refresh where the Camera is read. The character is on a cell when its
position is within the cell's x and within `ARRIVAL` of its height, on a
refresh where it is sure. In an area small enough to be all on screen, every
cell is seen at once and ties: the tie-break takes it to another stretch at
every pick while there is one, so it goes around every stretch, not along its
own (#701).

**When it picks.** It keeps its destination until the character is within
`ARRIVAL` of it, then looks and picks again; a spot where any attack still
fires is kept, and the character stands there, looking at most every
`LOOK_EVERY`. A destination no longer allowed (off `AREA_STRETCHES`, or within
`NEAR` of a settled player) is replaced at once.

**Standing is no walk** (#689). While the character stands within `ARRIVAL`
of its destination, `DESTINATION` is where it stands (unless that is near a
settled player), so no Path walks it the last few px: each such walk overshot,
and the next walked back, so it tapped left and right for as long as it stood.

**Crowded out.** Once someone has settled and no cell is free of them
(`free_share` 0), the destination is the character's last sure position. It and
where the character stands are the destinations that need not be on a stretch.

It decides where to go, never how: Paths are planned to it as to any
destination, on the whole map. Nothing here pauses, delays or cancels a cast.

`AreaWanderSource` is the mob-spawn failsafe's wandering inside the area:
random points on `AREA_STRETCHES`.
"""

from __future__ import annotations

import logging
import math
import random
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, Final, Literal

from botting import PARENT_LOG
from botting.core import HANDLE, Key, StartupRefused
from maple.decision_makers.mob_detection import (
    get_mobs_positions_in_img,
    mob_boxes_in_virtual_px,
)
from maple.decision_makers.providers.attacks import ATTACKS, Attack
from maple.decision_makers.providers.client import FRAME
from maple.decision_makers.providers.hunting_area import (
    AREA_PRESENCE,
    AREA_STRETCHES,
    HUNTING_AREA,
    NOBODY,
    AreaPresence,
    free_cells,
    near,
)
from maple.decision_makers.providers.map import POSITION_FUSION, WORLD_MAP
from maple.decision_makers.providers.minimap import POSITION
from maple.decision_makers.providers.mobs import MOBS
from maple.model.characters.placed_reach import Placement, counted
from maple.model.characters.reach import Reach
from maple.model.world.hunting_area import (
    HuntingArea,
    Stretch,
    cells,
    on_stretches,
    random_point,
)
from maple.telemetry_events import (
    ROTATION_DESTINATION_PICKED,
    DestinationPickedPayload,
)

if TYPE_CHECKING:
    from maple.decision_makers.providers.destination import DestinationProvider
    from maple.model.navigation import Point
    from maple.screen.position import Camera

logger = logging.getLogger(f"{PARENT_LOG}.{__name__}")

#: Why a destination was picked, as `rotation.destination_picked` says.
type Why = Literal["mobs", "look_around", "abandon", "crowded_out"]

#: A mob's detection box in virtual px: left, top, right, bottom.
type MobBox = tuple[float, float, float, float]

#: How many random points `abandon` tries before it takes a free cell's middle.
_TRIES: Final = 32


@dataclass(frozen=True, slots=True)
class Look:
    """
    What one look at the frame found.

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


#: A look on a frame whose Camera was not read.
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


def best_spot(
    stretches: Sequence[Stretch],
    mobs: Sequence[MobBox],
    attacks: Sequence[Attack],
    here: Point | None,
    others: Sequence[Point] = (),
    *,
    scale: tuple[float, float],
) -> tuple[Point, int] | None:
    """
    Of the `spots` on each stretch for each mob, outside `NEAR` of `others`,
    where an attack fires: the one where the earliest attack does, then where
    that attack reaches the most mobs, then the nearest to `here`. None when no
    attack fires on any.

    :param scale: As `reaches` takes it.
    :returns: The spot and how many mobs the attack that fires there reaches.
    """
    best: tuple[Point, int] | None = None
    best_rank: tuple[int, int, float] | None = None
    for stretch in stretches:
        for mob in mobs:
            for spot in spots(stretch, mob, attacks):
                if near(spot, others):
                    continue
                found = fires(spot, mobs, attacks, scale=scale)
                if found is None:
                    continue
                index, count = found
                distance = 0.0 if here is None else math.dist(spot, here)
                rank = (-index, count, -distance)
                if best_rank is None or rank > best_rank:
                    best, best_rank = (spot, count), rank
    return best


class HuntingAreaSource:
    """
    Destinations inside the Hunting Area: towards the mobs, else around the
    area, and away from settled players. See the module's docstring.

    Refuses a profile with no `attacks`, as `smart` does: with none, no spot is
    worth going to.
    """

    #: What it reads through the Provider: the window, the frame and the mobs to
    #: find on it, the map, the position with the Camera it was read through,
    #: the area and where in it the character may go, who has settled, and
    #: the attacks.
    needs: ClassVar[tuple[Key[Any], ...]] = (
        HANDLE,
        FRAME,
        MOBS,
        WORLD_MAP,
        POSITION_FUSION,
        POSITION,
        HUNTING_AREA,
        AREA_STRETCHES,
        AREA_PRESENCE,
        ATTACKS,
    )

    #: Arrival, in virtual px: smart rotation's, 4 minimap px.
    ARRIVAL = 64.0
    #: Seconds between two looks for mobs while the character stands at its
    #: destination: smart rotation's time on target.
    LOOK_EVERY = 0.75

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
        #: Where it heads, and whether arrival there was recorded.
        self._destination: Point | None = None
        self._arrived = False
        #: When it last looked for mobs.
        self._looked_at = -math.inf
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

    def next(self) -> Point:
        """
        The current destination until the character arrives within `ARRIVAL`,
        or it stops being allowed; then the next pick. See the module's
        docstring.
        """
        now = self.provider.data.clock()
        here = self._here()
        self._mark_seen(self._camera(), now)
        stretches = self._stretches()
        self._mark_been(here, stretches, now)
        presence = self._presence()
        others = presence.others if presence.settled else ()
        if self._crowded_out(presence, stretches, others):
            return self._crowd_out()
        if self._crowded:
            # Room again: pick at once.
            self._crowded = False
            return self._pick(here, now, stretches, others)
        destination = self._destination
        if destination is None or not self._allowed(destination, stretches, others):
            return self._pick(here, now, stretches, others)
        if here is None or math.dist(here, destination) > self.ARRIVAL:
            return destination
        if not self._arrived:
            self._arrived = True
            self.provider.target_reached(here, destination)
        elif now - self._looked_at < self.LOOK_EVERY:
            return self._stand(here, destination, others)
        look = self._look(now, others)
        if look.sighted and fires(
            destination, look.mobs, self._attacks(), scale=look.scale
        ):
            return self._stand(here, destination, others)
        picked = self._pick(here, now, stretches, others, look)
        if picked == destination:
            return self._stand(here, destination, others)
        return picked

    def abandon(self) -> Point:
        """
        Movement recovery's Abandon: a random point on `AREA_STRETCHES`, outside
        `NEAR` of a settled player; the character's last sure position while
        crowded out.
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
        return self._head_for(destination, "abandon", 0)

    # --- its reads ---------------------------------------------------------------

    def _here(self) -> Point | None:
        """The character's position, None when unsure; the last sure one kept."""
        reading = self.provider.position()
        if reading.value is None:
            return None
        self._last_sure = (reading.value.x, reading.value.y)
        return self._last_sure

    def _camera(self) -> Camera | None:
        """The Camera the last position read matched; None when it matched none."""
        fusion = self.provider.read(POSITION_FUSION)
        return None if fusion is None else fusion.camera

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

    def _look(self, now: float, others: Sequence[Point]) -> Look:
        """
        Find the mobs on a fresh frame, placed through the Camera its position
        read matched, and mark the cells it shows seen. `BLIND` when the Camera
        is not read.
        """
        provider = self.provider
        self._looked_at = now
        frame = provider.refresh(FRAME)
        # Read on this frame, so its Camera is the one that places the mobs.
        provider.refresh(POSITION)
        camera = self._camera()
        if camera is None or not frame.ok:
            return BLIND
        self._mark_seen(camera, now)
        found = get_mobs_positions_in_img(
            frame.pixels, provider.read(MOBS), provider.read(HANDLE)
        )
        area = self._area()
        mobs = tuple(
            box
            for box in mob_boxes_in_virtual_px(found, frame.client_size, camera)
            if area.contains(feet(box)) and not near(feet(box), others)
        )
        return Look(mobs, sighted=True, scale=camera.scale(frame.client_size))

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

    # --- picking -----------------------------------------------------------------

    def _pick(
        self,
        here: Point | None,
        now: float,
        stretches: Sequence[Stretch],
        others: Sequence[Point],
        look: Look | None = None,
    ) -> Point:
        """Look, unless just done, then head for the best spot or look around."""
        if look is None:
            look = self._look(now, others)
        attacks = self._attacks()
        if look.sighted:
            best = best_spot(
                stretches, look.mobs, attacks, here, others, scale=look.scale
            )
            if best is not None:
                return self._head_for(best[0], "mobs", best[1])
        middle = self._least_seen(here, stretches, others)
        found = (
            fires(middle, look.mobs, attacks, scale=look.scale)
            if look.sighted
            else None
        )
        return self._head_for(middle, "look_around", 0 if found is None else found[1])

    def _least_seen(
        self, here: Point | None, stretches: Sequence[Stretch], others: Sequence[Point]
    ) -> Point:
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
        return cell.middle

    def _stand(self, here: Point, destination: Point, others: Sequence[Point]) -> Point:
        """
        Where the character stands at `destination`: where it is, so no walk
        is planned; the destination itself when that is within `NEAR` of a
        settled player. Where it is need not be on a stretch: a read is a px
        or two off its platform, more than `ON_STRETCH`, which the first live
        run's never were within (#689).
        """
        return destination if near(here, others) else here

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

    def _crowd_out(self) -> Point:
        """
        Stay where the character last surely was, announced once on becoming
        crowded out. Before any sure read, the destination it has.
        """
        if not self._crowded:
            self._crowded = True
            stay = self._last_sure or self._destination or self._served()
            self._head_for(stay, "crowded_out", 0, announce=True)
        assert self._destination is not None
        return self._destination

    def _head_for(
        self, destination: Point, why: Why, mobs: int, *, announce: bool = False
    ) -> Point:
        """
        Make `destination` the one it heads for, and say so when it is a new one
        (`announce`: whether it is or not).
        """
        if destination != self._destination or announce:
            payload: DestinationPickedPayload = {
                "x": float(destination[0]),
                "y": float(destination[1]),
                "why": why,
                "mobs": int(mobs),
            }
            self.provider.emit(ROTATION_DESTINATION_PICKED, payload)
            logger.debug(
                "%s heads for %s: %s, %s mob(s).", self, destination, why, mobs
            )
        if destination != self._destination:
            self._destination = destination
            self._arrived = False
            self.provider.store_platform(destination)
        return destination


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

    def next(self) -> Point:
        """
        The current point until the character is within `ARRIVAL` of it, or it
        is off `AREA_STRETCHES`; then a new one. An unsure position holds it.
        """
        stretches = self._stretches()
        target = self._destination
        if target is None or not on_stretches(target, stretches):
            return self._draw(stretches)
        reading = self.provider.position()
        if reading.value is None:
            return target
        position = (reading.value.x, reading.value.y)
        if math.dist(position, target) > self.ARRIVAL:
            return target
        self.provider.target_reached(position, target)
        return self._draw(stretches)

    def abandon(self) -> Point:
        """A fresh random point on `AREA_STRETCHES`."""
        return self._draw(self._stretches())

    def _stretches(self) -> tuple[Stretch, ...]:
        stretches = self.provider.read(AREA_STRETCHES)
        assert stretches, "wandering in the area needs a Hunting Area"
        return stretches

    def _draw(self, stretches: Sequence[Stretch]) -> Point:
        self._destination = random_point(stretches, self.rng)
        self.provider.store_platform(self._destination)
        return self._destination
