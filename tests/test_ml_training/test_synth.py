"""`python -m ml_training synth`, on `test_scenes`' synthetic client."""

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from pytest_mock import MockerFixture

from game_data.catalogue import build_catalogue
from game_data.extraction import extract
from game_data.scenes import SCENES_VERSION, Damage, Drops, Interface, Scene
from ml_training.__main__ import main
from ml_training.synthetic import SynthError, synth
from ml_training.synthetic import command as module
from tests.test_game_data.test_players import (
    COAT_ID,
    FACE_ID,
    HAIR_ID,
    WEAPON_ID,
    write_players_client,
)
from tests.test_game_data.test_scenes import FIELD, TWINS, write_scenes_client

CLASSES = ["Bat", "Block", "Crab"]
SMALL_CLIENT = {"client": [200, 100], "fill": [0.5, 1.0]}
FIELD_CONFIG = {
    "fill": [1.0, 1.0],
    "wander": 30,
    "drops": {"pool": {"meso:9000000": 1.0}, "sites_per_mob": [1, 1]},
    "damage": {"count": [1, 2], "values": [5, 50], "sets": ["NoRed0"]},
}


@pytest.fixture(scope="module")
def store(tmp_path_factory: pytest.TempPathFactory) -> Path:
    base = tmp_path_factory.mktemp("synth")
    extract(
        write_scenes_client(base / "Data"), base / "store", catalogue=build_catalogue
    )
    return base / "store"


@pytest.fixture(autouse=True)
def data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(module, "DATASETS", tmp_path / "datasets")
    monkeypatch.setattr(module, "PRODUCTION", tmp_path / "production")
    monkeypatch.setattr(module, "RUNS", tmp_path / "runs")
    monkeypatch.setattr(module, "CONFIGS", tmp_path / "configs")
    return tmp_path


def write_config(data: Path, settings: Mapping[str, Any]) -> Path:
    path = data / "configs" / f"{FIELD}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings), encoding="utf-8")
    return path


class Trainer:
    """Stands in for training: writes a `best.pt`, and records what it got."""

    def __init__(self) -> None:
        self.calls: list[tuple[Path, Mapping[str, Any], str]] = []

    def __call__(self, data_yaml: Path, settings: Mapping[str, Any], run: str) -> Path:
        self.calls.append((data_yaml, settings, run))
        best = module.RUNS / run / "weights" / "best.pt"
        best.parent.mkdir(parents=True, exist_ok=True)
        best.write_bytes(b"weights")
        return best


def write_recipe(path: Path, **values: object) -> Path:
    recipe = {
        "scenes_version": SCENES_VERSION,
        "compose_scene": SMALL_CLIENT,
        "seed": 5,
        "count": 6,
    } | values
    path.write_text(json.dumps(recipe), encoding="utf-8")
    return path


def run(
    store: Path,
    tmp: Path,
    trainer: Trainer,
    *,
    name: str | None = None,
    count: int | None = None,
    seed: int | None = None,
    keep_dataset: bool = False,
) -> Path:
    recipe = write_recipe(tmp / "start.json")
    return synth(
        FIELD,
        recipe=recipe,
        root=store,
        trainer=trainer,
        name=name,
        count=count,
        seed=seed,
        keep_dataset=keep_dataset,
    )


def hashes(folder: Path) -> dict[str, str]:
    return {
        f"{p.parent.name}/{p.name}": hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(folder.rglob("*"))
        if p.suffix in (".jpg", ".txt") and p.parent.parent.name in ("images", "labels")
    }


def test_it_writes_weights_recipe_and_samples_and_no_dataset(
    store: Path, data: Path
) -> None:
    trainer = Trainer()
    folder = run(store, data, trainer)

    assert folder == data / "production" / str(FIELD)
    assert (folder / "weights" / "best.pt").read_bytes() == b"weights"
    assert len(list((folder / "samples").glob("*.png"))) == 6
    assert list((data / "datasets").iterdir()) == []
    recipe = json.loads((folder / "recipe.json").read_text(encoding="utf-8"))
    assert recipe["classes"] == CLASSES
    assert recipe["map_id"] == FIELD
    assert recipe["map_name"] == "Field"
    assert recipe["scenes_version"] == SCENES_VERSION
    assert (recipe["seed"], recipe["count"]) == (5, 6)
    assert recipe["compose_scene"]["client"] == [200, 100]
    assert recipe["final_training"]["epochs"] == 100
    assert {"build", "ultralytics", "torch"} <= recipe.keys()


