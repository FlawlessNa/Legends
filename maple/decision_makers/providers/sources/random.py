"""
The `random` destination source: random points on the platforms a Path reaches.

A map from `game_data` has no feature cycle, so the destination is a random
point on the map's platforms (`WorldMap.random_point`, platforms weighted by
their width), drawn again once the character is within `ARRIVAL` of it. What
`wander` claims `DESTINATION` with, whatever the profile's rotation.

Its Targets are all `look_around`, Abandon's `abandon`: it never aims at a
mob. Its fence is the whole map (`allows`).
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any, ClassVar

from botting.core import Key
from maple.decision_makers.providers.map import WORLD_MAP
from maple.decision_makers.providers.minimap import POSITION

from .target import Target

if TYPE_CHECKING:
    from maple.decision_makers.perception import Observation
    from maple.decision_makers.providers.destination import DestinationProvider
    from maple.model.navigation import Point

    from .target import Why


class RandomSource:
    """
    The current destination until the character is within `ARRIVAL` of it, then
    a new random one on a platform a Path reaches.
    """

    #: What it reads through the Provider: the map and the position.
    needs: ClassVar[tuple[Key[Any], ...]] = (WORLD_MAP, POSITION)

    #: Arrival, in virtual px: 10 minimap px, as it was judged in minimap px
    #: before #398 (16 virtual px each, `mag` 4).
    ARRIVAL = 160.0

    def __init__(self, provider: DestinationProvider) -> None:
        self.provider = provider
        #: Why it heads for the destination it holds: Abandon's, until the
        #: next draw.
        self._why: Why = "look_around"

    def target(self, observation: Observation) -> Target:
        """
        The current destination until the character is within `ARRIVAL` of it,
        then a new random one. An unsure position holds the destination:
        arrival can't be judged from it. Reads no more of `observation` than
        the position it was read on.
        """
        return Target(self._next(), self._why)

    def abandon(self, observation: Observation) -> Target:
        """A fresh random point on a platform a Path reaches."""
        self._why = "abandon"
        return Target(self.provider.random_point(), "abandon")

    def allows(self, point: Point) -> bool:
        """Every point: it rotates on the whole map."""
        return True

    def _next(self) -> Point:
        provider = self.provider
        target = provider.checked_destination()
        reading = provider.position()
        if reading.value is None:
            return target
        position = (reading.value.x, reading.value.y)
        if math.dist(position, target) > self.ARRIVAL:
            return target
        provider.target_reached(position, target)
        self._why = "look_around"
        destination = provider.random_point()
        provider.store_platform(destination)
        return destination
