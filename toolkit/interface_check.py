"""Check the synthetic interface against a frame set's real UI, numerically.

    python toolkit/interface_check.py [--tag v3] [--size 1920x1080]

How `game_data.scenes.interface` was measured, and how to measure it again.
For the frames of one client size in a frame set (`tests/frames/<tag>.json`,
the frames under `[Frames] Root`), it prints:

1. **The static UI**: the pixels equal on at least 90% of the frames, taken
   across every map, as boxes. Only the UI stays put while the maps change.
2. **The interface's fixed parts against them**: the interface drawn at that
   client size twice, with two seeds, keeps the pixels both draws share (the
   sprites, not the made-up numbers, names, icons or lines). Of those that are
   opaque and static, the share whose colour is the frames' to 2 levels, per
   element. The minimap is checked frame by frame instead, at the frame's map
   and its labelled `feet`: its frame pieces and map area, the banner's text
   left out (it's drawn in a stand-in font).

It prints only counts and shares, never pixels: the frames show other
players' names and chat. Needs the frame set (`scripts/fetch_frames.py`) and
an extraction; no client, and it sends no input.
"""

import argparse
import json
from pathlib import Path

import cv2
import numpy as np

from game_data.catalogue import Catalogue
from game_data.config import FRAMES, REPO
from game_data.render import Images
from game_data.scenes.interface import (
    ELEMENTS,
    MINIMAP_HEIGHT,
    Interface,
    InterfaceSprites,
    draw_interface,
)

STATIC_SHARE = 0.9
SAMPLE = 8
"""Frames taken per map for the static UI."""
TOLERANCE = 2


def frames_of(tag: str, size: tuple[int, int]) -> list[dict[str, object]]:
    labels = json.loads((REPO / "tests" / "frames" / f"{tag}.json").read_text())
    return [
        entry
        for entry in labels["frames"]
        if tuple(entry["client_size"]) == size
        and entry["expect"].get("map_id", {}).get("status") == "read"
    ]


def static_ui(
    root: Path, frames: list[dict[str, object]]
) -> tuple[np.ndarray, np.ndarray]:
    by_map: dict[int, list[str]] = {}
    for entry in frames:
        by_map.setdefault(entry["expect"]["map_id"]["value"], []).append(entry["file"])
    picked = [
        name
        for names in by_map.values()
        for name in names[:: max(1, len(names) // SAMPLE)][:SAMPLE]
    ]
    stack = np.stack([cv2.imread(str(root / name))[:, :, ::-1] for name in picked])
    reference = np.median(stack, axis=0).astype(np.uint8)
    share = (stack == reference[None]).all(axis=3).mean(axis=0)
    print(f"static UI: {len(picked)} frames of {len(by_map)} maps")
    return reference, share >= STATIC_SHARE


def boxes(mask: np.ndarray) -> None:
    _, _, stats, _ = cv2.connectedComponentsWithStats(
        cv2.dilate(mask.astype(np.uint8), np.ones((9, 9), np.uint8))
    )
    for n in np.argsort(-stats[:, 4])[1:6]:
        x, y, w, h, _ = stats[n]
        real = mask[y : y + h, x : x + w]
        ys, xs = np.nonzero(real)
        if len(xs) < 50:
            continue
        print(
            f"  x {x + xs.min()}..{x + xs.max()}, y {y + ys.min()}..{y + ys.max()}: "
            f"{len(xs)} static pixels"
        )


def fixed_parts(
    sprites: InterfaceSprites, interface: Interface, feet: tuple[int, int]
) -> tuple[np.ndarray, np.ndarray, list[tuple[int, int, int, int]]]:
    first, regions = draw_interface(sprites, interface, feet, np.random.default_rng(1))
    second, _ = draw_interface(sprites, interface, feet, np.random.default_rng(2))
    fixed = (first == second).all(axis=2) & (first[..., 3] == 255)
    return first, fixed, regions


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", default="v3")
    parser.add_argument("--size", default="1920x1080")
    args = parser.parse_args()
    width, height = (int(v) for v in args.size.split("x"))
    root = FRAMES / args.tag
    frames = frames_of(args.tag, (width, height))
    reference, static = static_ui(root, frames)
    boxes(static)

    with Catalogue.latest() as cat:
        images = Images(cat.store.images)
        first_map = cat.map(frames[0]["expect"]["map_id"]["value"])
        sprites = InterfaceSprites.read(cat, first_map, images)
        interface = Interface(
            ("status_bar", "quick_slots", "chat"), (width, height), (0, 0)
        )
        drawn, fixed, regions = fixed_parts(sprites, interface, (0, 0))
        equal = (
            np.abs(drawn[..., :3].astype(int) - reference).max(axis=2)
        ) <= TOLERANCE
        print("fixed parts against the static UI:")
        for name, (x0, y0, x1, y1) in regions.items():
            region = (slice(y0, y1), slice(x0, x1))
            checked = fixed[region] & static[region]
            print(
                f"  {name}: {int((equal[region] & checked).sum())} of "
                f"{int(checked.sum())} equal "
                f"({(equal[region] & checked).sum() / max(checked.sum(), 1):.1%}); "
                f"{int(static[region].sum())} static pixels in its region"
            )

        print("minimap, frame by frame (frame pieces and map area):")
        totals: dict[int, list[int]] = {}
        for entry in frames:
            feet = entry["expect"].get("feet", {})
            if feet.get("status") != "read":
                continue
            map_id = entry["expect"]["map_id"]["value"]
            sprites = InterfaceSprites.read(cat, cat.map(map_id), images)
            only = Interface(("minimap",), (width, height), (0, 0))
            drawn, regions = draw_interface(
                sprites,
                only,
                (feet["value"]["x"], feet["value"]["y"]),
                np.random.default_rng(0),
            )
            if not regions:
                continue
            frame = cv2.imread(str(root / entry["file"]))[:, :, ::-1].astype(int)
            x0, y0, x1, y1 = regions["minimap"]
            area = (slice(y0, y1), slice(x0, x1))
            opaque = drawn[area][..., 3] == 255
            opaque[17:60, :] = False  # the banner's text and mark
            canvas = sprites.minimap
            assert canvas is not None
            map_area = np.zeros_like(opaque)
            map_area[72 : 72 + min(canvas.rgba.shape[0], MINIMAP_HEIGHT), 6:-6] = True
            same = (
                np.abs(drawn[area][..., :3].astype(int) - frame[area]).max(axis=2)
                <= TOLERANCE
            ) & opaque
            total = totals.setdefault(map_id, [0, 0, 0, 0, 0])
            total[0] += int((same & ~map_area).sum())
            total[1] += int((opaque & ~map_area).sum())
            total[2] += int((same & map_area).sum())
            total[3] += int((opaque & map_area).sum())
            total[4] += 1
        for map_id, (pieces, pieces_of, inside, inside_of, count) in totals.items():
            print(
                f"  map {map_id}, {count} frames: frame pieces "
                f"{pieces / max(pieces_of, 1):.1%} equal, map area "
                f"{inside / max(inside_of, 1):.1%} (markers included)"
            )
    print("elements:", ", ".join(ELEMENTS))