def test_it_trains_on_a_dataset_split_85_15_with_sorted_classes(
    store: Path, data: Path
) -> None:
    trainer = Trainer()
    synth(
        FIELD,
        recipe=write_recipe(data / "r.json", count=20),
        root=store,
        trainer=trainer,
        keep_dataset=True,
    )

    dataset = data / "datasets" / f"synth_{FIELD}"
    assert len(list((dataset / "images" / "train").glob("*.jpg"))) == 17
    assert len(list((dataset / "images" / "val").glob("*.jpg"))) == 3
    assert f"- {CLASSES[0]}" in (dataset / "data.yaml").read_text(encoding="utf-8")
    assert not (data / "datasets" / f"synth_{FIELD}_scenes").exists()


def test_rerunning_from_the_recipe_gives_the_same_dataset(
    store: Path, data: Path
) -> None:
    first = run(store, data, Trainer(), name="a", keep_dataset=True)
    again = synth(
        None,
        recipe=first / "recipe.json",
        name="b",
        root=store,
        trainer=Trainer(),
        keep_dataset=True,
    )

    before, after = (
        hashes(data / "datasets" / "synth_a"),
        hashes(data / "datasets" / "synth_b"),
    )
    assert len(before) == 12
    assert before == after
    assert (again / "recipe.json").read_text() == (first / "recipe.json").read_text()


def test_scenes_draw_the_maps_config_file(
    store: Path, data: Path, mocker: MockerFixture
) -> None:
    write_config(data, FIELD_CONFIG | {"client": [200, 100]})
    spy = mocker.spy(module, "compose_scene")

    folder = synth(FIELD, count=3, seed=1, root=store, trainer=Trainer())

    expected = {
        "client": (200, 100),
        "fill": (1.0, 1.0),
        "wander": 30,
        "visibility_floor": 0.3,
        "cameras": None,
        "drops": Drops({"meso:9000000": 1.0}, (1, 1)),
        "damage": Damage((1, 2), (5, 50), ("NoRed0",)),
        "players": None,
        "own": None,
        "interface": None,
    }
    assert [call.kwargs for call in spy.call_args_list] == [expected] * 3
    recipe = json.loads((folder / "recipe.json").read_text(encoding="utf-8"))
    assert recipe["compose_scene"]["drops"] == {
        "pool": {"meso:9000000": 1.0},
        "sites_per_mob": [1, 1],
        "per_site": [1, 3],
        "spread": 24,
    }
    assert recipe["compose_scene"]["damage"] == {
        "count": [1, 2],
        "values": [5, 50],
        "sets": ["NoRed0"],
    }


def test_the_maps_file_turns_the_interface_on_and_the_recipe_records_it(
    store: Path, data: Path, mocker: MockerFixture
) -> None:
    interface = {
        "elements": ["status_bar", "chat"],
        "client": [800, 400],
        "chat_lines": [1, 2],
    }
    write_config(data, FIELD_CONFIG | {"client": [200, 100], "interface": interface})
    spy = mocker.spy(module, "compose_scene")

    folder = synth(FIELD, count=2, seed=1, root=store, trainer=Trainer())

    assert spy.call_args_list[0].kwargs["interface"] == Interface(
        ("status_bar", "chat"), (800, 400), (1, 2)
    )
    recipe = json.loads((folder / "recipe.json").read_text(encoding="utf-8"))
    assert recipe["compose_scene"]["interface"] == interface


def test_an_invalid_interface_names_the_file(store: Path, data: Path) -> None:
    path = write_config(data, FIELD_CONFIG | {"interface": {"elements": ["hp"]}})

    with pytest.raises(SynthError, match="no interface element 'hp'") as raised:
        synth(FIELD, count=1, seed=1, root=store, trainer=Trainer())

    assert str(path) in str(raised.value)


def test_a_recipe_brings_its_own_settings_over_the_maps_file(
    store: Path, data: Path, mocker: MockerFixture
) -> None:
    write_config(data, FIELD_CONFIG)
    spy = mocker.spy(module, "compose_scene")

    run(store, data, Trainer())

    kwargs = spy.call_args_list[0].kwargs
    assert kwargs["fill"] == (0.5, 1.0)
    assert kwargs["drops"] is None
    assert kwargs["damage"] is None


