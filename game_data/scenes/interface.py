"""
The interface: the client's UI drawn over a scene, last, in screen space, so a
model learns that the status bar, the minimap, the quick slots and the chat
are neither mobs nor characters, and still finds a mob half under them.

**Laid out for a client, then scaled to the scene.** The client draws the UI
1:1 at its own size, and above 1366x768 renders the play area smaller and
upscales it (frame sets v2 to v4: 1366x768 for a 1920x1080 client). A scene is
the play area, so the UI is laid out at `Interface.client`'s size, from its
sprites, then scaled down to the scene's: a 1920x1080 client's UI is drawn at
1366/1920 of its sprites' size on a 1366x768 scene. The two sizes must have
the same aspect, within `ASPECT_TOLERANCE`.

**Where each element is.** Every position comes from a sprite (its size, its
origin, a `vector:` node) or from the frame set, measured on frame set v3's 144
frames at 1920x1080 (four maps), with exact template matches and the pixels
that are the same on 90% of them; `toolkit/interface_check.py` measures it
again, and checks a 1920x1080 interface drawn here against those pixels. The
numbers, at 1920x1080 and on a 1366x768 scene, are in
`docs/agents/game-data.md` ("The interface").

- **Status bar.** Its point, which the client draws every part of the bar
  from, is `((width - 808) // 2, height - 73)`: `backgrnd2`, 808x73, centred
  on the client's bottom edge. Matched at every client size of frame set v3,
  from 800x600 to 1920x1200, by `canvas:gaugeLabel`. From it, by their
  origins: `backgrnd2`, `canvas:backgrnd1`, the HP, MP and EXP gauges (drawn
  to a share of their width), `layer:gaugeCover`, `canvas:gaugeLabel`, the
  menu buttons, the chat's target button and log toggle; the level in
  `lvNumber` digits, right-aligned to end one digit right of `posNumberLv`
  (`maple.screen.status_bar`: a two-digit level starts one digit left of it);
  the HP, MP and EXP numbers in `gauge/number` glyphs a pixel apart at their
  `vector:`s; a made-up job and name at `posJob` and `posName`, in
  `BAR_TEXT`. MSCW doesn't draw `chat/canvas:chatedit`: on the frames, the
  bar's own pixels are there.
- **Quick slots.** `layer:3row_background`, its origin at the bar's point plus
  `vector:offset`; three rows of four slots, `QUICK_STEP` apart, each slot's
  top left `QUICK_SLOT` from the panel's, its key label (`key/<name>`)
  `QUICK_KEY` from the slot's, its item count (`UI/Basic.img/ItemNo` digits,
  side by side) `QUICK_COUNT` from it. A slot holds a consumable's icon
  (`Consume` items), a skill's icon, or nothing; every slot has a key.
- **Chat.** Drawn from the bar's point (the target button and the log toggle
  match there). The log is `LOG_ROWS` rows of `ROW_HEIGHT`, the bottom one
  ending `LOG_BOTTOM` below the point, over a backdrop of black at half
  opacity (`maple.screen.chat`: never brighter than 127) from `LOG_LEFT` to
  `SCROLL_X`, `LOG_TOP` to `LOG_END`; its scroll bar (`chat/VScr/enabled`) is
  at `SCROLL_X`. Only its up arrow, `prev0`, matches MSCW's screen: below it
  MSCW draws its own, so the classic track, a short thumb at the bottom and
  `next0` stand in. A row is a megaphone's band (`BANDS`, from
  `maple.screen.chat.MEGAPHONE_BANDS`, drawn opaque in between the colours
  seen) from `BAND_LEFT` to `BAND_RIGHT`, or bare; its text starts
  `TEXT_INDENT` right of the band and `TEXT_DROP` below the row's top, white,
  or yellow for a system line. Lines are made up, never read off a frame.
- **Minimap.** `UI/MiniMap.img/MaxMap`'s nine pieces with the map-name banner,
  its top left at `MINIMAP_AT`, where the maintainer's client has it (the
  player moves it). The map area is the map's own `miniMap/canvas`, as wide as
  it within `MINIMAP_WIDTH` and as tall up to `MINIMAP_HEIGHT` (Henesys's
  431x74 canvas shows 210x74, Ellinia's 171x318 171x112, Damp Forest's 92x158
  130x112). A canvas narrower than the area is centred in it; a larger one is
  a window centred on our feet's canvas pixel, clamped to the canvas (on frame
  set v3, the best-matching window on every Henesys and Ellinia frame sampled,
  to a pixel). The markers: each NPC (`npc`) and each portal of
  type 2 (`portal`), centred on its place, then ours (`user`), by its origin,
  `FEET_ROWS` canvas rows above the feet (`maple.screen.minimap`). The banner
  holds `title`, `BtMin` and `BtMap` (`MINIMAP_BUTTONS`, from the frame's right
  piece), the map's `mapMark` from `Map/MapHelper.img/mark`, its street and
  its name, in `BANNER_TEXT`. A map with no minimap draws none.

Text is drawn in Pillow's bundled font, a stand-in for the client's
(`players`, which does the same for name tags), never as read off a frame.

**Covering.** For a label's `visible`, every pixel the UI draws hides what's
under it, the minimap's translucent map area included, except the chat's
log backdrop, black at half opacity: there only pixels at least `COVER_ALPHA`
opaque (text, bands) hide anything, so a mob behind
the log is still a mob.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Final

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from game_data.archive import Pixels
from game_data.catalogue import Catalogue, MapData
from game_data.render import Images
from game_data.sprites import Sprite, SpriteNotFound, Sprites

from .occluders import Overlay, check_range

ELEMENTS: Final = ("status_bar", "minimap", "quick_slots", "chat")
"""The elements an `Interface` can draw, in the order they're drawn."""

