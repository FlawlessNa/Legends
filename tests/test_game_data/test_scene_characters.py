"""
`game_data.scenes.characters` in `compose_scene`: players and our character
drawn on a client that has both `test_scenes`' maps and `test_players`'
characters. The view is the whole of `200` (600 by 300), so every character
placed is in it.
"""

from collections.abc import Callable, Iterator
from pathlib import Path

import numpy as np
import pytest
from pytest_mock import MockerFixture

from game_data.catalogue import Catalogue, build_catalogue
from game_data.extraction import extract
from game_data.render import Camera
from game_data.scenes import (
    CHARACTER,
    MY_CHARACTER,
    Outfit,
    Own,
    Players,
    compose,
    compose_scene,
)
from game_data.scenes import characters as chars
from game_data.scenes.characters import NAME_LENGTH, Character
from tests.test_game_data.test_players import (
    COAT_ID,
    DRESSED,
    FACE_ID,
    HAIR_ID,
    WEAPON_ID,
    write_players_client,
)
from tests.test_game_data.test_scenes import FIELD, ground, write_scenes_client

VIEW = Camera(0, 0, 600, 300)
CLIENT = (600, 300)
NO_MOBS = (0.0, 0.0)
OURS = Own(DRESSED, "Ours", share=1.0)
ROPE_X, ROPE_TOP, ROPE_BOTTOM = 100, 150, 250


@pytest.fixture(scope="module")
def root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    base = tmp_path_factory.mktemp("scene_characters")
    data = write_players_client(write_scenes_client(base / "Data"))
    root = base / "store"
    extract(data, root, catalogue=build_catalogue)
    return root


@pytest.fixture
def cat(root: Path) -> Iterator[Catalogue]:
    with Catalogue.latest(root) as catalogue:
        yield catalogue


@pytest.fixture(autouse=True)
def whole_map(monkeypatch: pytest.MonkeyPatch) -> None:
    """The camera sees all of `200`, following feet on the ground at x 300."""
    monkeypatch.setattr(compose, "_scene_camera", lambda *_: (VIEW, (300, 250)))


def scene(cat: Catalogue, seed: int = 0, **settings: object):  # noqa: ANN201
    return compose_scene(
        cat,
        FIELD,
        np.random.default_rng(seed),
        client=CLIENT,
        fill=NO_MOBS,
        visibility_floor=0.0,
        **settings,  # type: ignore[arg-type]
    )


def placed(mocker: MockerFixture, cat: Catalogue, seeds: range, **settings: object):  # noqa: ANN201
    """The players `compose_scene` placed over `seeds`."""
    spy = mocker.spy(chars, "players")
    found: list[Character] = []
    for seed in seeds:
        scene(cat, seed, **settings)
        found += spy.spy_return
    return found


# --- players -----------------------------------------------------------------


def test_players_are_labelled_character_their_count_in_range(cat: Catalogue) -> None:
    counts = set()
    for seed in range(30):
        labels = scene(cat, seed, players=Players(count=(1, 3))).labels
        assert {label.cls for label in labels} <= {CHARACTER}
        counts.add(len(labels))
    assert counts == {1, 2, 3}


def test_without_players_settings_no_character_is_drawn(cat: Catalogue) -> None:
    assert scene(cat).labels == ()
    assert scene(cat).own_tag is None


def test_a_standing_player_has_its_feet_on_a_foothold_in_view(
    cat: Catalogue, mocker: MockerFixture
) -> None:
    found = placed(mocker, cat, range(20), players=Players(count=(3, 3), climbing=0.0))
    assert found
    for character in found:
        assert 0 <= character.x < 600
        assert character.y == ground(character.x)


def test_a_climbing_player_hangs_on_the_rope_between_its_ends(
    cat: Catalogue, mocker: MockerFixture
) -> None:
    compose_spy = mocker.spy(chars.Wardrobe, "compose")
    found = placed(mocker, cat, range(10), players=Players(count=(2, 2), climbing=1.0))
    assert found
    for character in found:
        assert character.x == ROPE_X
        assert ROPE_TOP <= character.y <= ROPE_BOTTOM
    actions = {call.args[2] for call in compose_spy.call_args_list}
    assert actions == {"rope"}


def test_a_standing_player_is_never_in_a_climbing_pose(
    cat: Catalogue, mocker: MockerFixture
) -> None:
    compose_spy = mocker.spy(chars.Wardrobe, "compose")
    placed(mocker, cat, range(40), players=Players(count=(3, 3), climbing=0.0))
    actions = {call.args[2] for call in compose_spy.call_args_list}
    assert actions
    assert not actions & {"rope", "ladder"}


