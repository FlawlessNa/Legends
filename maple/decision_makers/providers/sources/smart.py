"""
The `smart` destination source: towards the side most mobs are on.

The destination is drawn again once the character has stood within `ARRIVAL`
of it for `TIME_ON_TARGET`: towards the side most mobs are on, when enough are
around, else anywhere on its platform.

A step towards the mobs is a `mobs` Target, with no mobs named and no facing:
it aims at a side, not at a spot an attack fires from. Anywhere else is
`look_around`, Abandon's `abandon`. Its fence is the whole map (`allows`).
"""

from __future__ import annotations

import math
import statistics
import time
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, ClassVar

from botting.core import Key, StartupRefused
from maple.decision_makers.providers.attacks import ATTACKS
from maple.decision_makers.providers.map import WORLD_MAP
from maple.decision_makers.providers.minimap import POSITION
from maple.decision_makers.providers.perception import ON_SCREEN_POSITION

from .target import Target

if TYPE_CHECKING:
    from maple.decision_makers.perception import Observation, SeenMob
    from maple.decision_makers.providers.destination import DestinationProvider
    from maple.model.navigation import Point

    from .target import Why


class SmartSource:
    """
    Determines the next destination "the smart way". Uses the character's
    on-screen location to get a wide view of its platform. If there are mobs,
    the destination is the "average" position of those on the side where there
    are most, on the destination's platform. Otherwise, a random point on that
    platform.

    The smallest `min_mobs` of `ATTACKS` is how many mobs it steps towards: when
    that many are around, an attack would fire.
    """

    #: What it reads through the Provider: the character's last box, the map,
    #: the position and the attacks. The Observation, with the mobs and the
    #: Camera that placed them, is handed to it.
    needs: ClassVar[tuple[Key[Any], ...]] = (
        ON_SCREEN_POSITION,
        WORLD_MAP,
        POSITION,
        ATTACKS,
    )
    #: How far around the character's box it counts mobs, in client px:
    #: sideways, and up and down.
    AROUND = (500, 100)

    #: Arrival, in virtual px: 4 minimap px.
    ARRIVAL = 64.0
    #: How far it steps towards the mobs at most, in virtual px: 10 minimap px.
    STEP = 160.0
    #: Seconds it stands on its destination before it draws the next.
    TIME_ON_TARGET = 0.75
    #: The fewest mobs it steps towards, whatever the profile says.
    MIN_MOBS_THRESHOLD = 2

    def __init__(self, provider: DestinationProvider) -> None:
        """
        :raises StartupRefused: The profile has no `attacks`.
        """
        attacks = provider.read(ATTACKS)
        if attacks is None:
            raise StartupRefused(
                f"{provider} rotates the smart way, and the profile has no "
                "attacks: list them, or rotate another way."
            )
        self.provider = provider
        #: The fewest mobs any attack fires at.
        self.mob_count_threshold: int = min(attack.min_mobs for attack in attacks)
        #: Whether the character has yet to be judged on its destination, and
        #: when it was.
        self._first_time_on_target = True
        self._last_target_reached_at = 0.0
        #: Why it heads for the destination it holds.
        self._why: Why = "look_around"

    def target(self, observation: Observation) -> Target:
        """
        The current destination until the character has stood within `ARRIVAL`
        of it for `TIME_ON_TARGET`, then the next one, from the mobs on
        `observation`. An unsure position holds the destination.
        """
        provider = self.provider
        target = provider.checked_destination()
        kept = Target(target, self._why)
        reading = provider.position()
        if reading.value is None:
            return kept
        position = (reading.value.x, reading.value.y)
        if math.dist(position, target) > self.ARRIVAL:
            self._first_time_on_target = True
            return kept

        # On target: has it been for longer than TIME_ON_TARGET?
        if self._first_time_on_target:
            provider.target_reached(position, target)
            self._first_time_on_target = False
            self._last_target_reached_at = time.perf_counter()
            return kept
        elif time.perf_counter() - self._last_target_reached_at < self.TIME_ON_TARGET:
            return kept

        # Reached once it has stood on target for longer than TIME_ON_TARGET.
        self._first_time_on_target = True
        # Check for mobs in the vicinity, on the Observation (#706).
        on_screen_pos = observation.on_screen or provider.data.peek(ON_SCREEN_POSITION)
        if on_screen_pos is not None:
            mobs = [mob for mob in observation.mobs if _near(mob.box, on_screen_pos)]
            if len(mobs) >= max(self.mob_count_threshold, self.MIN_MOBS_THRESHOLD):
                stepped = self._step_towards_mobs(mobs, observation, target)
                if stepped is not None:
                    self._why = "mobs"
                    return Target(stepped, "mobs")

        self._why = "look_around"
        platform = provider.destination_platform()
        if platform is None:
            return Target(provider.random_point(), "look_around")
        return Target(provider.world_map().random_point((platform,)), "look_around")

    def abandon(self, observation: Observation) -> Target:
        """A fresh random point on a platform a Path reaches."""
        self._why = "abandon"
        return Target(self.provider.random_point(), "abandon")

    def allows(self, point: Point) -> bool:
        """Every point: it rotates on the whole map."""
        return True

    def _step_towards_mobs(
        self, mobs: Sequence[SeenMob], observation: Observation, target: Point
    ) -> Point | None:
        """
        A point on the destination's platform, towards the side most of `mobs`
        are on: their mean distance from the character, at most `STEP`. The mobs
        are placed in virtual px through the Observation's Camera; None when it
        has no Camera or no position, or the destination is on no platform.
        """
        provider = self.provider
        reading = observation.position
        platform = provider.world_map().platform_at(target)
        if observation.camera is None or reading.value is None or platform is None:
            return None
        here = reading.value.x
        xs = [mob.feet[0] for mob in mobs if mob.feet is not None]
        left = [here - x for x in xs if x < here]
        right = [x - here for x in xs if x >= here]
        if len(left) > len(right):
            x = max(here - min(statistics.mean(left), self.STEP), platform.left)
        else:
            x = min(here + min(statistics.mean(right), self.STEP), platform.right)
        y = platform.y_at(x)
        return None if y is None else (x, y)


def _near(box: Sequence[int], character: Sequence[int]) -> bool:
    """Whether `box` overlaps the client within `SmartSource.AROUND` of the
    character's box, as the mask its mobs were found through did."""
    x1, y1, x2, y2 = character
    sideways, up_down = SmartSource.AROUND
    left, top, right, bottom = x1 - sideways, y1 - up_down, x2 + sideways, y2 + up_down
    return box[0] < right and box[2] > left and box[1] < bottom and box[3] > top
