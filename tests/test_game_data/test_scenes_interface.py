"""
`game_data.scenes.interface`: the client's UI drawn over a scene, on the
synthetic client of `test_scenes` (its UI is described there).

Most tests lay the interface out for an 800x400 client, so the status bar's
600x20 `backgrnd2` has its point at (100, 380), and scale it to a 200x100
scene, a quarter.
"""

from collections.abc import Iterator, Sequence
from pathlib import Path

import numpy as np
import pytest
from pytest_mock import MockerFixture

from game_data.catalogue import Catalogue, build_catalogue
from game_data.extraction import extract
from game_data.render import Camera, Images
from game_data.scenes import (
    Interface,
    Label,
    Overlay,
    Placement,
    compose,
    compose_scene,
    draw_mobs,
)
from game_data.scenes.interface import (
    BACKDROP_ALPHA,
    COVER_ALPHA,
    LOG_BOTTOM,
    LOG_ROWS,
    QUICK_COLUMNS,
    QUICK_KEY,
    QUICK_ROWS,
    QUICK_SLOT,
    QUICK_STEP,
    ROW_HEIGHT,
    InterfaceSprites,
    draw_interface,
    interface_overlays,
)
from game_data.sprites import SpriteNotFound, Sprites
from tests.test_game_data.test_scenes import (
    BAR_SIZE,
    BLOCK,
    FIELD,
    MINIMAP_SIZE,
    QUICK_OFFSET,
    write_scenes_client,
)