def test_a_players_box_is_its_character_without_its_tag(
    cat: Catalogue, mocker: MockerFixture
) -> None:
    spy = mocker.spy(chars, "players")
    labels = scene(cat, players=Players(count=(1, 1), climbing=0.0)).labels
    (character,) = spy.spy_return
    x1, y1, x2, y2 = character.player.box
    (label,) = labels
    assert label.box == (
        character.left + x1,
        character.top + y1,
        character.left + x2,
        character.top + y2,
    )
    assert character.player.tag is not None
    assert label.box[3] <= character.top + character.player.tag[1]


def test_a_styled_share_of_one_gives_every_player_a_style(
    cat: Catalogue, mocker: MockerFixture
) -> None:
    compose_spy = mocker.spy(chars.Wardrobe, "compose")
    placed(mocker, cat, range(5), players=Players(count=(2, 2), styled=1.0))
    assert {call.kwargs["tag"] for call in compose_spy.call_args_list} == {3}


def test_made_up_names_are_a_letter_then_letters_and_digits() -> None:
    generator = np.random.default_rng(0)
    names = [chars._name(generator) for _ in range(300)]
    lengths = {len(name) for name in names}
    assert min(lengths) == NAME_LENGTH[0]
    assert max(lengths) == NAME_LENGTH[1]
    assert all(name[0].isalpha() and name.isalnum() for name in names)


# --- ours --------------------------------------------------------------------


def test_ours_stands_where_the_camera_follows_labelled_my_character(
    cat: Catalogue, mocker: MockerFixture
) -> None:
    spy = mocker.spy(chars, "own")
    drawn = scene(cat, own=OURS)
    ours = spy.spy_return
    assert (ours.x, ours.y) == (300, 250)
    assert [label.cls for label in drawn.labels] == [MY_CHARACTER]


def test_ours_is_drawn_in_its_share_of_scenes(cat: Catalogue) -> None:
    half = Own(DRESSED, "Ours", share=0.5)
    drawn = [scene(cat, seed, own=half) for seed in range(60)]
    with_ours = sum(1 for s in drawn if s.labels)
    assert 15 < with_ours < 45
    assert not any(
        scene(cat, seed, own=Own(DRESSED, "Ours", share=0.0)).labels
        for seed in range(5)
    )


def test_ours_is_drawn_in_front_of_the_players(cat: Catalogue) -> None:
    drawn = scene(cat, players=Players(count=(3, 3), climbing=0.0), own=OURS)
    assert drawn.labels[-1].cls == MY_CHARACTER


def test_the_scene_says_where_our_tag_is(cat: Catalogue, mocker: MockerFixture) -> None:
    spy = mocker.spy(chars, "own")
    drawn = scene(cat, own=OURS)
    ours = spy.spy_return
    assert ours.player.tag is not None
    x1, y1, x2, y2 = ours.player.tag
    assert drawn.own_tag == (
        ours.left + x1,
        ours.top + y1,
        ours.left + x2,
        ours.top + y2,
    )


def test_ours_wears_its_outfit_and_name(cat: Catalogue, mocker: MockerFixture) -> None:
    compose_spy = mocker.spy(chars.Wardrobe, "compose")
    scene(cat, own=OURS)
    (call,) = compose_spy.call_args_list
    assert call.args[1] == DRESSED
    assert call.kwargs["name"] == "Ours"


def test_the_same_seed_gives_the_same_scene_with_characters(cat: Catalogue) -> None:
    settings = {"players": Players(count=(2, 3)), "own": OURS}
    first, again = scene(cat, 7, **settings), scene(cat, 7, **settings)
    assert np.array_equal(first.image, again.image)
    assert first.labels == again.labels


# --- settings ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("make", "match"),
    [
        (lambda: Players(count=(3, 1)), "count must be"),
        (lambda: Players(styled=1.5), "styled is a share"),
        (lambda: Players(climbing=-0.1), "climbing is a share"),
        (lambda: Own(DRESSED, " "), "needs a name"),
        (lambda: Own(DRESSED, "Ours", share=2.0), "share is a share"),
    ],
)
def test_invalid_character_settings_are_refused(
    make: Callable[[], object], match: str
) -> None:
    with pytest.raises(ValueError, match=match):
        make()


def test_an_outfit_that_composes_in_no_pose_is_refused(cat: Catalogue) -> None:
    broken = Own(
        Outfit(face=FACE_ID, hair=HAIR_ID, coat=COAT_ID, weapon=WEAPON_ID + 99),
        "Ours",
        share=1.0,
    )
    with pytest.raises(LookupError):
        scene(cat, own=broken)
