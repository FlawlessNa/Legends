"""
Perception: one look at the client, made once per frame (#706).

An **Observation** is everything the DecisionMakers take from one frame: the
frame itself, the Camera it was read through, the play area above the chat, the
character's position and its box on screen, whether it is on a rope or in the
air, and the mobs. It is a plain, immutable value.

`perceive` makes one. It captures nothing and sends nothing: it reads the frame
it is handed with the readers it is handed. `PerceptionProvider`
(`providers/perception.py`) calls it in a worker thread, once per new frame,
and every DecisionMaker reads the latest one.

**Each model runs once per frame.** Mob detection, the position fusion's
character finder and the on-screen fallback all call the detection model on
the same pixels at `DETECTION_THRESHOLD`, the lowest threshold any of them
uses, so the prediction cache (`InGameDetectionVisuals.run_detection_model`)
answers all but the first. Each of them uses 0.65 today, so none filters
further.

**The stateful readers are touched only here.** The position fusion's
continuity, the on-screen continuity (`Character`'s picker) and
`PositionReader`'s timers belong to the thread that calls `perceive`, and
nothing else reads them. A position read that fails is returned
(`Observation.position_failure`), not acted on: the loop hands it to
`MinimapRecovery` when `POSITION` is read, as it always has.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from botting import PARENT_LOG
from botting.screen import Frame, Reading, Status
from botting.utilities import Box
from botting.visuals import InGameDetectionVisuals
from maple.model.navigation import Point
from maple.screen.minimap import MinimapState, MinimapView
from maple.screen.position import Fusion, PositionFusion, VirtualPosition
from maple.screen.position.characters import YOLO_THRESHOLD
from maple.telemetry_events import (
    POSITION_ON_SCREEN,
    POSITION_READ,
    PositionOnScreenPayload,
    PositionReadPayload,
)

from .mob_detection import (
    get_mobs_positions_in_img,
    mob_boxes_in_virtual_px,
    mobs_in_virtual_px,
)

if TYPE_CHECKING:
    from botting.models_abstractions import BaseMob
    from maple.model.characters.character import Character
    from maple.model.world import WorldMap
    from maple.screen.chat import ChatReader
    from maple.screen.minimap import MinimapReader
    from maple.screen.position import Camera

logger = logging.getLogger(f"{PARENT_LOG}.{__name__}")

type OnScreenBox = tuple[int, int, int, int]
"""`(x1, y1, x2, y2)` in client px."""

type ClientBox = tuple[int, int, int, int]
"""A mob's `(x1, y1, x2, y2)` in client px."""

type Emit = Callable[[str, Mapping[str, Any]], None]
"""Emits a Telemetry Record: an Event Type and its payload."""

#: The detection model's acceptance threshold for our character's box, when
#: the position fusion did not choose one (`on_screen_box`).
ON_SCREEN_ACCEPTANCE = 0.65

#: The threshold every model runs at: the lowest its callers use (mobs, the
#: fusion's finder, the on-screen fallback), so one pass serves them all.
DETECTION_THRESHOLD = min(
    InGameDetectionVisuals.DEFAULT_THRESHOLD, YOLO_THRESHOLD, ON_SCREEN_ACCEPTANCE
)

UNPLACED_LIMIT = 120.0
"""
Wall seconds the minimap may stay shown without placing the character's
marker before the bot stops holding (#502). Until then the position is
`UNSURE`, so no Path is planned and no movement key is sent; past it,
`POSITION`'s error handler gets one last try (moving the cursor off the
minimap, re-showing it, 5 checks: about 10 s more), and the bot fails if that
can't place it either.

Why 120 s: movement recovery reports an unsure position after 30 s
(`RecoveryThresholds.unsure_window`), so the hold is logged and reported well
before it ends. What it waits out passes in seconds: a player or a window over
the marker, the character walking out of a corner where too little of it is
drawn. A character that can't be placed for two minutes is standing still in
front of anyone watching, and a bot that can't see itself shouldn't go on.
"""


@dataclass(frozen=True, slots=True)
class SeenMob:
    """
    One mob on an Observation's frame.

    :ivar box: Where it is on the client (`get_mobs_positions_in_img`): its
        body standing on its detection's feet when its body is known, its
        detection box otherwise.
    :ivar virtual: That box in virtual px, `(left, top, right, bottom)`,
        placed through the Observation's Camera; None without one.
    :ivar feet: Where it stands in virtual px, the middle of its box's bottom
        edge; None without a Camera.
    """

    box: ClientBox
    virtual: tuple[float, float, float, float] | None = None
    feet: Point | None = None


