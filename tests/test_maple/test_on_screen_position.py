"""
Our character's box on screen (#680): `ON_SCREEN_POSITION` is the box of the
character the position fusion chose when its read is `fused`, and the
detection model's (`Character.get_onscreen_position`) otherwise, with which
answered in `position.on_screen`. The fusion is the real `PositionFusion` on
`test_position_fusion`'s made-up readings; the model is a stub.

`Character`'s side: a `MyCharacter` box is a character, and ours, to the
model's fallback, and a model with that class puts itself in front of our name
tag for the fusion (`Character.character_finder`).
"""

from collections.abc import Mapping, Sequence
from typing import Any

import numpy as np
import pytest
from pytest_mock import MockerFixture

from botting.core import HANDLE, Key
from botting.screen import Reading
from botting.visuals import InGameDetectionVisuals
from maple.decision_makers.providers import (
    CHARACTER,
    CHAT_READER,
    FRAME,
    MINIMAP_BOX,
    POSITION,
    POSITION_FUSION,
)
from maple.decision_makers.providers.on_screen import OnScreenPositionProvider
from maple.model.characters import Swordsman
from maple.screen.position import (
    CharacterSighting,
    NameTagFinder,
    OwnFirstFinder,
    PositionFusion,
)
from maple.telemetry_events import POSITION_ON_SCREEN
from tests.test_maple.test_position_fusion import (
    CAMERA,
    FEET,
    Finder,
    fusion,
    minimap,
    screen,
)
from tests.test_maple.test_screen_characters import (
    WITH_OURS,
    StubModel,
    StubResult,
    detection,
)

DETECTED = (700, 300, 740, 360)
"""The box the detection model's fallback finds."""


def ours_at(
    feet: tuple[float, float], box: tuple[int, int, int, int] | None = None
) -> Finder:
    """A finder that sees one character at these virtual feet, ours."""
    x, y = feet[0] - CAMERA.x, feet[1] - CAMERA.y
    box = box or (round(x) - 20, round(y) - 60, round(x) + 20, round(y))
    sighting = CharacterSighting((x, y), "name tag", 0.9, True, box)
    return Finder(Reading.read([sighting], 5.0), knows=True)


class Served:
    """An `OnScreenPositionProvider` whose keys are these values, and the
    records it emitted."""

    def __init__(
        self,
        mocker: MockerFixture,
        reader: PositionFusion | None,
        position: Reading[Any] | None = None,
        detected: tuple[int, int, int, int] | None = DETECTED,
    ) -> None:
        self.character = mocker.Mock()
        self.character.get_onscreen_position.return_value = detected
        chat = mocker.Mock()
        chat.region.return_value = None
        self.values: dict[Key[Any], object] = {
            HANDLE: 7,
            CHARACTER: self.character,
            FRAME: screen(),
            MINIMAP_BOX: None,
            CHAT_READER: chat,
            POSITION_FUSION: reader,
        }
        if position is not None:
            self.values[POSITION] = position
        self.emitted: list[tuple[str, Mapping[str, Any] | None]] = []
        provider = object.__new__(OnScreenPositionProvider)
        provider.read = lambda key: self.values[key]  # pyright: ignore[reportAttributeAccessIssue]
        provider.emit = lambda kind, payload=None: self.emitted.append((kind, payload))  # pyright: ignore[reportAttributeAccessIssue]
        self.provider = provider

    def find(self) -> tuple[int, int, int, int] | None:
        return self.provider._find()  # pyright: ignore[reportPrivateUsage]


def read(finder: Finder, marker: Reading[tuple[int, int]] | None = None) -> Any:  # noqa: ANN401 - (fusion, its position)
    reader, _ = fusion(finder)
    result = reader.read(screen(), minimap(marker))
    return reader, result.position


def test_the_fused_box_wins(mocker: MockerFixture) -> None:
    reader, position = read(ours_at((612, 336)))
    served = Served(mocker, reader, position)

    box = served.find()

    assert box == (392, 226, 432, 286)
    served.character.get_onscreen_position.assert_not_called()
    assert served.emitted == [
        (
            POSITION_ON_SCREEN,
            {
                "source": "fused",
                "x1": 392,
                "y1": 226,
                "x2": 432,
                "y2": 286,
                "detail": "",
            },
        )
    ]


def test_a_coarse_fusion_falls_back_to_the_model(mocker: MockerFixture) -> None:
    """Our tag's character two canvas px off the minimap's: the reads
    disagree, and the model's box is served, with why in the record."""
    reader, position = read(ours_at((FEET[0] - 31, FEET[1] - 4)))
    served = Served(mocker, reader, position)

    assert served.find() == DETECTED
    served.character.get_onscreen_position.assert_called_once()
    (kind, payload), *_ = served.emitted
    assert kind == POSITION_ON_SCREEN
    assert payload is not None
    assert payload["source"] == "detection"
    assert (payload["x1"], payload["y2"]) == (700, 360)
    assert payload["detail"].startswith("position coarse: the reads disagree")


def test_an_unsure_fusion_falls_back_to_the_model(mocker: MockerFixture) -> None:
    reader, position = read(
        ours_at((612, 336)), Reading.unsure(5.0, "canvas not found")
    )
    served = Served(mocker, reader, position)

    assert served.find() == DETECTED
    (_, payload), *_ = served.emitted
    assert payload is not None
    assert payload["detail"].startswith("position unsure: minimap position")


