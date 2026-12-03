"""
`maple.decision_makers.live_view` (#693): the live view's drawing, with no window
opened, on the Fixture map of `test_hunting_area`, its canvas pixel 16 virtual px.
"""

import numpy as np

from game_data.sprites import Sprite
from maple.bots.training import TrainingBot
from maple.decision_makers import LiveView
from maple.decision_makers.live_view import (
    CAPTION,
    FRAME_SCALE,
    MapPanel,
    compose,
    scaled_frame,
)
from maple.model.navigation import Path
from maple.model.world import HuntingArea
from tests.test_maple.test_hunting_area_window import CANVAS, world

GREEN = (80, 220, 80)
RED = (60, 60, 240)
BLUE = (255, 160, 60)
WHITE = (240, 240, 240)


def panel(width: int = 440, max_height: int = 1000) -> MapPanel:
    canvas = Sprite("minimap", np.zeros((CANVAS[1], CANVAS[0], 4), np.uint8), (0, 0))
    return MapPanel(world(), canvas, width, max_height)


def colour_at(image: np.ndarray, point: tuple[int, int]) -> tuple[int, ...]:
    x, y = point
    return tuple(int(v) for v in image[y, x])


def test_the_map_is_fitted_to_the_frames_width_and_a_height_at_most() -> None:
    # The canvas is 220 x 125: at 440 wide, 2 window px each.
    wide = panel(440, 1000)
    drawn = wide.draw(None, None)

    assert wide.factor == 2.0
    assert drawn.shape == (250 + CAPTION, 440, 3)
    # Capped at 125 px tall: 1 window px each, padded to the frame's width.
    assert panel(440, 125).factor == 1.0
    assert panel(440, 125).draw(None, None).shape == (125 + CAPTION, 440, 3)


def test_the_character_and_its_destination_are_drawn_where_they_are() -> None:
    view = panel()
    here, there = (300.0, 0.0), (900.0, 0.0)

    drawn = view.draw(here, there)

    assert colour_at(drawn, view.to_window(here)) == GREEN
    x, y = view.to_window(there)
    ring = [colour_at(drawn, (x + dx, y)) for dx in range(5, 9)]
    assert RED in ring


def test_the_path_and_the_hunting_area_are_drawn() -> None:
    view = panel()
    area = HuntingArea(left=0, top=-500, right=1000, bottom=300, name="a")
    path_points = ((300.0, 0.0), (900.0, 0.0))

    drawn = view.draw(None, None, _walk(*path_points), area)

    middle = view.to_window((600.0, 0.0))
    assert colour_at(drawn, middle) == BLUE
    corner = view.to_window((area.left, area.top))
    assert colour_at(drawn, corner) == WHITE


def test_the_caption_says_where_it_is_headed_and_how_far() -> None:
    view = panel()
    with_both = view.draw((300.0, 0.0), (900.0, 0.0))
    without = view.draw((300.0, 0.0), None)

    assert not np.array_equal(with_both[-20:], without[-20:])


def test_the_frame_is_shown_at_half_the_clients_size_over_the_map() -> None:
    frame = np.zeros((1080, 1920, 4), np.uint8)

    scaled = scaled_frame(frame)
    map_panel = panel(960, 324).draw(None, None)
    image = compose(scaled, map_panel)

    assert FRAME_SCALE == 0.5
    assert scaled.shape == (540, 960, 3)
    assert image.shape == (540 + map_panel.shape[0], 960, 3)


def test_a_training_bot_runs_the_live_view() -> None:
    bot = TrainingBot.__new__(TrainingBot)
    bot.rotation = "random"

    assert LiveView in bot._decision_makers()  # pyright: ignore[reportPrivateUsage] - the list it builds


class _Move:
    """A Path move as the drawing reads it: where it starts and ends."""

    def __init__(self, start: tuple[float, float], end: tuple[float, float]) -> None:
        self.start = start
        self.end = end


def _walk(start: tuple[float, float], end: tuple[float, float]) -> Path:
    return Path((_Move(start, end),))  # pyright: ignore[reportArgumentType] - a stand-in move