@dataclass(frozen=True, slots=True)
class Observation:
    """
    One look at the client: what every DecisionMaker reads from one frame.

    :ivar frame: The frame it was made from.
    :ivar camera: The Camera the position read matched on it; None when it
        matched none.
    :ivar minimap: The minimap, read on the frame.
    :ivar minimap_box: The whole minimap, in client px: this frame's, or the
        last one read before it; None before any.
    :ivar play_area: The client above the chat, in client px: what an attack
        reaches into (the Pilot's hitting cut). The whole client when the chat is
        not found.
    :ivar position: The character's fused virtual position, with its status.
    :ivar position_failure: Why the position read failed, when it raised for
        `MinimapRecovery` (`PositionReader`); None when it did not. `POSITION`
        raises it when read.
    :ivar on_screen: The character's box on the client, None when not found.
    :ivar on_rope: Whether the position is on a rope or a ladder.
    :ivar airborne: Whether the position is on no Platform and no rope: in
        the air. Both are False when the position is not known.
    :ivar mobs: The mobs on the frame.
    """

    frame: Frame
    camera: Camera | None
    minimap: Reading[MinimapView]
    minimap_box: Box | None
    play_area: Box
    position: Reading[VirtualPosition]
    position_failure: str | None
    on_screen: OnScreenBox | None
    on_rope: bool
    airborne: bool
    mobs: tuple[SeenMob, ...]

    @property
    def captured_at(self) -> float:
        """When its frame was captured, on `time.monotonic()`."""
        return self.frame.captured_at

    @property
    def client_size(self) -> tuple[int, int]:
        """The client's `(width, height)` when its frame was captured."""
        return self.frame.client_size

    @property
    def scale(self) -> tuple[float, float] | None:
        """Client px per virtual px, from the Camera; None without one."""
        return None if self.camera is None else self.camera.scale(self.client_size)


@dataclass(frozen=True)
class Senses:
    """
    What `perceive` reads a frame with: the Bot's readers, each None when the
    Bot has none.

    :ivar handle: The client's window: the detection cache's id.
    :ivar mobs: The map's mobs, as detection looks for them.
    :ivar minimap: The minimap's reader.
    :ivar chat: The chat's reader, which places the chat the play area stops at.
    :ivar world_map: The map, for the footing.
    :ivar fusion: The position fusion, whose last read gives the Camera and our
        box.
    :ivar position: The position's reader, on `fusion`.
    :ivar character: The character, whose detection finds its box when the
        fusion chose none.
    :ivar emit: Emits `position.on_screen`.
    """

    handle: int
    emit: Emit
    mobs: tuple[BaseMob, ...] = ()
    minimap: MinimapReader | None = None
    chat: ChatReader | None = None
    world_map: WorldMap | None = None
    fusion: PositionFusion | None = None
    position: PositionReader | None = None
    character: Character | None = None


def perceive(
    frame: Frame,
    senses: Senses,
    previous: Observation | None = None,
    stages: dict[str, float] | None = None,
) -> Observation:
    """
    The Observation of `frame`. Runs each detection model once, reads the
    minimap and the position, and sends nothing.

    :param senses: What reads the frame.
    :param previous: The Observation before this one, whose minimap box is
        kept when this frame's minimap is not read.
    :param stages: Given, it gets the seconds each stage took, by `STAGES`
        name (`perception.rate`, #721).
    """
    lap = _Lap(stages)
    minimap = (
        Reading.unsure(frame.captured_at, "no minimap reader")
        if senses.minimap is None
        else senses.minimap.read(frame)
    )
    lap("minimap")
    minimap_box = (
        minimap.value.bounds
        if minimap.status is Status.READ and minimap.value is not None
        else None
        if previous is None
        else previous.minimap_box
    )
    chat = None if senses.chat is None else senses.chat.region(frame)
    lap("chat")
    width, height = frame.client_size
    play_area = Box(
        left=0, right=width, top=0, bottom=height if chat is None else chat.top
    )
    position, failure = _position(frame, minimap, senses)
    fused = None if senses.fusion is None else senses.fusion.last
    # The fusion's read is this frame's only when the position was read.
    camera_s = 0.0 if fused is None or senses.position is None else fused.camera_s
    lap.split("camera", "position", camera_s)
    camera = None if fused is None else fused.camera
    hide = [region for region in (minimap_box, chat) if region is not None]
    on_screen = on_screen_box(frame, senses, fused, position, hide)
    on_rope, airborne = footing(position, senses.world_map)
    lap("on_screen")
    mobs = _mobs(frame, senses, camera)
    lap("mobs")
    return Observation(
        frame=frame,
        camera=camera,
        minimap=minimap,
        minimap_box=minimap_box,
        play_area=play_area,
        position=position,
        position_failure=failure,
        on_screen=on_screen,
        on_rope=on_rope,
        airborne=airborne,
        mobs=mobs,
    )


