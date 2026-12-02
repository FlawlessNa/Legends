"""The ground a foothold gives: whether it spans a column, and its height there."""

from game_data.catalogue import Foothold


def spans(foothold: Foothold, x: int) -> bool:
    """Whether the foothold covers column `x`, its ends included."""
    return min(foothold.x1, foothold.x2) <= x <= max(foothold.x1, foothold.x2)


def height(foothold: Foothold, x: int) -> int:
    """
    The foothold's `y` at column `x`, on the line between its ends; a wall's
    top.
    """
    if foothold.x1 == foothold.x2:
        return min(foothold.y1, foothold.y2)
    share = (x - foothold.x1) / (foothold.x2 - foothold.x1)
    return round(foothold.y1 + share * (foothold.y2 - foothold.y1))
