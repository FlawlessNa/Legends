"""
A map's mobs as detection classes (`MapleMob`), each with its body
(`maple.model.world.mob_body`) when known.
"""

from typing import ClassVar

from botting.models_abstractions import BaseMob
from maple.model.world.mob_body import MobBody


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