UI_CLIENT: Final = (1920, 1080)
"""The client size the interface is laid out for unless told otherwise: the
maintainer's."""

ASPECT_TOLERANCE: Final = 0.01
COVER_ALPHA: Final = 192
"""The least alpha of a chat pixel that hides the mob under it: its text and
bands do, its half-opaque backdrop doesn't."""

# The status bar. Paths are under `_BAR`.
_BAR: Final = "UI/StatusBar.img"
BAR_TEXT: Final = (49, 57, 62)
"""The job's and name's colour: the most common colour of the name's pixels
on frame set v3 at 1920x1080."""
BAR_BUTTONS: Final = (
    "CashShop",
    "Menu",
    "Shortcut",
    "Mailbox",
    "Equip",
    "Inven",
    "Stat",
    "Skill",
    "Key",
    "QuickSlotD",
)
"""The bar's buttons, each `button:<name>/normal/0`: every one matches the
frames exactly at the bar's point."""

# The quick slots, measured on frame set v3 at 1920x1080 (module docstring).
_QUICK: Final = "UI/QuickSlot.img"
QUICK_ROWS: Final = 3
QUICK_COLUMNS: Final = 4
QUICK_STEP: Final = (35, 34)
QUICK_SLOT: Final = (7, 7)
QUICK_KEY: Final = (2, 2)
QUICK_COUNT: Final = (0, 20)
QUICK_FILL: Final = (0.4, 0.35)
"""The shares of slots holding an item and a skill; the rest are empty."""

# The chat, from the bar's point. `LOG_BOTTOM`, `ROW_HEIGHT`, `BAND_LEFT`,
# `BAND_RIGHT` and `SCROLL_X` are `maple.screen.chat`'s; the rest measured on
# frame set v3 at 1920x1080.
LOG_ROWS: Final = 6
ROW_HEIGHT: Final = 16
LOG_BOTTOM: Final = 3
LOG_LEFT: Final = 4
LOG_TOP: Final = -96
LOG_END: Final = 6
BAND_LEFT: Final = 11
BAND_RIGHT: Final = 552
SCROLL_X: Final = 555
TEXT_INDENT: Final = 2
TEXT_DROP: Final = 3
BACKDROP_ALPHA: Final = 128
THUMB_HEIGHT: Final = 6
"""The scroll bar's thumb, at the bottom as with a full log: rows 996 to 1001
of frame set v3 at 1920x1080 are `thumb0`'s colour."""
CHAT_FONT_SIZE: Final = 12
BANDS: Final = (
    ((221, 172, 0), (238, 189, 17)),
    ((204, 153, 177), (229, 178, 202)),
    ((81, 207, 191), (98, 224, 208)),
    ((142, 162, 179), (175, 195, 214)),
    ((138, 60, 49), (187, 105, 106)),
)
"""Each megaphone band's colour over the darkest and the brightest map seen:
yellow, pink, teal, light blue and red (`maple.screen.chat.MEGAPHONE_BANDS`)."""
LINE_KINDS: Final = (("general", 0.6), ("megaphone", 0.25), ("system", 0.15))
WHITE: Final = (255, 255, 255)
SYSTEM_YELLOW: Final = (255, 255, 0)

# The minimap, measured on frame set v3 at 1920x1080 (module docstring).
_MINIMAP: Final = "UI/MiniMap.img"
MINIMAP_AT: Final = (7, 0)
MINIMAP_WIDTH: Final = (130, 210)
MINIMAP_HEIGHT: Final = 112
MINIMAP_BUTTONS: Final = (("BtMin", -63), ("BtMap", -36))
"""Each banner button and its `x` from the frame's right piece, at `y` 6."""
TITLE_AT: Final = (8, 10)
MARK_AT: Final = (7, 22)
STREET_AT: Final = (51, 30)
NAME_AT: Final = (51, 44)
BANNER_TEXT: Final = (255, 255, 255)
BANNER_FONT_SIZE: Final = 11
BAR_FONT_SIZE: Final = 11
FEET_ROWS: Final = 6
"""`maple.screen.minimap.FEET_ROWS`: our marker's origin is this many canvas
rows above the feet."""
PORTAL_TYPE: Final = 2
"""The portals a minimap marks: those of this type, the ones a player walks
through."""