#: `perceive`'s stages, in the order it runs them.
STAGES = ("minimap", "chat", "camera", "position", "on_screen", "mobs")


class _Lap:
    """Times `perceive`'s stages one after the other into `stages`, if any."""

    def __init__(self, stages: dict[str, float] | None) -> None:
        self._stages = stages
        self._last = time.perf_counter()

    def __call__(self, stage: str) -> None:
        """`stage` ends now: it took the time since the last one ended."""
        now = time.perf_counter()
        if self._stages is not None:
            self._stages[stage] = now - self._last
        self._last = now

    def split(self, first: str, rest: str, first_took: float) -> None:
        """A stage that ends now, of which `first_took` seconds were `first`'s
        and the remainder `rest`'s."""
        now = time.perf_counter()
        if self._stages is not None:
            took = now - self._last
            self._stages[first] = min(first_took, took)
            self._stages[rest] = took - self._stages[first]
        self._last = now


def _position(
    frame: Frame, minimap: Reading[MinimapView], senses: Senses
) -> tuple[Reading[VirtualPosition], str | None]:
    """The position read on `frame`, and why it failed when it raised."""
    if senses.position is None:
        return Reading.unsure(frame.captured_at, "no position is read"), None
    try:
        return senses.position(frame, minimap), None
    except ValueError as error:
        return Reading.unsure(frame.captured_at, str(error)), str(error)


def footing(
    position: Reading[VirtualPosition], world_map: WorldMap | None
) -> tuple[bool, bool]:
    """Whether `position` is on a rope, and whether it is in the air."""
    if world_map is None or position.value is None:
        return False, False
    point = (position.value.x, position.value.y)
    on_rope = world_map.rope_at(point) is not None
    return on_rope, not on_rope and world_map.platform_at(point) is None


def _mobs(frame: Frame, senses: Senses, camera: Camera | None) -> tuple[SeenMob, ...]:
    """The map's mobs on `frame`, placed through `camera` when there is one."""
    if not senses.mobs:
        return ()
    found = get_mobs_positions_in_img(
        frame.pixels, senses.mobs, senses.handle, threshold=DETECTION_THRESHOLD
    )
    boxes = [_client_box(box) for box in found]
    if camera is None:
        return tuple(SeenMob(box) for box in boxes)
    size = frame.client_size
    virtual = mob_boxes_in_virtual_px(found, size, camera)
    feet = mobs_in_virtual_px(found, size, camera)
    return tuple(
        SeenMob(box, v, f) for box, v, f in zip(boxes, virtual, feet, strict=True)
    )


def _client_box(box: Sequence[int]) -> ClientBox:
    """A detection's `x1, y1, x2, y2` as ints: numpy's are converted here."""
    x1, y1, x2, y2 = box
    return int(x1), int(y1), int(x2), int(y2)


# --- our character on screen ------------------------------------------------------


def on_screen_box(
    frame: Frame,
    senses: Senses,
    fused: Fusion | None,
    position: Reading[VirtualPosition],
    hide: Sequence[Box],
) -> OnScreenBox | None:
    """
    Our character's box on `frame`: the one the position fusion chose, clipped
    to the client, when the read is `fused` (#680); else the detection model's
    (`Character.get_onscreen_position`), with `hide` masked; None when neither
    finds it. Each answer is recorded (`position.on_screen`).

    :param fused: The fusion's read of `frame`, which gave `position`.
    :param hide: Where a character found is not ours: the minimap and the chat.
    """
    box, why = _fused_box(frame, fused, position)
    if box is not None:
        senses.emit(POSITION_ON_SCREEN, on_screen_payload("fused", box, ""))
        return box
    found = None
    if senses.character is not None:
        found = senses.character.get_onscreen_position(
            frame.pixels,
            senses.handle,
            list(hide),
            acceptance_threshold=DETECTION_THRESHOLD,
        )
    source = None if found is None else "detection"
    senses.emit(POSITION_ON_SCREEN, on_screen_payload(source, found, why))
    return found


def _fused_box(
    frame: Frame, fused: Fusion | None, position: Reading[VirtualPosition]
) -> tuple[OnScreenBox | None, str]:
    """The fusion's box when the read is `fused`, clipped; else None, and why."""
    if fused is None:
        return None, "no position is read on this map"
    if fused.position != position:
        return None, "the position wasn't read by the fusion"
    if fused.box is None:
        value = position.value
        state = position.status.value if value is None else value.source.value
        return None, f"position {state}: {position.detail}"
    width, height = frame.client_size
    x1, y1, x2, y2 = fused.box
    return (max(0, x1), max(0, y1), min(width, x2), min(height, y2)), ""


