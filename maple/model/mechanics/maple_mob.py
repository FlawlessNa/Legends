"""
A map's mobs as detection classes (`MapleMob`), and where each can be hit
(`MobBody`).

**A mob's body** is where an attack hits it: the client's `lt`/`rb` box on
each of its frames, from its feet. A detection box is the sprite the model
sees, which a mob's bounce or effects can make far taller than its body: a
mob standing on the platform below then reached up into an attack's reach
from above (#690). `MobBody` is the union of every frame's box, so a mob is
counted on any frame it could be hit on; `MobBody.at` stands it on a
detection's feet, its bottom-centre, which the detection does place well.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import ClassVar

from botting.models_abstractions import BaseMob
from game_data.catalogue.model import MobFrame


@dataclass(frozen=True, slots=True)
class MobBody:
    """
    Where a mob can be hit, in virtual px from its feet, as the client's
    `lt`/`rb`: `lt_y` is negative, above the feet.
    """

    lt_x: int
    lt_y: int
    rb_x: int
    rb_y: int

    @classmethod
    def of(cls, frames: Iterable[MobFrame]) -> MobBody | None:
        """The union of the frames' boxes; `None` when no frame has one."""
        boxes = [
            (f.lt_x, f.lt_y, f.rb_x, f.rb_y)
            for f in frames
            if f.lt_x is not None
            and f.lt_y is not None
            and f.rb_x is not None
            and f.rb_y is not None
        ]
        if not boxes:
            return None
        return cls(
            min(b[0] for b in boxes),
            min(b[1] for b in boxes),
            max(b[2] for b in boxes),
            max(b[3] for b in boxes),
        )

    def at(
        self, box: Sequence[float], scale: tuple[float, float]
    ) -> tuple[float, float, float, float]:
        """
        This body standing on the feet of detection `box` (`x1, y1, x2, y2`):
        the middle of its bottom edge. `scale` is the box's units per virtual
        px on each axis.
        """
        x1, _y1, x2, y2 = box
        middle = (x1 + x2) / 2
        sx, sy = scale
        return (
            middle + self.lt_x * sx,
            y2 + self.lt_y * sy,
            middle + self.rb_x * sx,
            y2 + self.rb_y * sy,
        )


class MapleMob:
    """
    Factory that creates BaseMob subclasses by name.
    The name is the mob's in-game display name as a string (e.g. "PackPinky").
    Detection attributes (_filter, _preprocess_img, etc.) default to None and
    are expected to be provided by a trained ML model at runtime. `body` is
    the mob's `MobBody`, or `None` when it isn't known.
    """

    _created_classes: ClassVar[dict[str, type]] = {}

    def __new__(cls, mob_name: str, body: MobBody | None = None) -> BaseMob:
        return cls.create(mob_name, body)

    @classmethod
    def create(cls, mob_name: str, body: MobBody | None = None) -> BaseMob:
        if mob_name not in cls._created_classes:
            mob_class = type(
                mob_name,
                (BaseMob,),
                {"_filter": None, "_preprocess_img": None, "body": None},
            )
            cls._created_classes[mob_name] = mob_class
        mob = cls._created_classes[mob_name]()
        mob.body = body  # pyright: ignore[reportAttributeAccessIssue] - set on the class made above
        return mob