def test_rerunning_a_maps_recipe_ignores_a_changed_file(
    store: Path, data: Path
) -> None:
    write_config(data, FIELD_CONFIG | {"client": [200, 100]})
    first = synth(
        FIELD,
        count=4,
        seed=3,
        name="a",
        root=store,
        trainer=Trainer(),
        keep_dataset=True,
    )
    write_config(data, {"fill": [0.0, 0.0]})

    synth(
        None,
        recipe=first / "recipe.json",
        name="b",
        root=store,
        trainer=Trainer(),
        keep_dataset=True,
    )

    assert hashes(data / "datasets" / "synth_a") == hashes(
        data / "datasets" / "synth_b"
    )


def test_a_map_with_no_file_has_no_drops_nor_damage_with_a_warning(
    store: Path, data: Path, mocker: MockerFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    spy = mocker.spy(module, "compose_scene")

    synth(FIELD, count=1, seed=1, root=store, trainer=Trainer(), training={})

    kwargs = spy.call_args_list[0].kwargs
    assert kwargs["drops"] is None
    assert kwargs["damage"] is None
    assert kwargs["interface"] is None
    assert kwargs["fill"] == (0.3, 1.0)
    assert f"{FIELD}.json" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ({"mobs": [1, 2]}, "no setting 'mobs'"),
        ({"fill": [0.9, 0.1]}, "fill must be"),
        ({"drops": {"pool": {}}}, "at least one drop"),
        ({"drops": {"pool": {"meso:1": 1}, "colour": "red"}}, "colour"),
        ({"damage": {"values": [0, 9]}}, "start at 1"),
    ],
)
def test_invalid_settings_are_refused_naming_the_file(
    store: Path, data: Path, settings: dict[str, Any], message: str
) -> None:
    path = write_config(data, settings)

    with pytest.raises(SynthError, match=message) as raised:
        synth(FIELD, count=1, root=store, trainer=Trainer())
    assert str(path) in str(raised.value)


def test_a_recipe_of_another_scenes_version_is_refused(store: Path, data: Path) -> None:
    old = write_recipe(data / "old.json", scenes_version=SCENES_VERSION - 1)

    with pytest.raises(SynthError, match="scenes version"):
        synth(FIELD, recipe=old, root=store, trainer=Trainer())


def test_flags_override_the_recipe(store: Path, data: Path) -> None:
    folder = run(store, data, Trainer(), count=3, seed=9)

    recipe = json.loads((folder / "recipe.json").read_text(encoding="utf-8"))
    assert (recipe["seed"], recipe["count"]) == (9, 3)