UI_CLIENT = (800, 400)
SCENE = (200, 100)
BAR = ((UI_CLIENT[0] - BAR_SIZE[0]) // 2, UI_CLIENT[1] - BAR_SIZE[1])
PANEL = (BAR[0] + QUICK_OFFSET[0], BAR[1] + QUICK_OFFSET[1])
AREA = (7 + 6, 0 + 72)
"""The minimap's map area: right of `nw` (6 wide), below it (72 high)."""
AREA_WIDTH = 130
"""A 50-wide canvas shows in an area of the least width."""

WHITE = (255, 255, 255)
BLACK = (0, 0, 0)
GREY = (128, 128, 128)
RED = (255, 0, 0)
GREEN = (0, 255, 0)
BLUE = (0, 0, 255)
YELLOW = (255, 255, 0)


@pytest.fixture(scope="module")
def root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    base = tmp_path_factory.mktemp("interface")
    root = base / "store"
    extract(write_scenes_client(base / "Data"), root, catalogue=build_catalogue)
    return root


@pytest.fixture
def cat(root: Path) -> Iterator[Catalogue]:
    with Catalogue.latest(root) as catalogue:
        yield catalogue


@pytest.fixture
def sprites(cat: Catalogue) -> InterfaceSprites:
    return InterfaceSprites.read(cat, cat.map(FIELD), Images(cat.store.images))


def rng(seed: int = 0) -> np.random.Generator:
    return np.random.default_rng(seed)


def ui(
    elements: tuple[str, ...] = ("status_bar", "minimap", "quick_slots", "chat"),
    chat_lines: tuple[int, int] = (0, LOG_ROWS),
) -> Interface:
    return Interface(elements, UI_CLIENT, chat_lines)


def colour(layer: np.ndarray, x: int, y: int) -> tuple[int, int, int]:
    r, g, b = (int(v) for v in layer[y, x, :3])
    return r, g, b


def drawn(
    sprites: InterfaceSprites, interface: Interface, feet: tuple[int, int] = (0, 0)
) -> np.ndarray:
    return draw_interface(sprites, interface, feet, rng())[0]


# --- the settings ------------------------------------------------------------


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"elements": ("status_bar", "hp_bar")}, "no interface element 'hp_bar'"),
        ({"elements": ()}, "elements once each"),
        ({"elements": ("chat", "chat")}, "elements once each"),
        ({"client": (0, 400)}, "must be positive"),
        ({"chat_lines": (3, 2)}, "chat_lines"),
        ({"chat_lines": (0, LOG_ROWS + 1)}, f"at most {LOG_ROWS} lines"),
    ],
)
def test_an_interface_is_checked_when_made(
    values: dict[str, tuple[int, ...] | tuple[str, ...]], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        Interface(**values)  # pyright: ignore[reportArgumentType]


def test_the_default_interface_draws_every_element_for_a_1920_by_1080_client() -> None:
    interface = Interface()

    assert interface.elements == ("status_bar", "minimap", "quick_slots", "chat")
    assert interface.client == (1920, 1080)
    assert interface.chat_lines == (0, LOG_ROWS)


def test_a_missing_ui_sprite_is_refused_naming_it(
    cat: Catalogue, mocker: MockerFixture
) -> None:
    mocker.patch.object(
        Sprites, "canvas", side_effect=SpriteNotFound("UI/StatusBar.img/backgrnd2")
    )

    with pytest.raises(ValueError, match="lacks a UI sprite: UI/StatusBar.img"):
        InterfaceSprites.read(cat, cat.map(FIELD), Images(cat.store.images))


# --- the layout, at the client's size ----------------------------------------


def test_the_status_bar_is_centred_on_the_clients_bottom_edge(
    sprites: InterfaceSprites,
) -> None:
    layer, regions = draw_interface(
        sprites, ui(elements=("status_bar",)), (0, 0), rng()
    )

    assert regions == {
        "status_bar": (BAR[0], BAR[1], BAR[0] + BAR_SIZE[0], UI_CLIENT[1])
    }
    assert colour(layer, BAR[0], BAR[1]) == WHITE
    assert colour(layer, BAR[0] + BAR_SIZE[0] - 1, UI_CLIENT[1] - 1) == WHITE
    assert layer[BAR[1] - 1, BAR[0], 3] == 0
    assert layer[BAR[1], BAR[0] - 1, 3] == 0


def test_the_status_bar_parts_are_drawn_from_its_point_by_their_origins(
    sprites: InterfaceSprites,
) -> None:
    """`canvas:backgrnd1`'s origin is (-5, -2); `canvas:gaugeLabel`'s (-400, -2)."""
    layer = drawn(sprites, ui(elements=("status_bar",)))

    assert colour(layer, BAR[0] + 5, BAR[1] + 17) == GREY
    assert colour(layer, BAR[0] + 4, BAR[1] + 17) == WHITE
    assert colour(layer, BAR[0] + 400, BAR[1] + 2) == (0, 255, 0)


def test_the_hp_gauge_is_drawn_to_a_share_of_its_width(
    sprites: InterfaceSprites,
) -> None:
    """The HP gauge is 20 wide at (-100, -12): its first column always shows."""
    widths = set()
    for seed in range(20):
        layer = draw_interface(
            sprites, ui(elements=("status_bar",)), (0, 0), rng(seed)
        )[0]
        row = layer[BAR[1] + 13, BAR[0] + 100 : BAR[0] + 120, :3]
        widths.add(int((row == RED).all(axis=1).sum()))

    assert min(widths) >= 3
    assert max(widths) <= 20
    assert len(widths) > 5


def test_the_quick_slots_panel_is_at_the_bars_point_plus_its_offset(
    sprites: InterfaceSprites,
) -> None:
    _, regions = draw_interface(sprites, ui(elements=("quick_slots",)), (0, 0), rng())

    assert regions == {
        "quick_slots": (PANEL[0], PANEL[1], PANEL[0] + 151, PANEL[1] + 114)
    }


def test_every_quick_slot_has_a_key_label_on_its_grid(
    sprites: InterfaceSprites,
) -> None:
    layer = drawn(sprites, ui(elements=("quick_slots",)))

    for row in range(QUICK_ROWS):
        for column in range(QUICK_COLUMNS):
            x = PANEL[0] + QUICK_SLOT[0] + QUICK_STEP[0] * column + QUICK_KEY[0]
            y = PANEL[1] + QUICK_SLOT[1] + QUICK_STEP[1] * row + QUICK_KEY[1]
            assert colour(layer, x, y) == RED
            assert colour(layer, x + 5, y + 5) == RED


def test_an_empty_chat_is_its_half_opaque_backdrop(sprites: InterfaceSprites) -> None:
    layer = drawn(sprites, ui(elements=("chat",), chat_lines=(0, 0)))

    middle = layer[BAR[1] - 40, BAR[0] + 300]
    assert tuple(int(v) for v in middle) == (0, 0, 0, BACKDROP_ALPHA)


def test_the_chat_draws_its_lines_from_the_bottom_row_up(
    sprites: InterfaceSprites,
) -> None:
    for lines in (1, 3, LOG_ROWS):
        layer = drawn(sprites, ui(elements=("chat",), chat_lines=(lines, lines)))
        written = []
        for row in range(LOG_ROWS):
            top = BAR[1] + LOG_BOTTOM - ROW_HEIGHT * (row + 1)
            band = layer[top : top + ROW_HEIGHT, BAR[0] + 11 : BAR[0] + 552]
            written.append(bool((band[..., 3] == 255).any()))

        assert written == [True] * lines + [False] * (LOG_ROWS - lines)


def test_the_minimap_frames_its_maps_canvas_centred_in_the_least_width(
    sprites: InterfaceSprites,
) -> None:
    """The 50x20 grey canvas, centred in a 130-wide area over its black
    centre piece: 40 columns of black either side."""
    layer, regions = draw_interface(sprites, ui(elements=("minimap",)), (0, 0), rng())

    width, height = MINIMAP_SIZE
    assert regions == {
        "minimap": (7, 0, AREA[0] + AREA_WIDTH + 6, AREA[1] + height + 15)
    }
    assert colour(layer, AREA[0] + 39, AREA[1] + 2) == BLACK
    assert colour(layer, AREA[0] + 40, AREA[1] + 2) == GREY
    assert colour(layer, AREA[0] + 40 + width - 1, AREA[1] + 2) == GREY
    assert colour(layer, AREA[0] + 40 + width, AREA[1] + 2) == BLACK
    assert colour(layer, 7, 0) == WHITE


def test_the_minimap_marks_us_npcs_and_portals(sprites: InterfaceSprites) -> None:
    """At `mag` 4 and centre (0, 0), a canvas pixel is 16 virtual ones. Feet at
    (320, 160) put our marker's origin at canvas (20, 4), 6 rows above them;
    the NPC at (200, 250) is centred on (12, 15), the portal at (580, 150) on
    (36, 9)."""
    layer = drawn(sprites, ui(elements=("minimap",)), feet=(320, 160))

    left = AREA[0] + 40
    assert colour(layer, left + 20, AREA[1] + 4) == YELLOW
    assert colour(layer, left + 18, AREA[1] + 2) == YELLOW
    assert colour(layer, left + 12, AREA[1] + 15) == GREEN
    assert colour(layer, left + 36, AREA[1] + 9) == BLUE


def test_a_map_with_no_minimap_draws_none(cat: Catalogue) -> None:
    small = cat.map(201)
    sprites = InterfaceSprites.read(cat, small, Images(cat.store.images))

    layer, regions = draw_interface(sprites, ui(elements=("minimap",)), (0, 0), rng())

    assert regions == {}
    assert not layer[..., 3].any()


# --- on the scene ------------------------------------------------------------


def test_the_interface_is_scaled_to_the_scene_one_overlay_per_element(
    sprites: InterfaceSprites,
) -> None:
    overlays = interface_overlays(sprites, ui(), (0, 0), SCENE, rng())

    assert len(overlays) == 4
    assert [overlay.cover for overlay in overlays] == [1, 1, 1, COVER_ALPHA]
    bar = overlays[0]
    assert bar.left <= BAR[0] // 4 <= bar.left + 1
    assert bar.top <= BAR[1] // 4 <= bar.top + 1
    assert bar.left + bar.pixels.shape[1] >= (BAR[0] + BAR_SIZE[0]) // 4
    middle = bar.pixels[-2, bar.pixels.shape[1] // 2]
    assert tuple(int(v) for v in middle) == (*GREY, 255)


@pytest.mark.parametrize("size", [(200, 150), (1000, 500)])
def test_a_scene_of_another_aspect_or_larger_than_the_client_is_refused(
    sprites: InterfaceSprites, size: tuple[int, int]
) -> None:
    with pytest.raises(ValueError, match="can't show the UI"):
        interface_overlays(sprites, ui(), (0, 0), size, rng())


def test_an_interface_laid_out_for_the_scenes_size_is_drawn_1_to_1(
    sprites: InterfaceSprites,
) -> None:
    layer = drawn(sprites, ui(elements=("status_bar",)))
    (overlay,) = interface_overlays(
        sprites, ui(elements=("status_bar",)), (0, 0), UI_CLIENT, rng()
    )

    region = layer[overlay.top :, overlay.left : overlay.left + overlay.pixels.shape[1]]
    assert np.array_equal(overlay.pixels, region[: overlay.pixels.shape[0]])


def block(cat: Catalogue, x: int, y: int) -> Placement:
    """A 10x10 Block standing at view pixel `(x, y)`."""
    return Placement(cat.mob(BLOCK), "stand", 0, x, y, False)


def labels(
    cat: Catalogue, placements: Sequence[Placement], overlays: Sequence[Overlay]
) -> tuple[Label | None, ...]:
    view = np.zeros((SCENE[1], SCENE[0], 3), dtype=np.uint8)
    return draw_mobs(view, placements, Images(cat.store.images), overlays)


def test_a_mob_under_the_status_bar_is_covered_and_one_half_under_it_half(
    cat: Catalogue, sprites: InterfaceSprites
) -> None:
    """The bar covers the scene from row 95 down (380 / 4). A 10x10 block
    standing at 100 is under it for its bottom 5 rows; at 105, wholly."""
    overlays = interface_overlays(
        sprites, ui(elements=("status_bar",)), (0, 0), SCENE, rng()
    )

    half, whole, clear = labels(
        cat, [block(cat, 60, 100), block(cat, 90, 105), block(cat, 120, 60)], overlays
    )

    assert half is not None
    assert whole is not None
    assert clear is not None
    assert half.visible == pytest.approx(0.5, abs=0.11)
    assert whole.visible == 0
    assert clear.visible == 1


def test_a_mob_behind_the_chats_backdrop_is_still_seen(
    cat: Catalogue, sprites: InterfaceSprites
) -> None:
    """The log's backdrop spans the scene from about (26, 71) to (163, 96)."""
    overlays = interface_overlays(
        sprites, ui(elements=("chat",), chat_lines=(0, 0)), (0, 0), SCENE, rng()
    )

    (label,) = labels(cat, [block(cat, 80, 88)], overlays)

    assert label is not None
    assert label.visible == 1


def test_a_mob_behind_the_minimaps_translucent_area_is_covered(
    cat: Catalogue, sprites: InterfaceSprites
) -> None:
    """The real map area is translucent (its centre piece is 47% opaque), so
    the minimap's overlay is made so here, alpha 100, under `COVER_ALPHA`: it
    hides the Block all the same. Only the chat's backdrop is see-through."""
    overlays = interface_overlays(
        sprites, ui(elements=("minimap",)), (0, 0), SCENE, rng()
    )
    (minimap,) = overlays
    see_through = minimap.pixels.copy()
    see_through[..., 3] = np.minimum(see_through[..., 3], 100)
    translucent = Overlay(see_through, minimap.left, minimap.top, minimap.cover)

    (label,) = labels(cat, [block(cat, 20, 15)], [translucent])

    assert label is not None
    assert label.visible == 0


def test_compose_scene_draws_the_interface_last_over_everything(
    cat: Catalogue, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ground (250) is at the view's row 100, so the Block and the Crab
    stand in the bar's rows (95 down)."""
    camera = Camera(0, 150, *SCENE)
    monkeypatch.setattr(compose, "_scene_camera", lambda *_: (camera, None))
    seen: list[Sequence[Overlay]] = []
    draw = compose._draw

    def recording(
        view: np.ndarray,
        sprites: Sequence[compose._Sprite],
        overlays: Sequence[Overlay],
    ) -> tuple[Label | None, ...]:
        seen.append(overlays)
        return draw(view, sprites, overlays)

    monkeypatch.setattr(compose, "_draw", recording)

    scene = compose_scene(
        cat, FIELD, rng(), client=SCENE, fill=(1.0, 1.0), interface=ui()
    )

    *_, bar, _, _, _ = seen[0]
    assert [o.cover for o in seen[0]][-4:] == [1, 1, 1, COVER_ALPHA]
    assert any(label.visible < 1 for label in scene.labels)
    height, width = bar.pixels.shape[:2]
    under = scene.image[bar.top : bar.top + height, bar.left : bar.left + width]
    opaque = bar.pixels[..., 3] == 255
    assert np.array_equal(under[opaque], bar.pixels[..., :3][opaque])


def test_no_interface_is_drawn_unless_asked_for(cat: Catalogue) -> None:
    plain = compose_scene(cat, FIELD, rng(3), client=SCENE)
    with_ui = compose_scene(cat, FIELD, rng(3), client=SCENE, interface=ui())

    assert not np.array_equal(plain.image, with_ui.image)
    assert np.array_equal(plain.image[:60, 60:140], with_ui.image[:60, 60:140])


def test_the_same_seed_gives_the_same_scene_with_its_interface(
    cat: Catalogue,
) -> None:
    def scenes(seed: int) -> list[tuple[bytes, tuple[Label, ...]]]:
        generator = rng(seed)
        return [
            (scene.image.tobytes(), scene.labels)
            for scene in (
                compose_scene(
                    cat,
                    FIELD,
                    generator,
                    client=SCENE,
                    fill=(1.0, 1.0),
                    interface=ui(chat_lines=(2, 6)),
                )
                for _ in range(3)
            )
        ]

    first = scenes(7)

    assert scenes(7) == first
    assert scenes(8) != first


def test_the_minimap_marks_the_feet_the_camera_follows(
    cat: Catalogue, monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture
) -> None:
    camera = Camera(0, 150, *SCENE)
    monkeypatch.setattr(compose, "_scene_camera", lambda *_: (camera, (123, 250)))
    spy = mocker.spy(compose, "interface_overlays")

    compose_scene(cat, FIELD, rng(), client=SCENE, fill=(1.0, 1.0), interface=ui())

    assert spy.call_args.args[2] == (123, 250)
