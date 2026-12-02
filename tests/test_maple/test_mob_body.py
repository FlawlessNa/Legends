"""
A mob's body (`MobBody`, #690): the union of its frames' `lt`/`rb`, stood on a
detection's feet, so that a mob on the platform below is no longer in reach
because its detection box is tall.
"""

from collections.abc import Sequence
from contextlib import AbstractContextManager
from types import SimpleNamespace
from typing import Any

import numpy as np

from game_data.catalogue.model import MobFrame
from maple.bots.map_mobs import MapMob, mob_bodies
from maple.decision_makers.mob_detection import get_mobs_positions_in_img
from maple.model.characters.placed_reach import Placement, in_reach
from maple.model.characters.reach import Reach
from maple.model.mechanics.maple_mob import MapleMob, MobBody

#: Bubbling's, from the client: its `move` frames bounce up to 66 px.
BUBBLING = MobBody(-31, -66, 26, 0)
#: A 1920 x 1080 frame's client px per virtual px (its play area is 1366 x 768).
SCALE = (1920 / 1366, 1080 / 768)
#: Slash Blast with a two-handed sword, as the first live run logged it.
SLASH_BLAST = Reach(-75, -30, -47, -16)


def _frame(box: tuple[int, int, int, int] | None, action: str = "stand") -> MobFrame:
    lt_x, lt_y, rb_x, rb_y = box if box is not None else (None, None, None, None)
    return MobFrame(action, 0, None, 0, 0, lt_x, lt_y, rb_x, rb_y, None, None, None)


def test_a_body_is_the_union_of_its_frames_boxes() -> None:
    frames = [
        _frame((-28, -44, 24, 0)),
        _frame((-31, -66, 26, 0), "move"),
        _frame(None, "die1"),
    ]

    assert MobBody.of(frames) == BUBBLING


def test_a_mob_whose_frames_have_no_box_has_no_body() -> None:
    assert MobBody.of([_frame(None)]) is None


def test_a_body_stands_on_the_detections_feet_scaled() -> None:
    body = MobBody(-10, -20, 10, 0)

    assert body.at((100, 50, 140, 200), (2.0, 1.5)) == (100.0, 170.0, 140.0, 200.0)


class _Detected:
    """A mob kind whose detector finds `boxes`, with a `body` or none."""

    def __init__(self, boxes: list[Sequence[int]], body: MobBody | None) -> None:
        self.boxes = boxes
        self.body = body

    def get_onscreen_mobs(self, *_: Any, **__: Any) -> list[Sequence[int]]:  # noqa: ANN401
        return self.boxes


def test_detections_become_the_mobs_body_on_their_feet() -> None:
    image = np.zeros((1080, 1920, 3), np.uint8)
    tall = (900, 400, 1000, 590)  # a bounce: 190 px tall, its feet at y 590
    mob = _Detected([tall], MobBody(-10, -20, 10, 0))

    (found,) = get_mobs_positions_in_img(image, [mob], 0)  # pyright: ignore[reportArgumentType] - a stand-in mob

    assert found == (936, 562, 964, 590)


def test_a_mob_without_a_body_keeps_its_box() -> None:
    image = np.zeros((1080, 1920, 3), np.uint8)
    mob = _Detected([(900, 400, 1000, 590)], None)

    assert get_mobs_positions_in_img(image, [mob], 0) == [(900, 400, 1000, 590)]  # pyright: ignore[reportArgumentType] - a stand-in mob


def test_a_mob_on_the_platform_below_is_out_of_reach_once_bodied() -> None:
    """
    The first live Stage B run: the character on the upper platform, its feet at
    y 500; a Bubbling on the bottom one, its feet 86 client px lower. Its
    detection box came up to 30 px above the character's feet, into Slash
    Blast's reach; its body stops 7 px below them.
    """
    where = Placement.on_screen((960, 400, 1000, 500), (1920, 1080), (1366, 768), 1080)
    detection = (900.0, 470.0, 992.0, 586.0)

    assert in_reach(SLASH_BLAST, "left", [detection], where)
    assert not in_reach(SLASH_BLAST, "left", [BUBBLING.at(detection, SCALE)], where)


def test_a_mob_on_the_characters_platform_stays_in_reach() -> None:
    where = Placement.on_screen((960, 400, 1000, 500), (1920, 1080), (1366, 768), 1080)
    beside = BUBBLING.at((860.0, 420.0, 940.0, 500.0), SCALE)

    assert in_reach(SLASH_BLAST, "left", [beside], where)


class _Catalogue(AbstractContextManager["_Catalogue"]):
    def __exit__(self, *_: object) -> None:
        return None

    def mob(self, mob_id: int) -> SimpleNamespace:
        frames = {14: [_frame((-31, -66, 26, 0))], 15: [_frame(None)]}[mob_id]
        return SimpleNamespace(frames=frames)


def test_the_maps_mobs_bodies_come_by_detection_class() -> None:
    mobs = [
        MapMob("Bubbling", "Bubbling", 14),
        MapMob("Boxless", "Boxless", 15),
        MapMob("mob 99", None, 99),
        MapMob("Unknown", "Unknown"),
    ]

    assert mob_bodies(mobs, _Catalogue) == {"Bubbling": BUBBLING}  # pyright: ignore[reportArgumentType] - a stand-in catalogue


def test_a_maple_mob_carries_its_body() -> None:
    assert MapleMob("BodyTestMob", BUBBLING).body == BUBBLING  # pyright: ignore[reportAttributeAccessIssue] - set by the factory
    assert MapleMob("BodyTestMob").body is None  # pyright: ignore[reportAttributeAccessIssue] - set by the factory
