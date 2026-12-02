"""
`synth`: generates a dataset of scenes for a map, trains a model on it, writes
the model with its recipe and samples where the bot looks for it, and deletes
the dataset.

The model lands in `ml_training/data/models/production/<NAME>/`:
`weights/best.pt`, `recipe.json` and `samples/`. The recipe holds every value
the run used, so that `--recipe` alone generates the same dataset again. The
weights are not reproduced: training isn't deterministic.

**What a map's scenes draw** comes from `configs/synthetic/<map id>.json`
(`CONFIGS`), because it differs by map: how full of mobs the map is, what its
mobs drop and how much, and how hard players hit there. Its keys are
`compose_scene`'s: `fill`, `wander`, `drops` (`Drops`: `pool`,
`sites_per_mob`, `per_site`, `spread`), `damage` (`Damage`: `count`, `values`,
`sets`), `players` (`Players`: `count`, `styled`, `climbing`), and optionally
`visibility_floor` and `cameras`. A key left out takes `compose_scene`'s
default, and `drops`, `damage` or `players` left out draws none.

**Our character** comes from `configs/synthetic/my_character.json`
(`OWN_FILE` in `CONFIGS`), gitignored: `name`, `outfit` (`Outfit`'s fields, item IDs),
and optionally `tag` and `share`. Without it, no scene has `MyCharacter`.
Its name is the maintainer's: the recipe records the outfit but only that a
name was set, a rerun of the recipe reads the name from the file again, and
the samples hide our tag. A map
with no file is drawn with neither, with a warning naming the file to write. A `--recipe` brings its own settings and ignores
the file.
"""

import json
import random
import secrets
import shutil
import sys
from collections.abc import Callable, Mapping
from importlib import metadata
from pathlib import Path
from typing import Any, Final

import cv2
import numpy as np

from game_data.catalogue import Catalogue
from game_data.config import REPO, STORE
from game_data.render import VIEWPORT
from game_data.scenes import (
    CHARACTER,
    FILL,
    MY_CHARACTER,
    SCENES_VERSION,
    VISIBILITY_FLOOR,
    WANDER,
    Damage,
    Drops,
    Interface,
    Outfit,
    Own,
    Players,
    Scene,
    compose_scene,
    map_classes,
)

from ..config import config
from ..dataset_manager.dataset import YOLODataset
from ..model_manager.trainer import YOLOTrainer

DATA: Final = Path(__file__).resolve().parent.parent / "data"
DATASETS: Final = DATA / "datasets"
PRODUCTION: Final = DATA / "models" / "production"
RUNS: Final = DATA / "models" / "runs"
CONFIGS: Final = REPO / "configs" / "synthetic"
OWN_FILE: Final = "my_character.json"
"""Our character's file in `CONFIGS`, gitignored: its name is the maintainer's."""

COUNT: Final = 3000
TRAIN_SPLIT: Final = 0.85
SAMPLES: Final = 20
JPEG_QUALITY: Final = 95

SETTINGS: Final = (
    "client",
    "fill",
    "wander",
    "visibility_floor",
    "cameras",
    "drops",
    "damage",
    "players",
    "interface",
)
"""The keys of a map's `configs/synthetic` file and of a recipe's `compose_scene`."""

Trainer = Callable[[Path, Mapping[str, Any], str], Path]
"""Trains on a `data.yaml` with the settings, under a run name; returns `best.pt`."""


class SynthError(Exception):
    """The command can't run as asked."""


def final_training() -> dict[str, Any]:
    """The `final_training` settings of `settings.yaml`."""
    return dict(config.get("model.final_training", {}))


def train_final(data_yaml: Path, settings: Mapping[str, Any], run: str) -> Path:
    """Trains from the repo's local base model, and returns the run's `best.pt`."""
    base = REPO / str(config.get("model.base_model"))
    if not base.is_file():
        raise SynthError(f"the base model {base} is missing; it isn't downloaded")
    rest = {
        key: value
        for key, value in settings.items()
        if key not in ("epochs", "batch_size", "patience")
    }
    trainer = YOLOTrainer(base_model=str(base))
    trainer.train(
        str(data_yaml),
        epochs=settings["epochs"],
        batch_size=settings["batch_size"],
        patience=settings["patience"],
        project=str(RUNS),
        name=run,
        **rest,
    )
    return Path(trainer.model.trainer.save_dir) / "weights" / "best.pt"


