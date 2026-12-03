"""
`LiveView`: one small window, beside the client, showing what the bot sees and
where it is going (#693). It replaces the client-sized "Detection Model" window
that `botting` drew on every detection.

**Above**, the last detected frame with the model's boxes, at `FRAME_SCALE` of
the client (the frame alone before any detection). **Below**, the map as the
Hunting Area window draws it (`hunting_area_window.map_base`), fitted to the
frame's width and at most `MAP_SHARE` of its height (maps are mostly wide), with:

- the platforms, grey, and the Hunting Area with its stretches, white and
  yellow, when the rotation hunts one;
- the planned Path, blue, from the character to where it is headed;
- the character, a green dot, and its destination, a red ring;
- a line of text: the destination and how far it is, in virtual px.

It only peeks at what the others last read (`observes`): no capture, no
minimap read and no model pass of its own, and never a key or a mouse event.
Its window never takes the foreground (`never_in_front`).
The frame stutters at the pace detections run, which is fine. The drawing is
`MapPanel.draw` and `compose`, which call no window.
"""

from __future__ import annotations

import logging
import math
import multiprocessing.connection
import multiprocessing.managers
from collections.abc import Sequence
from typing import TYPE_CHECKING, Final

import cv2
import numpy as np
import win32con
import win32gui

from botting import PARENT_LOG
from botting.core import BotData, DecisionMaker
from botting.visuals import InGameDetectionVisuals
from maple.launchers.hunting_area_window import Image, map_base, place_window

from .providers import DESTINATION, FRAME, HANDLE, POSITION, WORLD_MAP
from .providers.hunting_area import AREA_STRETCHES, HUNTING_AREA
from .providers.pathing import PATH
from .providers.screen_readers import MINIMAP_READER

if TYPE_CHECKING:
    from game_data.sprites import Sprite
    from maple.model.navigation import Path
    from maple.model.world import HuntingArea, Stretch, WorldMap

logger = logging.getLogger(f"{PARENT_LOG}.{__name__}")

TITLE: Final = "Live view"
FRAME_SCALE: Final = 0.5
"""The frame's share of the client's size, on each axis."""
REFRESH: Final = 0.25
"""Seconds between two drawings."""
MAP_SHARE: Final = 0.6
"""The tallest the map is drawn, as a share of the frame's height."""
CAPTION: Final = 22
"""The strip under the map its line of text is written in, in window px."""

_GREY = (150, 150, 150)
_YELLOW = (60, 220, 240)
_WHITE = (240, 240, 240)
_BLUE = (255, 160, 60)
_GREEN = (80, 220, 80)
_RED = (60, 60, 240)

type Point = tuple[float, float]


class MapPanel:
    """
    The map, drawn once over its minimap canvas, and what moves over it.
    """

    def __init__(
        self, world_map: WorldMap, canvas: Sprite, width: int, max_height: int
    ) -> None:
        """
        :param canvas: The map's minimap canvas, which positions are pixels on.
        :param width: The panel's width, in window px: the frame's.
        :param max_height: The tallest the map may be drawn, in window px.
        :raises ValueError: The map has no minimap transform.
        """
        if world_map.minimap is None:
            raise ValueError(f"map {world_map.id} has no minimap to draw it on")
        self.world_map = world_map
        self._transform = world_map.minimap
        canvas_height, canvas_width = canvas.rgba.shape[:2]
        self.factor = min(width / canvas_width, max_height / canvas_height)
        drawn = map_base(canvas, self.factor)[
            : round(canvas_height * self.factor), : round(canvas_width * self.factor)
        ]
        self._base = np.full((drawn.shape[0] + CAPTION, width, 3), 30, np.uint8)
        self._base[: drawn.shape[0], : drawn.shape[1]] = drawn
        self._platforms = self._base.copy()
        for platform in world_map.platforms:
            for f in platform.footholds:
                cv2.line(
                    self._platforms,
                    self.to_window((f.x1, f.y1)),
                    self.to_window((f.x2, f.y2)),
                    _GREY,
                    1,
                )

    def to_window(self, virtual: Point) -> tuple[int, int]:
        """A virtual position, in panel px."""
        x, y = self._transform.to_canvas(virtual)
        return round(x * self.factor), round(y * self.factor)

    def draw(
        self,
        position: Point | None,
        destination: Point | None,
        path: Path | None = None,
        area: HuntingArea | None = None,
        stretches: Sequence[Stretch] = (),
    ) -> Image:
        """The panel now: the map with the area, the Path, the character and its
        destination over it, and a line of text."""
        image = self._platforms.copy()
        where = self.to_window
        if area is not None:
            cv2.rectangle(
                image,
                where((area.left, area.top)),
                where((area.right, area.bottom)),
                _WHITE,
                1,
            )
        for stretch in stretches:
            left = (stretch.left, stretch.y_at(stretch.left))
            right = (stretch.right, stretch.y_at(stretch.right))
            if left[1] is not None and right[1] is not None:
                cv2.line(image, where(left), where(right), _YELLOW, 2)  # pyright: ignore[reportArgumentType] - checked above
        if path is not None and path.moves:
            points = [path.moves[0].start, *(m.end for m in path.moves)]
            line = np.array([where(p) for p in points], np.int32)
            cv2.polylines(image, [line], False, _BLUE, 2)
        if destination is not None:
            cv2.circle(image, where(destination), 7, _RED, 2)
        if position is not None:
            cv2.circle(image, where(position), 5, _GREEN, -1)
        cv2.putText(
            image,
            _caption(position, destination),
            (6, image.shape[0] - 8),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.45,
            _WHITE,
            1,
            cv2.LINE_AA,
        )
        return image