_WORDS: Final = (
    *("anyone", "selling", "potions", "near", "the", "subway", "lol", "ok"),
    *("cc", "party", "wait", "thanks", "gg", "how", "much", "for", "this"),
    *("nice", "drop", "mesos", "hunting", "quest", "level", "up", "buying"),
    *("trade", "where", "is", "next", "map", "brb", "afk", "need", "help"),
    *("bubbling", "free", "line", "one", "area"),
)
_SYSTEM: Final = (
    "You have gained experience (+{n})",
    "You have gained mesos (+{n})",
    "You have gained an item.",
    "The quest has been updated.",
)
_JOBS: Final = ("Beginner", "Warrior", "Magician", "Bowman", "Thief", "Pirate")


@dataclass(frozen=True, slots=True)
class Interface:
    """
    The UI a scene draws over everything.

    :ivar elements: Which of `ELEMENTS` it draws.
    :ivar client: The client size it's laid out for, `(width, height)`, which
        the scene's size scales down from.
    :ivar chat_lines: The fewest and most made-up lines in the chat's log.
    :raises ValueError: An element is unknown or named twice, there's none,
        the client isn't positive, or `chat_lines` isn't in order within
        `0` to `LOG_ROWS`.
    """

    elements: tuple[str, ...] = ELEMENTS
    client: tuple[int, int] = UI_CLIENT
    chat_lines: tuple[int, int] = (0, LOG_ROWS)

    def __post_init__(self) -> None:
        unknown = [e for e in self.elements if e not in ELEMENTS]
        if unknown:
            raise ValueError(
                f"no interface element {unknown[0]!r}; they are {', '.join(ELEMENTS)}"
            )
        if not self.elements or len(set(self.elements)) != len(self.elements):
            raise ValueError(
                f"the interface needs its elements once each, not {self.elements}"
            )
        if len(self.client) != 2 or min(self.client) < 1:
            raise ValueError(
                f"the interface's client must be positive, not {self.client}"
            )
        check_range("the interface's chat_lines", self.chat_lines)
        if self.chat_lines[1] > LOG_ROWS:
            raise ValueError(
                f"the chat shows at most {LOG_ROWS} lines, not {self.chat_lines}"
            )


@dataclass(slots=True)
class InterfaceSprites:
    """
    What a map's interface is drawn from, read once.

    :ivar canvases: Each UI canvas, by path.
    :ivar vectors: Each `vector:` node, by path.
    :ivar keys: The quick slots' key label names.
    :ivar items: The `Consume` items' icons, each `(image, origin)`.
    :ivar skills: Every skill's ID, whose icon is looked up when drawn.
    :ivar minimap: The map's `miniMap/canvas`, or `None` when it has none.
    :ivar mark: The map's `mapMark` icon, or `None`.
    :ivar markers: Each NPC's and portal's marker, `(kind, x, y)` in virtual
        coordinates.
    """

    canvases: dict[str, Sprite]
    vectors: dict[str, tuple[int, int]]
    keys: list[str]
    items: list[tuple[str, tuple[int, int]]]
    skills: list[int]
    data: MapData
    minimap: Sprite | None
    mark: Sprite | None
    markers: list[tuple[str, int, int]]
    images: Images
    catalogue: Catalogue
    skill_icons: dict[int, str | None] = field(default_factory=dict[int, str | None])

    @classmethod
    def read(cls, cat: Catalogue, data: MapData, images: Images) -> InterfaceSprites:
        """
        :raises ValueError: The store lacks a UI sprite the interface draws,
            naming it.
        """
        with Sprites.open(cat.build, cat.store.root) as sprites:
            canvases: dict[str, Sprite] = {}
            vectors: dict[str, tuple[int, int]] = {}
            try:
                for path in _canvas_paths():
                    canvases[path] = sprites.canvas(path)
                for path in _vector_paths():
                    vectors[path] = sprites.vector(path)
                keys = [
                    name
                    for name in sprites.children(f"{_QUICK}/key")
                    if name not in ("origin", "z")
                ]
                for key in keys:
                    path = f"{_QUICK}/key/{key}"
                    canvases[path] = sprites.canvas(path)
            except SpriteNotFound as error:
                raise ValueError(f"the store lacks a UI sprite: {error}") from error
            image = f"Map/Map/Map{data.id // 100_000_000}/{data.id:09d}.img"
            minimap = _optional(sprites, f"{image}/miniMap/canvas")
            mark = None
            try:
                name = sprites.text(f"{image}/info/mapMark")
            except SpriteNotFound:
                name = None
            if name:
                mark = _optional(sprites, f"Map/MapHelper.img/mark/{name}")
        items = [
            (icon.image, (icon.origin_x, icon.origin_y))
            for icon in cat.item_icons()
            if icon.category == "Consume" and icon.image is not None
        ]
        markers = [("npc", s.x, s.cy) for s in data.spawns if s.kind == "npc"]
        markers += [("portal", p.x, p.y) for p in data.portals if p.type == PORTAL_TYPE]
        return cls(
            canvases,
            vectors,
            keys,
            items,
            cat.ids("skill"),
            data,
            minimap if data.minimap is not None else None,
            mark,
            markers,
            images,
            cat,
        )

    def canvas(self, path: str) -> Sprite:
        return self.canvases[path]

    def skill_icon(self, skill: int) -> str | None:
        """The skill's icon's image, looked up once."""
        if skill not in self.skill_icons:
            self.skill_icons[skill] = self.catalogue.skill(skill).icon
        return self.skill_icons[skill]