def synth(
    map: str | int | None,
    *,
    count: int | None = None,
    seed: int | None = None,
    build: str | None = None,
    name: str | None = None,
    recipe: Path | None = None,
    keep_dataset: bool = False,
    root: Path = STORE,
    trainer: Trainer = train_final,
    training: Mapping[str, Any] | None = None,
) -> Path:
    """
    Runs the command and returns the model's folder.

    :param map: A map's name or ID; the recipe's when `None`.
    :param recipe: A `recipe.json`; what it holds is used, and the other
        arguments override it.
    :param training: Overrides the `final_training` settings, a test's way to
        train one epoch.
    :raises SynthError: Nothing says which map, a model of that name has
        other classes, the recipe is of another scenes version, or the
        settings are invalid.
    :raises LookupError: As `Catalogue.map` does.
    """
    read: dict[str, Any] = (
        json.loads(recipe.read_text(encoding="utf-8")) if recipe else {}
    )
    if read and read.get("scenes_version") != SCENES_VERSION:
        raise SynthError(
            f"{recipe} is of scenes version {read.get('scenes_version')}, this is "
            f"{SCENES_VERSION}: its settings don't mean the same any more; run "
            "without --recipe, from the map's configs/synthetic file"
        )
    which = map if map is not None else read.get("map_id")
    if which is None:
        raise SynthError("name a map, or give a --recipe that has one")
    total: int = count if count is not None else read.get("count", COUNT)
    if total < 1:
        raise SynthError(f"--count must be positive, not {total}")
    if seed is None:
        seed = read.get("seed")
    if seed is None:
        seed = secrets.randbits(32)
        print(f"seed {seed} (drawn)")
    build = build or read.get("build")
    settings = {**(read.get("final_training") or final_training()), **(training or {})}

    with Catalogue.open(build, root) if build else Catalogue.latest(root) as cat:
        found = cat.map(which)
        if "compose_scene" in read:
            given = dict(read["compose_scene"])
            ours = given.pop("own", None)
            compose = compose_settings(given, str(recipe))
            compose["own"] = None if ours is None else _recipe_own(ours, str(recipe))
        else:
            compose = compose_settings(*map_config(found.id))
            compose["own"] = my_character()
        classes = map_classes(cat, found.id)
        if not classes:
            raise SynthError(f"map {found.id} has no mob to detect")
        classes += character_classes(compose)
        label = found.name or str(found.id)
        name = name or str(found.id)
        folder = PRODUCTION / name
        _check_shared(folder, classes)
        print(f"{label} ({found.id}), build {cat.build}: {len(classes)} classes")

        stage = DATASETS / f"synth_{name}_scenes"
        dataset = YOLODataset(f"synth_{name}", classes, str(DATASETS))
        print(f"generating {total} scenes")
        _generate(cat, found.id, classes, total, seed, compose, stage, folder)
        print("building the dataset")
        _split(dataset, stage, seed)
        shutil.rmtree(stage)
        manifest = {
            "build": cat.build,
            "map_id": found.id,
            "map_name": found.name,
            "scenes_version": SCENES_VERSION,
            "seed": seed,
            "count": total,
            "compose_scene": settings_json(compose),
            "classes": classes,
            "final_training": settings,
            "ultralytics": metadata.version("ultralytics"),
            "torch": metadata.version("torch"),
        }

    try:
        print("training")
        best = trainer(Path(dataset.get_data_yaml_path()), settings, f"synth_{name}")
        (folder / "weights").mkdir(parents=True, exist_ok=True)
        shutil.copyfile(best, folder / "weights" / "best.pt")
        (folder / "recipe.json").write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
    finally:
        if not keep_dataset:
            shutil.rmtree(dataset.dataset_path, ignore_errors=True)
    print(f"model: {folder}")
    print("mobs for the profile's `mobs` setting:")
    print(json.dumps(classes))
    return folder


def map_config(map_id: int) -> tuple[dict[str, Any], str]:
    """
    The map's settings from `configs/synthetic/<map id>.json` (`CONFIGS`),
    and the file's path. A map with no file is drawn with neither drops nor
    damage numbers, with a warning naming the file: what its mobs drop and how
    hard players hit there are the map's to say.
    """
    path = CONFIGS / f"{map_id}.json"
    if not path.is_file():
        print(
            f"warning: no {path}: the scenes have no drops and no damage numbers; "
            "write it to say what this map's mobs drop and how hard players hit",
            file=sys.stderr,
        )
        return {}, str(path)
    return json.loads(path.read_text(encoding="utf-8")), str(path)