def test_when_neither_finds_it_there_is_no_box(mocker: MockerFixture) -> None:
    reader, position = read(ours_at((900, 336)))
    served = Served(mocker, reader, position, detected=None)

    assert served.find() is None
    (_, payload), *_ = served.emitted
    assert payload is not None
    assert payload["source"] is None
    assert [payload[k] for k in ("x1", "y1", "x2", "y2")] == [None] * 4


def test_a_map_without_a_fusion_reads_no_position(mocker: MockerFixture) -> None:
    """No minimap, no fusion: the position isn't read (it would fail into
    the minimap's recovery), and the model answers."""
    served = Served(mocker, None)  # POSITION isn't served: reading it raises

    assert served.find() == DETECTED
    (_, payload), *_ = served.emitted
    assert payload is not None
    assert payload["detail"] == "no position is read on this map"


def test_a_box_from_another_read_than_the_positions_is_not_served(
    mocker: MockerFixture,
) -> None:
    reader, _ = read(ours_at((612, 336)))
    served = Served(mocker, reader, Reading.unsure(9.0, "some other read"))

    assert served.find() == DETECTED


def test_the_fused_box_is_clipped_to_the_client(mocker: MockerFixture) -> None:
    """A name tag cut by the client's edge has the box it would have uncut."""
    reader, position = read(ours_at((612, 336), box=(-12, 226, 30, 800)))
    served = Served(mocker, reader, position)

    assert served.find() == (0, 226, 30, 768)


# --- Character's side ----------------------------------------------------------


@pytest.fixture
def no_models(monkeypatch: pytest.MonkeyPatch) -> None:
    """No model registered, so a class's model is the one a test sets."""
    monkeypatch.setattr(InGameDetectionVisuals, "_models", {})


def character_with(
    monkeypatch: pytest.MonkeyPatch,
    model: StubModel | None,
    found: Sequence[Mapping[str, Any]] = (),
) -> tuple[type[Swordsman], list[tuple[Any, ...]]]:
    """A character class whose detection model is `model`, whose cached
    detections are `found`, and the calls made to them."""

    class Tested(Swordsman):
        pass

    calls: list[tuple[Any, ...]] = []

    def run(
        cache_id: int,
        image: np.ndarray,
        threshold: float | None = None,
        debug: bool = False,
        mask: np.ndarray | None = None,
    ) -> StubResult:
        calls.append((cache_id, image.shape, threshold))
        return StubResult(found)

    monkeypatch.setattr(Tested, "detection_model", model)
    monkeypatch.setattr(Tested, "run_detection_model", staticmethod(run))
    return Tested, calls


def test_a_model_with_my_character_is_in_front_of_our_tag(
    monkeypatch: pytest.MonkeyPatch, no_models: None
) -> None:
    """Its detections go through the prediction cache, at the threshold the
    on-screen read uses, so one frame is detected on once."""
    found = [
        detection("Character", (100, 50, 140, 120), 0.9),
        detection("MyCharacter", (500, 200, 530, 260), 0.8),
    ]
    cls, calls = character_with(monkeypatch, StubModel([], classes=WITH_OURS), found)

    finder = cls.character_finder(cache_id=7)

    assert isinstance(finder, OwnFirstFinder)
    assert finder.learn_own(screen(), (0, 0)) is True
    reading = finder.find(screen())
    assert [s.own for s in reading.value or []] == [False, True]
    assert calls == [(7, (768, 1366, 3), OnScreenPositionProvider.ACCEPTANCE)]


@pytest.mark.parametrize("model", [StubModel([]), None])
def test_without_my_character_the_fusion_finds_ours_by_its_tag(
    monkeypatch: pytest.MonkeyPatch, no_models: None, model: StubModel | None
) -> None:
    """A model without `MyCharacter`, or none: the fusion works as before."""
    cls, calls = character_with(monkeypatch, model)

    assert isinstance(cls.character_finder(cache_id=7), NameTagFinder)
    assert calls == []


def candidates_of(
    monkeypatch: pytest.MonkeyPatch, found: Sequence[Mapping[str, Any]]
) -> tuple[int, int, int, int] | None:
    """What the model's fallback keeps of `found`."""
    cls, _ = character_with(monkeypatch, StubModel([], classes=WITH_OURS), found)
    character = cls("Hero")
    return character.get_onscreen_position(np.zeros((400, 600, 3), np.uint8), 7)


def test_the_fallback_keeps_a_my_character_box_outright(
    monkeypatch: pytest.MonkeyPatch, no_models: None
) -> None:
    found = [
        detection("Character", (100, 50, 140, 120), 0.95),
        detection("MyCharacter", (300, 50, 340, 120), 0.7),
        detection("Mob", (200, 50, 240, 120), 0.99),
    ]
    assert candidates_of(monkeypatch, found) == (300, 50, 340, 120)


def test_without_a_my_character_box_the_fallback_picks_as_ever(
    monkeypatch: pytest.MonkeyPatch, no_models: None
) -> None:
    found = [
        detection("Character", (100, 50, 140, 120), 0.7),
        detection("Character", (300, 50, 340, 120), 0.9),
    ]
    assert candidates_of(monkeypatch, found) == (300, 50, 340, 120)