def on_screen_payload(
    source: str | None, box: OnScreenBox | None, detail: str
) -> PositionOnScreenPayload:
    """`position.on_screen`'s payload."""
    x1, y1, x2, y2 = (None,) * 4 if box is None else (int(v) for v in box)
    return {
        "source": source,
        "x1": x1,
        "y1": y1,
        "x2": x2,
        "y2": y2,
        "detail": detail,
    }


# --- the virtual position ---------------------------------------------------------


class PositionReader:
    """
    The character's virtual position (`PositionFusion`), from a frame and the
    minimap read on it. Every read is recorded (`position.read`), unsure ones
    included. Only `perceive` calls it (#706).

    **Who handles an unsure position** (#396). When the minimap gave no
    position, this raises, and `MinimapRecovery` makes the minimap readable
    again. When the minimap places the character, fusion places it too:
    `coarse` where the play area doesn't (the reads disagree, or two characters
    stand where the minimap puts ours: #529), with why in the detail. A
    consumer that gets an `UNSURE` reading holds until a read places the
    character (`PathingProvider` plans no Path, the rotation keeps its target).
    A long streak of them is reported by movement recovery (#398).

    **A shown minimap that doesn't place the marker holds too** (#502). Its
    position is `COVERED` (too little of the marker drawn): re-showing the
    minimap can't fix that, so the `UNSURE` reading is returned, the cause is
    logged once, and every read tries again. Only once that has lasted
    `UNPLACED_LIMIT` does this raise, for the error handler's last try.
    """

    def __init__(
        self,
        owner: object,
        emit: Emit,
        *,
        fusion: Callable[[], PositionFusion | None],
    ) -> None:
        """
        :param owner: Who reads, in the log lines.
        :param emit: Emits the `position.read` record.
        :param fusion: The map's `PositionFusion`, None when it has none.
        """
        self._owner = owner
        self._emit = emit
        self._fusion = fusion
        #: When the minimap, shown, stopped placing the character's marker.
        self._unplaced_since: float | None = None

    def __call__(
        self, frame: Frame, minimap: Reading[MinimapView]
    ) -> Reading[VirtualPosition]:
        """
        :param minimap: The minimap, read on `frame`.
        :raises ValueError: The minimap gave no position (not shown, not read,
            its canvas not found, or its marker unplaced for `UNPLACED_LIMIT`),
            or the bot has no position fusion (no map, or no frame check), which
            hands over to `MinimapRecovery`.
        """
        fusion = self._fusion()
        if fusion is None:
            raise ValueError("no position fusion: the bot's map isn't known")
        result = fusion.read(frame, minimap)
        self._emit(POSITION_READ, position_read_payload(result))
        position = result.position
        if result.minimap is not None:
            self._unplaced_since = None
        elif _marker_unplaced(minimap):
            return self._hold_unplaced(position)
        elif position.value is None:
            raise ValueError(f"position {position.status.value}: {position.detail}")
        return position

    def _hold_unplaced(
        self, position: Reading[VirtualPosition]
    ) -> Reading[VirtualPosition]:
        """`position`, the minimap shown but its marker unplaced; it raises
        once that has lasted `UNPLACED_LIMIT`."""
        now = time.monotonic()
        if self._unplaced_since is None:
            self._unplaced_since = now
            logger.warning(
                "%s holds: %s. It gives up if this lasts %.0f s.",
                self._owner,
                position.detail,
                UNPLACED_LIMIT,
            )
        elif now - self._unplaced_since >= UNPLACED_LIMIT:
            self._unplaced_since = None
            raise ValueError(
                f"position {position.status.value} for {UNPLACED_LIMIT:.0f} s: "
                f"{position.detail}"
            )
        return position


def _marker_unplaced(minimap: Reading[MinimapView]) -> bool:
    """Whether the minimap is read, shown with its map found, and only the
    character's marker isn't placed (`COVERED`)."""
    view = minimap.value
    return (
        view is not None
        and view.state is MinimapState.EXPANDED
        and view.self_position.status is Status.COVERED
    )


def position_read_payload(fusion: Fusion) -> PositionReadPayload:
    """`position.read`'s payload, from a read of the position."""
    value = fusion.position.value
    camera = fusion.camera
    minimap = fusion.minimap
    return {
        "status": fusion.position.status.value,
        "source": None if value is None else value.source.value,
        "x": None if value is None else round(float(value.x), 1),
        "y": None if value is None else round(float(value.y), 1),
        "minimap_x": None if minimap is None else int(minimap[0]),
        "minimap_y": None if minimap is None else int(minimap[1]),
        "camera_x": None if camera is None else int(camera.x),
        "camera_y": None if camera is None else int(camera.y),
        "found": len(fusion.sightings),
        "near": fusion.near,
        "by_tag": fusion.by_tag,
        "own_elsewhere": fusion.own_elsewhere,
        "detail": fusion.position.detail,
    }