def compose_settings(given: Mapping[str, Any], source: str) -> dict[str, Any]:
    """
    `compose_scene`'s keyword arguments from JSON settings, a key left out
    taking its default, and `drops`, `damage` or `interface` left out drawing
    none.

    :raises SynthError: A key is unknown or a value is invalid, naming
        `source`.
    """
    unknown = sorted(set(given) - set(SETTINGS))
    if unknown:
        raise SynthError(
            f"{source}: no setting {unknown[0]!r}; they are {', '.join(SETTINGS)}"
        )
    drops, damage = given.get("drops"), given.get("damage")
    players = given.get("players")
    interface = given.get("interface")
    try:
        fill = tuple(float(share) for share in given.get("fill", FILL))
        if len(fill) != 2 or not 0 <= fill[0] <= fill[1] <= 1:
            raise ValueError(
                f"fill must be (min, max) shares with 0 <= min <= max <= 1, not {fill}"
            )
        wander = int(given.get("wander", WANDER))
        if wander < 0:
            raise ValueError(f"wander can't be negative, not {wander}")
        return {
            "client": tuple(given.get("client", VIEWPORT)),
            "fill": fill,
            "wander": wander,
            "visibility_floor": float(given.get("visibility_floor", VISIBILITY_FLOOR)),
            "cameras": given.get("cameras"),
            "drops": None if drops is None else _drops(drops),
            "damage": None if damage is None else _damage(damage),
            "players": None if players is None else _players(players),
            "interface": None if interface is None else _interface(interface),
        }
    except (TypeError, ValueError) as error:
        raise SynthError(f"{source}: {error}") from error


def my_character() -> Own | None:
    """
    Our character from its file; `None`, with a line saying so, when there is
    none.

    :raises SynthError: The file is malformed, naming it.
    """
    path = CONFIGS / OWN_FILE
    if not path.is_file():
        print(f"no {path}: no scene has MyCharacter", file=sys.stderr)
        return None
    try:
        given = json.loads(path.read_text(encoding="utf-8"))
        unknown = sorted(set(given) - {"name", "outfit", "tag", "share"})
        if unknown:
            raise ValueError(
                f"no key {unknown[0]!r}; they are name, outfit, tag, share"
            )
        return Own(
            Outfit(**given["outfit"]),
            str(given["name"]),
            given.get("tag"),
            float(given.get("share", Own.__dataclass_fields__["share"].default)),
        )
    except (KeyError, TypeError, ValueError) as error:
        raise SynthError(f"{path}: {error!r}") from error


def _recipe_own(given: Mapping[str, Any], source: str) -> Own:
    """
    Our character as a recipe records it, its name read from its file.

    :raises SynthError: There is no such file.
    """
    found = my_character()
    if found is None:
        raise SynthError(
            f"{source} draws MyCharacter, whose name is in {CONFIGS / OWN_FILE}, which is missing"
        )
    try:
        return Own(
            Outfit(**given["outfit"]),
            found.name,
            given.get("tag"),
            float(given["share"]),
        )
    except (KeyError, TypeError, ValueError) as error:
        raise SynthError(f"{source}: own: {error!r}") from error


def character_classes(compose: Mapping[str, Any]) -> list[str]:
    """The characters' classes the settings label, after the mobs'."""
    players: Players | None = compose.get("players")
    own: Own | None = compose.get("own")
    found = []
    if players is not None and players.count[1] > 0:
        found.append(CHARACTER)
    if own is not None and own.share > 0:
        found.append(MY_CHARACTER)
    return found


def _players(given: Mapping[str, Any]) -> Players:
    values = dict(given)
    if "count" in values:
        values["count"] = tuple(values["count"])
    return Players(**values)


def _drops(given: Mapping[str, Any]) -> Drops:
    values = dict(given)
    for key in ("sites_per_mob", "per_site"):
        if key in values:
            values[key] = tuple(values[key])
    return Drops(**values)


def _damage(given: Mapping[str, Any]) -> Damage:
    values = dict(given)
    for key in ("count", "values", "sets"):
        if key in values:
            values[key] = tuple(values[key])
    return Damage(**values)


def _interface(given: Mapping[str, Any]) -> Interface:
    values = dict(given)
    for key in ("elements", "client", "chat_lines"):
        if key in values:
            values[key] = tuple(values[key])
    return Interface(**values)


