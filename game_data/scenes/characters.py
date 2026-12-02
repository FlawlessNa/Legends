"""
Characters in a scene (#678): other players, labelled `Character`, and ours,
`MyCharacter`, each composed by the `Wardrobe` (#672).

**Players** (`Players`): a count drawn in `count`, each an outfit, pose,
frame and facing from `Wardrobe.draw`. A `climbing` share of them hang on a
rope or ladder in view, when the view has one, in its `ladder` or `rope`
pose, their feet anywhere between its ends in view. The others stand on a
foothold in view: one drawn by the columns it has in view, `x` uniform among
them, `y` its height there, in any pose but climbing. Each has a made-up name
(`NAME_LENGTH` letters and digits, a letter first) in a tag: plain, or for a
`styled` share one of `UI/NameTag.img`'s styles, drawn uniformly.

**Ours** (`Own`): a fixed outfit, name and tag, in a `share` of the scenes.
It stands where the camera's character is (`compose.scene_camera`), since the
client's camera follows ours; without one (a map without spots), on a
foothold in view as a player would. Its pose is one of its outfit's, never
climbing, its frame and facing uniform.

**Labels** are a character's box, its tag excluded (`Player.box`). They are
floored by `visible` like a mob's, and the tag covers what is behind it.

Every draw comes from the `rng`, so the same arguments and seed give the same
characters.
"""

import logging
import string
from dataclasses import dataclass
from typing import Final

import numpy as np

from game_data.catalogue import Foothold, MapData, Rope
from game_data.render import Camera

from .ground import height
from .occluders import check_range
from .players import MissingFrame, Outfit, PartError, Player, Wardrobe

CHARACTER: Final = "Character"
"""The class of every character but ours."""

MY_CHARACTER: Final = "MyCharacter"
"""Our character's class."""

PLAYERS: Final = (4, 12)
"""
The fewest and most players in a scene, ours not counted. More than a map
usually holds, on purpose: players vary far more than mobs do, and a model
sees more of them this way.
"""

STYLED: Final = 0.2
"""The share of players whose tag is one of `UI/NameTag.img`'s styles."""

CLIMBING: Final = 0.15
"""The share of players on a rope or ladder, when the view has one."""

OWN_SHARE: Final = 0.8
"""The share of scenes our character is in."""

NAME_LENGTH: Final = (4, 12)
"""The shortest and longest made-up name."""

TRIES: Final = 20
"""How many places or poses are drawn for a character before giving it up."""

_CLIMBS: Final = frozenset({"ladder", "rope"})
_NAME_FIRST: Final = string.ascii_letters
_NAME_REST: Final = string.ascii_letters + string.digits

_log = logging.getLogger(__name__)


def _share(name: str, value: float) -> None:
    if not 0 <= value <= 1:
        raise ValueError(f"{name} is a share, from 0 to 1, not {value}")


@dataclass(frozen=True, slots=True)
class Players:
    """
    The players a scene draws, ours aside.

    :ivar count: The fewest and most of them.
    :ivar styled: The share whose name tag is a decorative style.
    :ivar climbing: The share on a rope or ladder, when the view has one.
    """

    count: tuple[int, int] = PLAYERS
    styled: float = STYLED
    climbing: float = CLIMBING

    def __post_init__(self) -> None:
        check_range("count", self.count)
        _share("styled", self.styled)
        _share("climbing", self.climbing)


@dataclass(frozen=True, slots=True)
class Own:
    """
    Our character.

    :ivar tag: `None` for the plain tag, or a style of `UI/NameTag.img`.
    :ivar share: The share of scenes it is in.
    """

    outfit: Outfit
    name: str
    tag: int | None = None
    share: float = OWN_SHARE

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("our character needs a name")
        _share("share", self.share)


@dataclass(frozen=True, slots=True)
class Character:
    """
    A character to draw: its composed `player`, its feet at view pixel
    `(x, y)`, and its class.
    """

    player: Player
    x: int
    y: int
    cls: str

    @property
    def left(self) -> int:
        return self.x - self.player.origin[0]

    @property
    def top(self) -> int:
        return self.y - self.player.origin[1]


def players(
    wardrobe: Wardrobe,
    data: MapData,
    camera: Camera,
    settings: Players,
    rng: np.random.Generator,
) -> list[Character]:
    """The scene's players, ours aside, as the module says."""
    count = int(rng.integers(settings.count[0], settings.count[1] + 1))
    ropes = _ropes(data, camera)
    grounds = _grounds(data, camera)
    styles = _styles(wardrobe)
    found: list[Character] = []
    for _ in range(count):
        name = _name(rng)
        tag = None
        if styles and rng.random() < settings.styled:
            tag = styles[int(rng.integers(len(styles)))]
        if ropes and rng.random() < settings.climbing:
            rope = ropes[int(rng.integers(len(ropes)))]
            top, bottom = _rope_rows(rope, camera)
            feet: tuple[int, int] | None = (rope.x, int(rng.integers(top, bottom + 1)))
            climb = "ladder" if rope.ladder else "rope"
            player = _compose(wardrobe, rng, name, tag, climb)
        else:
            feet = _ground_point(grounds, camera, rng)
            player = _compose(wardrobe, rng, name, tag, None)
        if feet is None or player is None:
            continue
        found.append(
            Character(player, feet[0] - camera.left, feet[1] - camera.top, CHARACTER)
        )
    return found