def _optional(sprites: Sprites, path: str) -> Sprite | None:
    try:
        return sprites.canvas(path)
    except SpriteNotFound:
        return None


def _canvas_paths() -> list[str]:
    bar = [
        f"{_BAR}/backgrnd2",
        f"{_BAR}/canvas:backgrnd1",
        f"{_BAR}/gauge/layer:gaugeHp",
        f"{_BAR}/gauge/layer:gaugeMp",
        f"{_BAR}/gauge/layer:gaugeExp",
        f"{_BAR}/layer:gaugeCover",
        f"{_BAR}/canvas:gaugeLabel",
        *(f"{_BAR}/button:{name}/normal/0" for name in BAR_BUTTONS),
        f"{_BAR}/chat/button:ChatTargetSelect/normal/0",
        f"{_BAR}/button:ChatLogMin/normal/0",
        *(f"{_BAR}/lvNumber/{d}" for d in range(10)),
        *(f"{_BAR}/gauge/number/{g}" for g in _GLYPHS.values()),
    ]
    scroll = [f"{_BAR}/chat/VScr/enabled/{p}" for p in _SCROLL_PARTS]
    minimap = [
        f"{_MINIMAP}/MaxMap/{piece}"
        for piece in ("nw", "n", "ne", "w", "c", "e", "sw", "s", "se")
    ]
    minimap += [f"{_MINIMAP}/title"]
    minimap += [f"{_MINIMAP}/{name}/normal/0" for name, _ in MINIMAP_BUTTONS]
    minimap += [f"Map/MapHelper.img/minimap/{k}" for k in ("user", "npc", "portal")]
    quick = [f"{_QUICK}/layer:3row_background"]
    quick += [f"UI/Basic.img/ItemNo/{d}" for d in range(10)]
    return bar + scroll + minimap + quick


def _vector_paths() -> list[str]:
    return [
        f"{_BAR}/vector:posNumberLv",
        f"{_BAR}/vector:posJob",
        f"{_BAR}/vector:posName",
        f"{_BAR}/gauge/vector:posNumberHp",
        f"{_BAR}/gauge/vector:posNumberMp",
        f"{_BAR}/gauge/vector:posNumberExp",
        f"{_QUICK}/vector:offset",
    ]


_GLYPHS: Final = {
    **{str(d): str(d) for d in range(10)},
    "[": "[",
    "]": "]",
    "/": "slash",
    "%": "%",
    ".": ".",
    ",": ",",
}
"""A gauge number's characters -> their `gauge/number` glyph."""

_SCROLL_PARTS: Final = ("prev0", "next0", "base", "thumb0", "thumb1", "thumb2")


def bar_point(client: tuple[int, int], sprites: InterfaceSprites) -> tuple[int, int]:
    """The status bar's point on a client of that size: `backgrnd2` centred on
    its bottom edge."""
    back = sprites.canvas(f"{_BAR}/backgrnd2").rgba
    return (client[0] - back.shape[1]) // 2, client[1] - back.shape[0]


def draw_interface(
    sprites: InterfaceSprites,
    interface: Interface,
    feet: tuple[int, int],
    rng: np.random.Generator,
) -> tuple[Pixels, dict[str, tuple[int, int, int, int]]]:
    """
    The interface at its client's size, as RGBA over transparent pixels, and
    the region `(x0, y0, x1, y1)` of each element drawn, in `ELEMENTS`' order.

    :param feet: The followed character's feet, in virtual coordinates, where
        the minimap marks us.
    """
    width, height = interface.client
    layer = np.zeros((height, width, 4), dtype=np.uint8)
    regions: dict[str, tuple[int, int, int, int]] = {}
    for element in ELEMENTS:
        if element not in interface.elements:
            continue
        if element == "status_bar":
            region = _status_bar(layer, sprites, rng)
        elif element == "minimap":
            region = _minimap(layer, sprites, feet)
        elif element == "quick_slots":
            region = _quick_slots(layer, sprites, rng)
        else:
            region = _chat(layer, sprites, interface.chat_lines, rng)
        if region is not None:
            regions[element] = region
    return layer, regions


