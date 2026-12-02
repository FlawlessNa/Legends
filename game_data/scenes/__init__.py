"""
Scenes: synthetic client screens of a map, with its mobs drawn near their
spawn points, and a label per mob, for training a detection model. They're drawn
from the catalogue and the image store, never the client, and know nothing of
any model or its training.

The public API (`compose`):

- `compose_scene(cat, map, rng, ...)`: one `Scene`, an RGB image of the
  client's size and a `Label(cls, box, visible)` per mob drawn above the
  visibility floor.
- `draw_mobs(view, placements, images, overlays)`: draws `Placement`s over a
  view, then `Overlay`s over them, and labels each mob, the step
  `compose_scene` draws its mobs through.
- `Drops`, `Damage`: a map's drops and damage numbers, which `compose_scene`
  draws over mobs when given them (`occluders`), laid out as `Overlay`s.
- `Interface`: the client's UI (status bar, minimap, quick slots, chat), which
  `compose_scene` draws over everything when given it (`interface`), laid out
  for a client size and scaled to the scene's.
- `scene_camera`: a scene's camera, following a character standing where the
  map's mobs can (`spots`); `draw_camera`, one drawn anywhere in the map's VR
  bounds, for a map with no spot.
- `class_name`: a mob's class, its name with spaces and dots removed, the form
  the bot compares a model's classes with.
- `map_classes`: the classes a map's scenes can label, sorted by name.
- `SCENES_VERSION`: bumped whenever the same arguments and seed would give
  another scene.
- `SceneError`: two species of a map share a class name.

Characters (`characters`): `Players` and `Own`, which `compose_scene` draws
when given them, labelled `CHARACTER` and `MY_CHARACTER`.

Players (`players`):

- `Wardrobe(cat).compose(outfit, action, frame, name=..., tag=...)`: one
  character from `Character.wz`, its parts anchored by their `map` points,
  with a name tag under it, as a `Player`.
- `Wardrobe.draw(rng)`: a `Look`, an `Outfit` drawn from every piece of
  `Character.wz`, cash included, in one of the hunting poses
  (`PLAYER_ACTIONS`) its weapon type allows (`WEAPON_TYPES`).
- `coverage`: random outfits composed in every pose, failures by item.

"""

from . import interface, occluders
from .characters import CHARACTER, MY_CHARACTER, Own, Players
from .compose import (
    ACTIONS,
    FILL,
    FLY_LIFT,
    SCENES_VERSION,
    VISIBILITY_FLOOR,
    WANDER,
    Label,
    Placement,
    Scene,
    SceneError,
    Spot,
    class_name,
    compose_scene,
    draw_camera,
    draw_mobs,
    map_classes,
    scene_camera,
    spots,
)
from .interface import Interface
from .occluders import Damage, Drops, Overlay
from .players import (
    PLAYER_ACTIONS,
    SKINS,
    SLOTS,
    WEAPON_TYPES,
    Coverage,
    Look,
    MissingFrame,
    Outfit,
    PartError,
    Player,
    Wardrobe,
    WeaponType,
    coverage,
)

__all__ = [
    "ACTIONS",
    "CHARACTER",
    "FILL",
    "FLY_LIFT",
    "MY_CHARACTER",
    "PLAYER_ACTIONS",
    "SCENES_VERSION",
    "SKINS",
    "SLOTS",
    "VISIBILITY_FLOOR",
    "WANDER",
    "WEAPON_TYPES",
    "Coverage",
    "Damage",
    "Drops",
    "Interface",
    "Label",
    "Look",
    "MissingFrame",
    "Outfit",
    "Overlay",
    "Own",
    "PartError",
    "Placement",
    "Player",
    "Players",
    "Scene",
    "SceneError",
    "Spot",
    "Wardrobe",
    "WeaponType",
    "class_name",
    "compose_scene",
    "coverage",
    "draw_camera",
    "draw_mobs",
    "interface",
    "map_classes",
    "occluders",
    "scene_camera",
    "spots",
]
