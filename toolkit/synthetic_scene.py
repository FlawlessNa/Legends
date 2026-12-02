"""Compose one synthetic client screen of a map and save it with its labels.

    python -m toolkit.synthetic_scene "Damp Forest" --seed 42 --out scene.png

Run it to look at what the scene generator draws for a map, with the map's
`configs/synthetic/<map id>.json`, as `synth` draws it. Needs an extraction
(`python -m game_data extract`); no client, and it sends no input.
"""

import argparse
from pathlib import Path

import cv2
import numpy as np

from game_data.catalogue import Catalogue
from game_data.scenes import compose_scene
from ml_training.synthetic.command import (
    compose_settings,
    map_config,
    my_character,
)

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("map", help="a map's name, or its ID")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--out", type=Path, default=Path("scene.png"))
    parser.add_argument("--boxes", action="store_true", help="draw the labels")
    parser.add_argument("--no-occluders", action="store_true")
    parser.add_argument("--no-interface", action="store_true", help="draw no UI")
    args = parser.parse_args()

    with Catalogue.latest() as cat:
        settings = compose_settings(*map_config(cat.map(args.map).id))
        settings["own"] = my_character()
        if args.no_occluders:
            settings |= {"drops": None, "damage": None}
        if args.no_interface:
            settings |= {"interface": None}
        scene = compose_scene(
            cat, args.map, np.random.default_rng(args.seed), **settings
        )

    img = cv2.cvtColor(scene.image, cv2.COLOR_RGB2BGR)
    for label in scene.labels:
        print(label)
        if args.boxes:
            x1, y1, x2, y2 = (int(v) for v in label.box)
            cv2.rectangle(img, (x1, y1), (x2, y2), (0, 255, 0), 1)
            cv2.putText(
                img,
                label.cls,
                (x1, max(y1 - 3, 10)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.4,
                (0, 255, 0),
                1,
            )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    if not cv2.imwrite(str(args.out), img):
        raise SystemExit(f"could not write {args.out}")
    print(f"wrote {args.out.resolve()}")