def interface_overlays(
    sprites: InterfaceSprites,
    interface: Interface,
    feet: tuple[int, int],
    size: tuple[int, int],
    rng: np.random.Generator,
) -> list[Overlay]:
    """
    The interface scaled from its client's size to a scene of `size`, one
    overlay per element drawn. Each hides what's under it wherever it's drawn
    at all, but the chat's only where it's at least `COVER_ALPHA` opaque.

    :raises ValueError: `size` isn't the client's aspect, or is larger.
    """
    width, height = interface.client
    scale_x, scale_y = size[0] / width, size[1] / height
    if abs(scale_x / scale_y - 1) > ASPECT_TOLERANCE or max(scale_x, scale_y) > 1:
        raise ValueError(
            f"a {size[0]}x{size[1]} scene can't show the UI of a {width}x{height} "
            "client: the scene is the client's play area, as large or smaller, "
            "of the same aspect"
        )
    layer, regions = draw_interface(sprites, interface, feet, rng)
    overlays: list[Overlay] = []
    for element, (x0, y0, x1, y1) in regions.items():
        left, top = max(int(x0 * scale_x) - 1, 0), max(int(y0 * scale_y) - 1, 0)
        right = min(int(np.ceil(x1 * scale_x)) + 1, size[0])
        bottom = min(int(np.ceil(y1 * scale_y)) + 1, size[1])
        if left >= right or top >= bottom:
            continue
        # The client pixels the scene's box shows, to half a client pixel.
        crop = layer[
            round(top / scale_y) : min(round(bottom / scale_y), height),
            round(left / scale_x) : min(round(right / scale_x), width),
        ]
        pixels = _scaled(crop, (right - left, bottom - top))
        pixels.flags.writeable = False
        cover = COVER_ALPHA if element == "chat" else 1
        overlays.append(Overlay(pixels, left, top, cover))
    return overlays


def _scaled(layer: Pixels, size: tuple[int, int]) -> Pixels:
    """RGBA scaled to `size` by area, its colours premultiplied meanwhile, so
    transparent pixels don't darken the edges."""
    if (layer.shape[1], layer.shape[0]) == size:
        return layer
    alpha = np.ascontiguousarray(layer[..., 3])
    premultiplied = layer.copy()
    premultiplied[..., :3] = cv2.multiply(
        np.ascontiguousarray(layer[..., :3]),
        cv2.merge([alpha, alpha, alpha]),
        scale=1 / 255,
    )
    small: Pixels = np.asarray(
        cv2.resize(premultiplied, size, interpolation=cv2.INTER_AREA), dtype=np.uint8
    )
    out_alpha = small[..., 3:].astype(np.float32)
    colour = small[..., :3].astype(np.float32) * 255 / np.maximum(out_alpha, 1)
    small[..., :3] = np.clip(np.rint(colour), 0, 255).astype(np.uint8)
    return small


# --- drawing -----------------------------------------------------------------


def _blend(layer: Pixels, pixels: Pixels, left: int, top: int) -> None:
    """Lays RGBA `pixels` over the RGBA `layer` ("over"), top left at
    `(left, top)`, clipped to it."""
    height, width = pixels.shape[:2]
    x0, y0 = max(left, 0), max(top, 0)
    x1, y1 = min(left + width, layer.shape[1]), min(top + height, layer.shape[0])
    if x0 >= x1 or y0 >= y1:
        return
    source = pixels[y0 - top : y1 - top, x0 - left : x1 - left].astype(np.float32)
    target = layer[y0:y1, x0:x1].astype(np.float32)
    a_src = source[..., 3:] / 255
    a_dst = target[..., 3:] / 255
    a_out = a_src + a_dst * (1 - a_src)
    colour = source[..., :3] * a_src + target[..., :3] * a_dst * (1 - a_src)
    colour = np.where(a_out > 0, colour / np.maximum(a_out, 1e-6), 0)
    out = np.concatenate([colour, a_out * 255], axis=2)
    layer[y0:y1, x0:x1] = np.clip(np.rint(out), 0, 255).astype(np.uint8)


def _put(layer: Pixels, sprite: Sprite, x: int, y: int) -> None:
    """Draws `sprite` with its origin at `(x, y)`."""
    _blend(layer, sprite.rgba, x - sprite.origin[0], y - sprite.origin[1])