def own(
    wardrobe: Wardrobe,
    data: MapData,
    camera: Camera,
    settings: Own,
    feet: tuple[int, int] | None,
    rng: np.random.Generator,
) -> Character | None:
    """
    Our character at `feet` (virtual px), or on a foothold in view when
    `None`; `None` when the scene is one of those without it.

    :raises LookupError: None of its outfit's poses composes.
    """
    if rng.random() >= settings.share:
        return None
    if feet is None:
        feet = _ground_point(_grounds(data, camera), camera, rng)
        if feet is None:
            return None
    outfit = settings.outfit
    poses = [pose for pose in outfit.poses() if pose not in _CLIMBS]
    for _ in range(TRIES):
        action = poses[int(rng.integers(len(poses)))]
        frame = int(rng.integers(wardrobe.frames(outfit, action)))
        flip = bool(rng.random() < 0.5)
        try:
            player = wardrobe.compose(
                outfit, action, frame, name=settings.name, tag=settings.tag, flip=flip
            )
        except MissingFrame, PartError:
            continue
        return Character(
            player, feet[0] - camera.left, feet[1] - camera.top, MY_CHARACTER
        )
    raise LookupError(f"our character's outfit composes in none of {poses}")


def _compose(
    wardrobe: Wardrobe,
    rng: np.random.Generator,
    name: str,
    tag: int | None,
    climb: str | None,
) -> Player | None:
    """
    A drawn player in the `climb` pose, or in a pose that isn't climbing when
    `None`; `None` when `TRIES` draws all fail.
    """
    for _ in range(TRIES):
        look = wardrobe.draw(rng)
        outfit, action, frame = look.outfit, look.action, look.frame
        if climb is not None:
            action = climb
        elif action in _CLIMBS:
            poses = [pose for pose in outfit.poses() if pose not in _CLIMBS]
            action = poses[int(rng.integers(len(poses)))]
        if action != look.action:
            try:
                frame = int(rng.integers(wardrobe.frames(outfit, action)))
            except LookupError:
                continue
        try:
            return wardrobe.compose(
                outfit, action, frame, name=name, tag=tag, flip=look.flip
            )
        except MissingFrame, PartError, LookupError:
            continue
    _log.warning("no player composed in %s draws; one fewer drawn", TRIES)
    return None


def _grounds(data: MapData, camera: Camera) -> list[tuple[Foothold, int, int]]:
    """
    The map's own footholds, walls aside, with the columns `[left, right]`
    each has in the view.
    """
    right = camera.left + camera.width - 1
    found: list[tuple[Foothold, int, int]] = []
    for foothold in data.footholds:
        if foothold.source != "map" or foothold.x1 == foothold.x2:
            continue
        low, high = sorted((foothold.x1, foothold.x2))
        low, high = max(low, camera.left), min(high, right)
        if low <= high:
            found.append((foothold, low, high))
    return found


def _ground_point(
    grounds: list[tuple[Foothold, int, int]],
    camera: Camera,
    rng: np.random.Generator,
) -> tuple[int, int] | None:
    """
    Feet on a foothold in view, drawn by columns in view, at a height in the
    view; `None` when `TRIES` draws find none.
    """
    if not grounds:
        return None
    widths = np.array([high - low + 1 for _, low, high in grounds], dtype=float)
    for _ in range(TRIES):
        foothold, low, high = grounds[
            int(rng.choice(len(grounds), p=widths / widths.sum()))
        ]
        x = int(rng.integers(low, high + 1))
        y = height(foothold, x)
        if camera.top <= y < camera.top + camera.height:
            return x, y
    return None


def _ropes(data: MapData, camera: Camera) -> list[Rope]:
    """The ropes and ladders with part of them in the view."""
    right = camera.left + camera.width - 1
    bottom = camera.top + camera.height - 1
    return [
        rope
        for rope in data.ropes
        if camera.left <= rope.x <= right
        and min(rope.y1, rope.y2) <= bottom
        and max(rope.y1, rope.y2) >= camera.top
    ]


def _rope_rows(rope: Rope, camera: Camera) -> tuple[int, int]:
    """The rows of the rope in the view, top first."""
    top, bottom = sorted((rope.y1, rope.y2))
    return max(top, camera.top), min(bottom, camera.top + camera.height - 1)


def _styles(wardrobe: Wardrobe) -> list[int]:
    """The decorative name tag styles the extract has, by number."""
    try:
        tree = wardrobe.tree("UI/NameTag.img")
    except LookupError:
        return []
    return sorted(int(name) for name, _ in tree.children() if name.isdigit())


def _name(rng: np.random.Generator) -> str:
    """A made-up name: a letter, then letters and digits."""
    length = int(rng.integers(NAME_LENGTH[0], NAME_LENGTH[1] + 1))
    first = _NAME_FIRST[int(rng.integers(len(_NAME_FIRST)))]
    rest = "".join(
        _NAME_REST[int(rng.integers(len(_NAME_REST)))] for _ in range(length - 1)
    )
    return first + rest