def test_a_drawn_seed_is_printed_and_recorded(
    store: Path, data: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = synth(
        FIELD,
        count=1,
        root=store,
        trainer=Trainer(),
        training={"epochs": 1},
    )

    seed = json.loads((folder / "recipe.json").read_text(encoding="utf-8"))["seed"]
    assert f"seed {seed} (drawn)" in capsys.readouterr().out


def test_it_prints_the_folder_and_the_mobs_list(
    store: Path, data: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = run(store, data, Trainer())

    out = capsys.readouterr().out
    assert str(folder) in out
    assert json.dumps(CLASSES) in out


def test_a_name_is_shared_only_by_equal_classes(store: Path, data: Path) -> None:
    other = data / "production" / "shared"
    other.mkdir(parents=True)
    (other / "recipe.json").write_text('{"classes": ["Snail"]}', encoding="utf-8")

    with pytest.raises(SynthError, match="other classes"):
        synth(FIELD, count=1, name="shared", root=store, trainer=Trainer())

    run(store, data, Trainer(), name="same")
    run(store, data, Trainer(), name="same")


def test_no_map_is_an_error(store: Path) -> None:
    with pytest.raises(SynthError, match="name a map"):
        synth(None, root=store, trainer=Trainer())


def test_an_unknown_map_exits_1_with_the_catalogues_message(
    store: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["synth", "Nowhere At All", "--root", str(store)]) == 1
    assert "no map is named 'Nowhere At All'" in capsys.readouterr().err


def test_two_species_of_one_name_exit_1(
    store: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["synth", str(TWINS), "--root", str(store)]) == 1
    assert "share the class name" in capsys.readouterr().err


@pytest.mark.system
def test_one_epoch_of_real_training(store: Path, data: Path) -> None:
    folder = synth(
        FIELD,
        recipe=write_recipe(data / "r.json", count=8),
        root=store,
        training={"epochs": 1, "batch_size": 2, "workers": 0},
    )

    assert (folder / "weights" / "best.pt").is_file()
    assert list((data / "datasets").iterdir()) == []


# --- players and our character -------------------------------------------------

NAME = "Secret Name"
OURS = {
    "name": NAME,
    "outfit": {"face": FACE_ID, "hair": HAIR_ID, "coat": COAT_ID, "weapon": WEAPON_ID},
    "share": 1.0,
}
WITH_PLAYERS = {"client": [200, 100], "players": {"count": [1, 2]}}


@pytest.fixture(scope="module")
def dressed_store(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """`store`'s client, with `test_players`' characters."""
    base = tmp_path_factory.mktemp("synth_characters")
    client = write_players_client(write_scenes_client(base / "Data"))
    extract(client, base / "store", catalogue=build_catalogue)
    return base / "store"


def write_own(data: Path, given: Mapping[str, Any] = OURS) -> Path:
    path = data / "configs" / "my_character.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(given), encoding="utf-8")
    return path


def test_players_and_our_character_add_their_classes_after_the_mobs(
    dressed_store: Path, data: Path
) -> None:
    write_config(data, WITH_PLAYERS)
    write_own(data)

    folder = synth(FIELD, count=3, seed=1, root=dressed_store, trainer=Trainer())

    recipe = json.loads((folder / "recipe.json").read_text(encoding="utf-8"))
    assert recipe["classes"] == [*CLASSES, "Character", "MyCharacter"]
    assert recipe["compose_scene"]["players"] == {
        "count": [1, 2],
        "styled": 0.2,
        "climbing": 0.15,
    }


def test_the_recipe_keeps_our_outfit_but_not_our_name(
    dressed_store: Path, data: Path
) -> None:
    write_config(data, WITH_PLAYERS)
    write_own(data)

    folder = synth(FIELD, count=2, seed=1, root=dressed_store, trainer=Trainer())

    text = (folder / "recipe.json").read_text(encoding="utf-8")
    assert NAME not in text
    assert json.loads(text)["compose_scene"]["own"] == {
        "outfit": {"skin": 0} | OURS["outfit"],
        "tag": None,
        "share": 1.0,
        "name": "set",
    }


def test_without_our_file_no_scene_has_my_character(
    dressed_store: Path, data: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(data, WITH_PLAYERS)

    folder = synth(FIELD, count=2, seed=1, root=dressed_store, trainer=Trainer())

    recipe = json.loads((folder / "recipe.json").read_text(encoding="utf-8"))
    assert recipe["classes"] == [*CLASSES, "Character"]
    assert "my_character.json" in capsys.readouterr().err


def test_rerunning_a_recipe_with_our_character_reads_its_name_again(
    dressed_store: Path, data: Path
) -> None:
    write_config(data, WITH_PLAYERS)
    write_own(data)
    first = synth(
        FIELD,
        count=4,
        seed=3,
        name="a",
        root=dressed_store,
        trainer=Trainer(),
        keep_dataset=True,
    )
    synth(
        None,
        recipe=first / "recipe.json",
        name="b",
        root=dressed_store,
        trainer=Trainer(),
        keep_dataset=True,
    )
    assert hashes(data / "datasets" / "synth_a") == hashes(
        data / "datasets" / "synth_b"
    )

    (data / "configs" / "my_character.json").unlink()
    with pytest.raises(SynthError, match="my_character.json"):
        synth(
            None,
            recipe=first / "recipe.json",
            name="c",
            root=dressed_store,
            trainer=Trainer(),
        )


@pytest.mark.parametrize(
    "given",
    [
        {"name": NAME},
        {"name": NAME, "outfit": {"hat": 1}},
        {"name": NAME, "outfit": {}, "colour": "red"},
        {"name": "", "outfit": {}},
    ],
)
def test_a_malformed_own_file_is_refused_naming_it(
    store: Path, data: Path, given: dict[str, Any]
) -> None:
    path = write_own(data, given)

    with pytest.raises(SynthError) as raised:
        synth(FIELD, count=1, root=store, trainer=Trainer())
    assert str(path) in str(raised.value)


def test_a_sample_hides_our_name_tag() -> None:
    image = np.full((10, 12, 3), 200, dtype=np.uint8)

    sample = module._drawn(Scene(image, (), own_tag=(2, 3, 6, 8)))

    assert (sample[3:8, 2:6] == 0).all()
    assert (sample[0, 0] == 200).all()
    assert (image == 200).all()