def _caption(position: Point | None, destination: Point | None) -> str:
    """Where it is headed, and how far that is."""
    if destination is None:
        return "no destination"
    x, y = destination
    text = f"to ({x:.0f}, {y:.0f})"
    if position is not None:
        text += f", {math.dist(position, destination):.0f} px away"
    return text


def scaled_frame(pixels: np.ndarray) -> Image:
    """A frame's BGR pixels at `FRAME_SCALE`."""
    return cv2.resize(
        np.ascontiguousarray(pixels[:, :, :3]),
        None,
        fx=FRAME_SCALE,
        fy=FRAME_SCALE,
        interpolation=cv2.INTER_AREA,
    ).astype(np.uint8)


def compose(frame: Image, panel: Image) -> Image:
    """The frame over the map, the narrower one padded on its right."""
    width = max(frame.shape[1], panel.shape[1])
    return np.vstack([_widened(frame, width), _widened(panel, width)])


def _widened(image: Image, width: int) -> Image:
    """`image` padded on its right to `width` columns."""
    if image.shape[1] >= width:
        return image
    pad = np.full((image.shape[0], width - image.shape[1], 3), 30, np.uint8)
    return np.hstack([image, pad])


def never_in_front(title: str, client: int) -> None:
    """
    Keep window `title` from ever taking the foreground (`WS_EX_NOACTIVATE`),
    and hand it back to the client, which its creation took it from. The bot's
    frames are refused while the client isn't in front, and its keys go to the
    window in front: the first live run lost both to this window (#693).
    """
    window = win32gui.FindWindow(None, title)
    if not window:
        return
    style = win32gui.GetWindowLong(window, win32con.GWL_EXSTYLE)
    win32gui.SetWindowLong(
        window, win32con.GWL_EXSTYLE, style | win32con.WS_EX_NOACTIVATE
    )
    try:
        win32gui.SetForegroundWindow(client)
    except win32gui.error as error:
        # Windows can refuse it; the controller brings the client to the front
        # before its next keys, as it always does.
        logger.debug("The client could not be put back in front: %s", error)


class LiveView(DecisionMaker):
    """Draws the live view every `REFRESH` s; see the module docstring."""

    _throttle = REFRESH
    reads = (HANDLE,)
    observes = (
        FRAME,
        POSITION,
        DESTINATION,
        PATH,
        WORLD_MAP,
        MINIMAP_READER,
        HUNTING_AREA,
        AREA_STRETCHES,
    )

    def __init__(
        self,
        metadata: multiprocessing.managers.DictProxy,
        data: BotData,
        pipe: multiprocessing.connection.Connection,
        **kwargs: object,
    ) -> None:
        super().__init__(metadata, data, pipe)
        self._panel: MapPanel | None = None
        self._placed = False
        self._failed = False

    async def _decide(self) -> None:
        if self._failed:
            return
        try:
            self._show()
        except cv2.error as error:
            # No display, or the window closed under it: the bot goes on blind.
            self._failed = True
            logger.warning("%s stops drawing: %s", self, error)

    def _show(self) -> None:
        frame = self.peek(FRAME)
        if frame is None or not frame.ok:
            return
        handle = self.read(HANDLE)
        plotted = InGameDetectionVisuals.last_plot(handle)
        left = scaled_frame(frame.pixels if plotted is None else plotted)
        panel = self._map_panel(left.shape[1], round(left.shape[0] * MAP_SHARE))
        if panel is None:
            image = left
        else:
            reading = self.peek(POSITION)
            position = (
                None
                if reading is None or reading.value is None
                else (reading.value.x, reading.value.y)
            )
            image = compose(
                left,
                panel.draw(
                    position,
                    self.peek(DESTINATION),
                    self.peek(PATH),
                    self.peek(HUNTING_AREA),
                    self.peek(AREA_STRETCHES) or (),
                ),
            )
        if not self._placed:
            self._placed = True
            cv2.namedWindow(TITLE, cv2.WINDOW_AUTOSIZE)
            never_in_front(TITLE, handle)
            place_window(TITLE, image.shape[1], image.shape[0], handle)
        cv2.imshow(TITLE, image)
        cv2.waitKey(1)

    def _map_panel(self, width: int, max_height: int) -> MapPanel | None:
        """The map's panel, made once both the map and its canvas are known."""
        if self._panel is None:
            world_map = self.peek(WORLD_MAP)
            reader = self.peek(MINIMAP_READER)
            canvas = None if reader is None else reader.canvas
            if world_map is None or canvas is None or world_map.minimap is None:
                return None
            self._panel = MapPanel(world_map, canvas, width, max_height)
        return self._panel
