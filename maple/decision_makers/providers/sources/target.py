"""
`Target`: what a destination source decides from an Observation (#708).

Where the character goes, why, the mobs it goes for and which way it should
face when it gets there. `DestinationProvider` serves its point as
`DESTINATION`; the sources make it. It lives apart from
`providers/destination.py`, which imports the sources, so that they can build
one.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from maple.model.characters.placed_reach import Side
    from maple.model.navigation import Point

#: Why the character goes to a Target:
#:
#: - `mobs`: an attack fires there, at the Target's mobs;
#: - `look_around`: no mob is in sight, and it goes to look;
#: - `abandon`: movement recovery's Abandon gave it;
#: - `crowded_out`: settled players leave no room, and it stays;
#: - `claimed`: a Claim on `DESTINATION` serves its point.
type Why = Literal["mobs", "look_around", "abandon", "crowded_out", "claimed"]

#: A mob's detection box in virtual px: left, top, right, bottom.
type MobBox = tuple[float, float, float, float]


@dataclass(frozen=True, slots=True)
class Target:
    """
    Where the character goes, and why.

    :ivar point: Where it goes, in virtual px: for `mobs`, the standing spot
        an attack fires from.
    :ivar why: Why it goes there (`Why`).
    :ivar mobs: The mobs it aims at: those the attack that fires at `point`
        reaches, facing `facing`. None for any other `why`.
    :ivar facing: Which way to arrive facing, for a one-sided attack; None for
        a two-sided one, and for any `why` but `mobs`.
    :ivar score: What the source scored `point` at, when it scores
        (`hunting_area`: mobs reached per second of travel); None otherwise.
    :ivar stand: Where the character stands instead of `point`, once it is
        there: where it is, so that no walk is planned for the last few px
        (#689). Served as `DESTINATION` in place of `point` until the Pilot
        (#709) judges arrival itself; None while it is on its way.
    """

    point: Point
    why: Why
    mobs: tuple[MobBox, ...] = ()
    facing: Side | None = None
    score: float | None = None
    stand: Point | None = None

    def same_as(self, other: Target | None) -> bool:
        """
        Whether `other` is this Target: the same point for the same reason.
        A re-score that keeps the point, with other mobs, another score or
        another place to stand, is the same Target.
        """
        return other is not None and (self.point, self.why) == (
            other.point,
            other.why,
        )

    @property
    def served(self) -> Point:
        """What `DESTINATION` serves for it: `stand` once there, else `point`."""
        return self.point if self.stand is None else self.stand