def settings_json(compose: Mapping[str, Any]) -> dict[str, Any]:
    """`compose_settings`' arguments as the JSON a recipe holds."""
    found: dict[str, Any] = {}
    for key, value in compose.items():
        if isinstance(value, Drops):
            found[key] = {
                "pool": dict(value.pool),
                "sites_per_mob": list(value.sites_per_mob),
                "per_site": list(value.per_site),
                "spread": value.spread,
            }
        elif isinstance(value, Damage):
            found[key] = {
                "count": list(value.count),
                "values": list(value.values),
                "sets": list(value.sets),
            }
        elif isinstance(value, Players):
            found[key] = {
                "count": list(value.count),
                "styled": value.styled,
                "climbing": value.climbing,
            }
        elif isinstance(value, Own):
            outfit = {
                slot: getattr(value.outfit, slot)
                for slot in Outfit.__dataclass_fields__
                if getattr(value.outfit, slot) is not None
            }
            # The name is the maintainer's: a rerun reads it from OWN_FILE.
            found[key] = {
                "outfit": outfit,
                "tag": value.tag,
                "share": value.share,
                "name": "set",
            }
        elif isinstance(value, Interface):
            found[key] = {
                "elements": list(value.elements),
                "client": list(value.client),
                "chat_lines": list(value.chat_lines),
            }
        elif isinstance(value, tuple):
            found[key] = list(value)
        else:
            found[key] = value
    return found


def _check_shared(folder: Path, classes: list[str]) -> None:
    """A model folder that already exists is shared only by equal classes."""
    existing = folder / "recipe.json"
    if not existing.is_file():
        return
    had = json.loads(existing.read_text(encoding="utf-8")).get("classes")
    if had is not None and had != classes:
        raise SynthError(
            f"{folder} is a model of other classes ({had}); give --name another "
            "name, or reuse one only for a map with the same mobs"
        )


def _generate(
    cat: Catalogue,
    map_id: int,
    classes: list[str],
    count: int,
    seed: int,
    compose: Mapping[str, Any],
    stage: Path,
    folder: Path,
) -> None:
    """Writes `count` scenes and YOLO labels to `stage`, and samples to `folder`."""
    if stage.exists():
        shutil.rmtree(stage)
    (stage / "images").mkdir(parents=True)
    (stage / "labels").mkdir()
    samples = folder / "samples"
    if samples.exists():
        shutil.rmtree(samples)
    samples.mkdir(parents=True)
    rng = np.random.default_rng(seed)
    ids = {cls: n for n, cls in enumerate(classes)}
    for n in range(count):
        scene = compose_scene(cat, map_id, rng, **compose)
        stem = f"{n:05d}"
        _write_image(stage / "images" / f"{stem}.jpg", scene.image)
        (stage / "labels" / f"{stem}.txt").write_text(
            _yolo(scene, ids), encoding="utf-8"
        )
        if n < min(SAMPLES, count):
            _write_image(samples / f"{stem}.png", _drawn(scene))
        if (n + 1) % 100 == 0 or n + 1 == count:
            print(f"\r{n + 1}/{count} scenes", end="", file=sys.stderr, flush=True)
    print(file=sys.stderr)


def _write_image(path: Path, rgb: np.ndarray) -> None:
    params = [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY] if path.suffix == ".jpg" else []
    if not cv2.imwrite(str(path), cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR), params):
        raise SynthError(f"couldn't write {path}")


def _yolo(scene: Scene, ids: Mapping[str, int]) -> str:
    height, width = scene.image.shape[:2]
    lines = []
    for label in scene.labels:
        x1, y1, x2, y2 = label.box
        lines.append(
            f"{ids[label.cls]} {(x1 + x2) / 2 / width:.6f} "
            f"{(y1 + y2) / 2 / height:.6f} {(x2 - x1) / width:.6f} "
            f"{(y2 - y1) / height:.6f}\n"
        )
    return "".join(lines)


def _drawn(scene: Scene) -> np.ndarray:
    """A sample: the scene with its boxes, and our name tag blacked out."""
    image = scene.image.copy()
    if scene.own_tag is not None:
        x1, y1, x2, y2 = scene.own_tag
        image[y1:y2, x1:x2] = 0
    for label in scene.labels:
        x1, y1, x2, y2 = label.box
        cv2.rectangle(image, (x1, y1), (x2 - 1, y2 - 1), (255, 0, 0), 2)
        cv2.putText(
            image,
            f"{label.cls} {label.visible:.2f}",
            (x1, max(y1 - 4, 10)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.5,
            (255, 0, 0),
            1,
        )
    return image


def _split(dataset: YOLODataset, stage: Path, seed: int) -> None:
    """Builds the dataset from `stage`, its random split seeded by the run's."""
    state = random.getstate()
    random.seed(seed)
    try:
        dataset.create(str(stage / "images"), str(stage / "labels"), TRAIN_SPLIT)
    finally:
        random.setstate(state)
