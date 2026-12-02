"""Set up our character for synthetic scenes: find items, pick a look, check it.

    python -m toolkit.my_character find "Bronze Koif" "Red Miniskirt"
    python -m toolkit.my_character sheet faces --gender female --colour 0 --out faces.png
    python -m toolkit.my_character sheet skins --out skins.png
    python -m toolkit.my_character poses --out poses.png

`find` prints the items whose in-game name contains each text, with their ID
and slot, from the client's `String/Eqp.img`: only those the player composer
can draw. `sheet` draws the choices a player names by look rather than by
name: `skins` (our outfit on each skin), `faces` and `hairs` (heads, each
labelled with its ID and name), filtered by `--gender` and `--colour` (a
face's colour is its ID's hundreds digit, a hair's its last digit). `poses`
draws our outfit in every pose it's composed in, two frames each, with our
name tag, for the player to confirm.

Our outfit is `configs/synthetic/my_character.json` (`ml_training synth`'s
own-character file); `sheet faces` and `sheet hairs` draw it too, weapon and
shield aside, so a face is seen under the cap it will wear. Needs an extraction; no client, and it sends
no input. The images show our name: keep them out of commits.
"""

import argparse
import sys
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import cv2
import numpy as np
from numpy.typing import NDArray

from game_data.catalogue import Catalogue
from game_data.scenes import Outfit, Wardrobe
from game_data.scenes.players import SKINS, slot_of
from ml_training.synthetic.command import my_character

STRINGS = "String/Eqp.img"
ZOOM = 3
BACKDROP = 235
GENDERS = {"male": 0, "female": 1}
"""A face's or hair's gender: its ID's thousands digit (`20xxx` male faces)."""


def names(wardrobe: Wardrobe) -> dict[int, str]:
    """Every item, face and hair the client names, by ID."""
    found: dict[int, str] = {}

    def walk(node: object) -> Iterator[tuple[str, object]]:
        for key, child in node.children():  # type: ignore[attr-defined]
            yield key, child
            if not key.isdigit():
                yield from walk(child)

    for key, child in walk(wardrobe.tree(STRINGS)):
        name = child.get("name") if key.isdigit() else None  # type: ignore[attr-defined]
        if name is not None and name.value is not None:
            found[int(key)] = str(name.value)
    return found


def drawable(wardrobe: Wardrobe, item: int) -> str | None:
    """The slot the composer draws `item` in, or `None`."""
    try:
        slot = slot_of(item)
    except ValueError:
        return None
    return slot if item in wardrobe.pieces(slot) else None


def find(wardrobe: Wardrobe, texts: list[str], slot: str | None) -> None:
    named = names(wardrobe)
    for text in texts:
        print(f"{text!r}:")
        hits = [
            (item, found, name)
            for item, name in sorted(named.items())
            if text.casefold() in name.casefold()
            and (found := drawable(wardrobe, item)) is not None
            and (slot is None or found == slot)
        ]
        for item, found, name in hits:
            print(f"  {item:>8}  {found:<15} {name}")
        if not hits:
            print("  nothing the composer draws")


def on_backdrop(rgba: NDArray[np.uint8], zoom: int = ZOOM) -> NDArray[np.uint8]:
    alpha = rgba[..., 3:4].astype(float) / 255
    rgb = rgba[..., :3].astype(float) * alpha + BACKDROP * (1 - alpha)
    bgr = cv2.cvtColor(rgb.astype(np.uint8), cv2.COLOR_RGB2BGR)
    return cv2.resize(bgr, None, fx=zoom, fy=zoom, interpolation=cv2.INTER_NEAREST)


def cell(
    image: NDArray[np.uint8], size: tuple[int, int], label: str
) -> NDArray[np.uint8]:
    """`image` on a `size` cell, feet down and centred, `label` under it."""
    width, height = size
    out = np.full((height + 30, width, 3), BACKDROP, np.uint8)
    h, w = min(image.shape[0], height), min(image.shape[1], width)
    top, left = height - h, (width - w) // 2
    out[top : top + h, left : left + w] = image[:h, :w]
    cv2.putText(
        out, label[:28], (6, height + 22), cv2.FONT_HERSHEY_SIMPLEX, 0.5,
        (20, 20, 20), 1, cv2.LINE_AA,
    )  # fmt: skip
    return out