def _stretched(sprite: Sprite, width: int, height: int) -> Pixels:
    """The sprite tiled to `width` by `height` (an edge piece stretched)."""
    rows = -(-height // sprite.rgba.shape[0])
    columns = -(-width // sprite.rgba.shape[1])
    return np.tile(sprite.rgba, (rows, columns, 1))[:height, :width]


def _box(width: int, height: int, colour: Sequence[int], alpha: int) -> Pixels:
    box = np.zeros((height, width, 4), dtype=np.uint8)
    box[..., :3] = colour
    box[..., 3] = alpha
    return box


def _font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    return ImageFont.load_default(size=size)


def _text(
    text: str,
    size: int,
    colour: Sequence[int],
    *,
    smooth: bool = True,
) -> Pixels:
    """`text` in Pillow's font at `size`, `colour`, on transparent pixels, its
    top the font's top."""
    font = _font(size)
    left, _, right, bottom = (round(v) for v in font.getbbox(text))
    mask = Image.new("L", (max(right - left, 1), max(bottom, 1)), 0)
    draw = ImageDraw.Draw(mask)
    if not smooth:
        draw.fontmode = "1"
    draw.text((-left, 0), text, font=font, fill=255)
    alpha = np.asarray(mask, dtype=np.uint8)
    pixels = np.zeros((*alpha.shape, 4), dtype=np.uint8)
    pixels[..., :3] = colour
    pixels[..., 3] = alpha
    return pixels


def _glyphs(
    layer: Pixels,
    sprites: InterfaceSprites,
    text: str,
    x: int,
    y: int,
    spacing: int,
) -> None:
    """A gauge number's `text` in `gauge/number` glyphs from `(x, y)`."""
    for char in text:
        glyph = sprites.canvas(f"{_BAR}/gauge/number/{_GLYPHS[char]}")
        _put(layer, glyph, x, y)
        x += glyph.rgba.shape[1] + spacing


def _sprite_region(sprite: Sprite, x: int, y: int) -> tuple[int, int, int, int]:
    left, top = x - sprite.origin[0], y - sprite.origin[1]
    return left, top, left + sprite.rgba.shape[1], top + sprite.rgba.shape[0]


def _union(*regions: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    return (
        min(r[0] for r in regions),
        min(r[1] for r in regions),
        max(r[2] for r in regions),
        max(r[3] for r in regions),
    )


def _status_bar(
    layer: Pixels, sprites: InterfaceSprites, rng: np.random.Generator
) -> tuple[int, int, int, int]:
    client = (layer.shape[1], layer.shape[0])
    x, y = bar_point(client, sprites)
    canvas = sprites.canvas
    vector = sprites.vectors
    regions = [_sprite_region(canvas(f"{_BAR}/backgrnd2"), x, y)]
    for path in (f"{_BAR}/backgrnd2", f"{_BAR}/canvas:backgrnd1"):
        _put(layer, canvas(path), x, y)
    for gauge in ("Hp", "Mp", "Exp"):
        sprite = canvas(f"{_BAR}/gauge/layer:gauge{gauge}")
        low = 0.0 if gauge == "Exp" else 0.15
        shown = round(sprite.rgba.shape[1] * float(rng.uniform(low, 1.0)))
        if shown:
            _blend(
                layer,
                sprite.rgba[:, :shown],
                x - sprite.origin[0],
                y - sprite.origin[1],
            )
    for path in (f"{_BAR}/layer:gaugeCover", f"{_BAR}/canvas:gaugeLabel"):
        _put(layer, canvas(path), x, y)
    for name in BAR_BUTTONS:
        _put(layer, canvas(f"{_BAR}/button:{name}/normal/0"), x, y)
    for path in (
        f"{_BAR}/chat/button:ChatTargetSelect/normal/0",
        f"{_BAR}/button:ChatLogMin/normal/0",
    ):
        _put(layer, canvas(path), x, y)
    level = str(int(rng.integers(8, 120)))
    digit_width = canvas(f"{_BAR}/lvNumber/0").rgba.shape[1]
    level_x, level_y = vector[f"{_BAR}/vector:posNumberLv"]
    start = x + level_x + digit_width * (1 - len(level))
    for n, digit in enumerate(level):
        _put(
            layer,
            canvas(f"{_BAR}/lvNumber/{digit}"),
            start + n * digit_width,
            y + level_y,
        )
    for gauge, top in (("Hp", 9999), ("Mp", 9999)):
        most = int(rng.integers(50, top))
        now = int(rng.integers(1, most + 1))
        at_x, at_y = vector[f"{_BAR}/gauge/vector:posNumber{gauge}"]
        _glyphs(layer, sprites, f"[{now}/{most}]", x + at_x, y + at_y, 1)
    exp = int(rng.integers(0, 10_000_000))
    share = float(rng.uniform(0, 100))
    at_x, at_y = vector[f"{_BAR}/gauge/vector:posNumberExp"]
    _glyphs(layer, sprites, f"{exp:,}[{share:.2f}%]", x + at_x, y + at_y, 1)
    job = _JOBS[int(rng.integers(len(_JOBS)))]
    name = _made_up_name(rng)
    for text, path in ((job, "posJob"), (name, "posName")):
        at_x, at_y = vector[f"{_BAR}/vector:{path}"]
        _blend(layer, _text(text, BAR_FONT_SIZE, BAR_TEXT), x + at_x, y + at_y - 3)
    return _union(*regions)


def _quick_slots(
    layer: Pixels, sprites: InterfaceSprites, rng: np.random.Generator
) -> tuple[int, int, int, int]:
    client = (layer.shape[1], layer.shape[0])
    x, y = bar_point(client, sprites)
    offset_x, offset_y = sprites.vectors[f"{_QUICK}/vector:offset"]
    panel = sprites.canvas(f"{_QUICK}/layer:3row_background")
    _put(layer, panel, x + offset_x, y + offset_y)
    left, top, _, _ = region = _sprite_region(panel, x + offset_x, y + offset_y)
    cells = QUICK_ROWS * QUICK_COLUMNS
    keys = rng.choice(
        len(sprites.keys), size=min(cells, len(sprites.keys)), replace=False
    )
    item_share, skill_share = QUICK_FILL
    for n in range(cells):
        row, column = divmod(n, QUICK_COLUMNS)
        slot_x = left + QUICK_SLOT[0] + QUICK_STEP[0] * column
        slot_y = top + QUICK_SLOT[1] + QUICK_STEP[1] * row
        draw = float(rng.uniform())
        if draw < item_share and sprites.items:
            image, (origin_x, origin_y) = sprites.items[
                int(rng.integers(len(sprites.items)))
            ]
            icon = sprites.images.get(image)
            _blend(layer, icon, slot_x - origin_x, slot_y + 32 - origin_y)
            count = str(int(rng.integers(1, 1000)))
            count_x = slot_x + QUICK_COUNT[0]
            for digit in count:
                glyph = sprites.canvas(f"UI/Basic.img/ItemNo/{digit}")
                _put(layer, glyph, count_x, slot_y + QUICK_COUNT[1])
                count_x += glyph.rgba.shape[1]
        elif draw < item_share + skill_share and sprites.skills:
            skill = sprites.skills[int(rng.integers(len(sprites.skills)))]
            image = sprites.skill_icon(skill)
            if image is not None:
                _blend(layer, sprites.images.get(image), slot_x, slot_y)
        if n < len(keys):
            label = sprites.canvas(f"{_QUICK}/key/{sprites.keys[int(keys[n])]}")
            _put(layer, label, slot_x + QUICK_KEY[0], slot_y + QUICK_KEY[1])
    return region


def _chat(
    layer: Pixels,
    sprites: InterfaceSprites,
    lines: tuple[int, int],
    rng: np.random.Generator,
) -> tuple[int, int, int, int]:
    client = (layer.shape[1], layer.shape[0])
    x, y = bar_point(client, sprites)
    left, top = x + LOG_LEFT, y + LOG_TOP
    right, bottom = x + SCROLL_X, y + LOG_END
    _blend(
        layer, _box(right - left, bottom - top, (0, 0, 0), BACKDROP_ALPHA), left, top
    )
    count = int(rng.integers(lines[0], lines[1] + 1))
    kinds = [kind for kind, _ in LINE_KINDS]
    weights = np.array([weight for _, weight in LINE_KINDS])
    for n in range(count):
        row_top = y + LOG_BOTTOM - ROW_HEIGHT * (n + 1)
        kind = kinds[int(rng.choice(len(kinds), p=weights / weights.sum()))]
        colour = SYSTEM_YELLOW if kind == "system" else WHITE
        if kind == "megaphone":
            dark, bright = BANDS[int(rng.integers(len(BANDS)))]
            share = float(rng.uniform())
            band = [
                round(d + (b - d) * share) for d, b in zip(dark, bright, strict=True)
            ]
            _blend(
                layer,
                _box(BAND_RIGHT - BAND_LEFT, ROW_HEIGHT, band, 255),
                x + BAND_LEFT,
                row_top,
            )
        text = _made_up_line(kind, rng)
        _blend(
            layer,
            _text(text, CHAT_FONT_SIZE, colour, smooth=False)[
                :, : BAND_RIGHT - BAND_LEFT - 2 * TEXT_INDENT
            ],
            x + BAND_LEFT + TEXT_INDENT,
            row_top + TEXT_DROP,
        )
    scroll = f"{_BAR}/chat/VScr/enabled"
    prev, after = sprites.canvas(f"{scroll}/prev0"), sprites.canvas(f"{scroll}/next0")
    scroll_x = x + SCROLL_X
    after_y = y + LOG_BOTTOM + 1 - after.rgba.shape[0]
    track_top = top + prev.rgba.shape[0]
    base = sprites.canvas(f"{scroll}/base")
    _blend(
        layer,
        _stretched(base, base.rgba.shape[1], after_y - track_top),
        scroll_x,
        track_top,
    )
    thumb_top = after_y - THUMB_HEIGHT
    thumb = _stretched(
        sprites.canvas(f"{scroll}/thumb1"), base.rgba.shape[1], THUMB_HEIGHT
    )
    _blend(layer, thumb, scroll_x, thumb_top)
    _put(layer, sprites.canvas(f"{scroll}/thumb0"), scroll_x, thumb_top)
    _put(layer, sprites.canvas(f"{scroll}/thumb2"), scroll_x, after_y - 1)
    _put(layer, prev, scroll_x, top)
    _put(layer, after, scroll_x, after_y)
    return left, top, scroll_x + prev.rgba.shape[1], bottom


def _minimap(
    layer: Pixels, sprites: InterfaceSprites, feet: tuple[int, int]
) -> tuple[int, int, int, int] | None:
    transform = sprites.data.minimap
    canvas = sprites.minimap
    if transform is None or canvas is None:
        return None
    frame = {
        piece: sprites.canvas(f"{_MINIMAP}/MaxMap/{piece}")
        for piece in ("nw", "n", "ne", "w", "c", "e", "sw", "s", "se")
    }
    canvas_h, canvas_w = canvas.rgba.shape[:2]
    area_w = min(max(canvas_w, MINIMAP_WIDTH[0]), MINIMAP_WIDTH[1])
    area_h = min(canvas_h, MINIMAP_HEIGHT)
    left, top = MINIMAP_AT
    nw_w, nw_h = frame["nw"].rgba.shape[1], frame["nw"].rgba.shape[0]
    area_x, area_y = left + nw_w, top + nw_h
    right_x = area_x + area_w
    bottom_y = area_y + area_h
    _blend(layer, frame["nw"].rgba, left, top)
    _blend(layer, _stretched(frame["n"], area_w, nw_h), area_x, top)
    _blend(layer, frame["ne"].rgba, right_x, top)
    _blend(
        layer, _stretched(frame["w"], frame["w"].rgba.shape[1], area_h), left, area_y
    )
    _blend(layer, _stretched(frame["c"], area_w, area_h), area_x, area_y)
    _blend(
        layer, _stretched(frame["e"], frame["e"].rgba.shape[1], area_h), right_x, area_y
    )
    _blend(layer, frame["sw"].rgba, left, bottom_y)
    s_h = frame["s"].rgba.shape[0]
    _blend(layer, _stretched(frame["s"], area_w, s_h), area_x, bottom_y)
    _blend(layer, frame["se"].rgba, right_x, bottom_y)

    scale = 2**transform.mag
    marker_x = (feet[0] + transform.center_x) // scale
    marker_y = (feet[1] + transform.center_y) // scale - FEET_ROWS
    shift_x = _window(canvas_w, area_w, marker_x)
    shift_y = _window(canvas_h, area_h, marker_y + FEET_ROWS)
    area = np.zeros((area_h, area_w, 4), dtype=np.uint8)
    _blend(area, canvas.rgba, -shift_x, -shift_y)
    for kind, virtual_x, virtual_y in sprites.markers:
        marker = sprites.canvas(f"Map/MapHelper.img/minimap/{kind}")
        at_x = (virtual_x + transform.center_x) // scale - shift_x
        at_y = (virtual_y + transform.center_y) // scale - shift_y
        h, w = marker.rgba.shape[:2]
        _blend(area, marker.rgba, at_x - w // 2, at_y - h // 2)
    _put(
        area,
        sprites.canvas("Map/MapHelper.img/minimap/user"),
        marker_x - shift_x,
        marker_y - shift_y,
    )
    _blend(layer, area, area_x, area_y)

    _put(
        layer,
        sprites.canvas(f"{_MINIMAP}/title"),
        left + TITLE_AT[0],
        top + TITLE_AT[1],
    )
    for name, from_right in MINIMAP_BUTTONS:
        _put(
            layer,
            sprites.canvas(f"{_MINIMAP}/{name}/normal/0"),
            right_x + from_right,
            top + 6,
        )
    if sprites.mark is not None:
        _blend(layer, sprites.mark.rgba, left + MARK_AT[0], top + MARK_AT[1])
    data = sprites.data
    for text, (at_x, at_y) in ((data.street, STREET_AT), (data.name, NAME_AT)):
        if text:
            pixels = _text(text, BANNER_FONT_SIZE, BANNER_TEXT)
            room = right_x - (left + at_x)
            _blend(layer, pixels[:, :room], left + at_x, top + at_y)
    se = frame["se"].rgba
    return left, top, right_x + se.shape[1], bottom_y + se.shape[0]


def _window(canvas: int, area: int, feet: int) -> int:
    """
    How far into the canvas the map area starts on one axis: a narrower canvas
    centred (negative), a larger one centred on the feet and clamped.
    """
    if canvas <= area:
        return -((area - canvas) // 2)
    return min(max(feet - area // 2, 0), canvas - area)


def _made_up_name(rng: np.random.Generator) -> str:
    letters = "abcdefghijklmnopqrstuvwxyz"
    length = int(rng.integers(4, 11))
    name = "".join(letters[int(rng.integers(26))] for _ in range(length))
    return name.capitalize()


def _made_up_line(kind: str, rng: np.random.Generator) -> str:
    if kind == "system":
        template = _SYSTEM[int(rng.integers(len(_SYSTEM)))]
        return template.format(n=int(rng.integers(1, 5000)))
    words = " ".join(
        _WORDS[int(rng.integers(len(_WORDS)))] for _ in range(int(rng.integers(2, 12)))
    )
    return f"{_made_up_name(rng)} : {words}"