def grid(cells: list[NDArray[np.uint8]], columns: int) -> NDArray[np.uint8]:
    blank = np.full_like(cells[0], BACKDROP)
    rows = [cells[i : i + columns] for i in range(0, len(cells), columns)]
    rows[-1] = rows[-1] + [blank] * (columns - len(rows[-1]))
    return np.vstack([np.hstack(row) for row in rows])


def outfit_and_name() -> tuple[Outfit, str | None]:
    """Our outfit and name, or a bare one before the file exists."""
    ours = my_character()
    return (Outfit(), None) if ours is None else (ours.outfit, ours.name)


def stance(outfit: Outfit) -> str:
    return outfit.poses()[0]


def sheet(
    wardrobe: Wardrobe, kind: str, gender: str | None, colour: int | None
) -> NDArray[np.uint8]:
    outfit, name = outfit_and_name()
    if kind == "skins":
        cells = [
            cell(
                on_backdrop(wardrobe.compose(replace(outfit, skin=skin), stance(outfit), 0, name=name).pixels),
                (300, 330), f"skin {skin}",
            )
            for skin in SKINS
        ]  # fmt: skip
        return grid(cells, len(SKINS))
    named = names(wardrobe)
    slot = "face" if kind == "faces" else "hair"
    cells = []
    for item in wardrobe.pieces(slot):
        if gender is not None and item // 1000 % 10 != GENDERS[gender]:
            continue
        shade = item // 100 % 10 if slot == "face" else item % 10
        if colour is not None and shade != colour:
            continue
        look = replace(
            outfit, weapon=None, weapon_type=None, shield=None, **{slot: item}
        )
        if slot == "hair":
            look = replace(look, cap=None)
        try:
            player = wardrobe.compose(look, stance(look), 0)
        except LookupError:
            continue  # a piece without that frame: not one to pick
        x1, y1, x2, _ = player.box
        head = player.pixels[max(0, y1 - 6) : y1 + 40, max(0, x1 - 6) : x2 + 6]
        cells.append(
            cell(on_backdrop(head, 4), (220, 190), f"{item} {named.get(item, '')}")
        )
    if not cells:
        sys.exit(f"no {kind} match those filters")
    return grid(cells, 8)


def poses(wardrobe: Wardrobe) -> NDArray[np.uint8]:
    ours = my_character()
    if ours is None:
        sys.exit("no configs/synthetic/my_character.json yet: write it first")
    cells = []
    for index, action in enumerate(ours.outfit.poses()):
        for frame in range(min(2, wardrobe.frames(ours.outfit, action))):
            flip = (index + frame) % 2 == 1
            player = wardrobe.compose(
                ours.outfit, action, frame, name=ours.name, tag=ours.tag, flip=flip
            )
            cells.append(
                cell(on_backdrop(player.pixels), (300, 330), f"{action} {frame}")
            )
    return grid(cells, 6)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    finder = commands.add_parser("find", help="items whose name contains each text")
    finder.add_argument("texts", nargs="+")
    finder.add_argument("--slot", help="only this slot, such as cap or weapon")
    sheets = commands.add_parser("sheet", help="draw the choices of a look")
    sheets.add_argument("kind", choices=("skins", "faces", "hairs"))
    sheets.add_argument("--gender", choices=tuple(GENDERS))
    sheets.add_argument("--colour", type=int, choices=range(10))
    sheets.add_argument("--out", type=Path, required=True)
    poser = commands.add_parser("poses", help="our outfit in every pose")
    poser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()

    with Catalogue.latest() as cat, Wardrobe(cat) as wardrobe:
        if args.command == "find":
            find(wardrobe, args.texts, args.slot)
            return
        if args.command == "sheet":
            image = sheet(wardrobe, args.kind, args.gender, args.colour)
        else:
            image = poses(wardrobe)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(args.out), image)
        print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
