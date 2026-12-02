"""
Live object detection viewer: run a YOLO model on the client, continuously.

It copies the client's area of the screen (Desktop Duplication, as the bot
does), runs the model on every copy and shows the detections in a window, until
you press `q` or Esc, close the window, or Ctrl+C the terminal. Confidence and
IOU have sliders in the window. It sends no input.

    python toolkit/live_detector.py
    python toolkit/live_detector.py --model data/models/production/Bubbling_final

`--model` is a model folder (`<folder>/weights/best.pt`, classes from its
`recipe.json`) or a weights file. Desktop Duplication copies what is on the
screen, so the viewer opens on a monitor other than the client's when there is
one: a viewer lying over the client would be copied, and detected, too.

Needs the MapleStory client open on the primary monitor and `ultralytics`.
"""

import argparse
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cv2
import numpy as np
import torch
import win32api
from ultralytics import YOLO

from botting.screen.capture import frame_source
from maple.screen.client import find_client
from ml_training.model_manager.recording import resolve_model

MODEL_PATH = "ml_training/data/models/production/10003061"
WINDOW = "Live detection (q or Esc to quit)"
FONT = cv2.FONT_HERSHEY_SIMPLEX


def main() -> None:
    parser = argparse.ArgumentParser(description="Run a YOLO model live on the client.")
    parser.add_argument(
        "--model",
        default=MODEL_PATH,
        help=f"model folder or weights file (default: {MODEL_PATH})",
    )
    parser.add_argument("--conf", type=float, default=0.5, help="initial confidence")
    parser.add_argument("--iou", type=float, default=0.45, help="initial NMS IOU")
    args = parser.parse_args()

    if not Path(args.model).exists():
        sys.exit(f"Model not found: {args.model}")
    weights, name, _classes = resolve_model(args.model)
    device = 0 if torch.cuda.is_available() else "cpu"
    model = YOLO(str(weights), task="detect")
    print(f"Model {name} ({weights}) on {'GPU' if device == 0 else 'CPU'}")
    print(f"Classes: {', '.join(model.names[i] for i in sorted(model.names))}")

    handle = find_client()
    source = frame_source()
    _open_window(source.grab(handle).client_size, args.conf, args.iou)
    print("Running: q or Esc in the window, closing it, or Ctrl+C here stops it.")

    shown, started, fps = 0, time.monotonic(), 0.0
    try:
        while True:
            frame = source.grab(handle)
            conf = max(cv2.getTrackbarPos("conf %", WINDOW), 1) / 100
            iou = max(cv2.getTrackbarPos("iou %", WINDOW), 1) / 100
            if frame.pixels.size == 0:
                view = np.zeros((360, 640, 3), np.uint8)
                count = 0
            else:
                (result,) = model(
                    frame.pixels, conf=conf, iou=iou, device=device, verbose=False
                )
                view, count = result.plot(), len(result.boxes)

            shown += 1
            elapsed = time.monotonic() - started
            if elapsed >= 1.0:
                fps, shown, started = shown / elapsed, 0, time.monotonic()
            status = (
                f"{fps:4.1f} fps | {count} detected | conf {conf:.2f} iou {iou:.2f}"
            )
            _label(view, status, 0)
            if not frame.ok:
                _label(view, frame.reason, 1)
            cv2.imshow(WINDOW, view)

            key = cv2.waitKey(1) & 0xFF
            if key in (ord("q"), 27):
                break
            if cv2.getWindowProperty(WINDOW, cv2.WND_PROP_VISIBLE) < 1:
                break
    except KeyboardInterrupt:
        pass
    finally:
        cv2.destroyAllWindows()


def _open_window(client: tuple[int, int], conf: float, iou: float) -> None:
    """
    The viewer, the client's size and shape, on a monitor other than the
    primary one when there is one; shrunk to fit that monitor if it must be.
    """
    cv2.namedWindow(WINDOW, cv2.WINDOW_NORMAL | cv2.WINDOW_KEEPRATIO)
    cv2.createTrackbar("conf %", WINDOW, round(conf * 100), 95, lambda _: None)
    cv2.createTrackbar("iou %", WINDOW, round(iou * 100), 95, lambda _: None)
    width, height = client if client[0] > 0 else (1366, 768)
    for monitor, _dc, _rect in win32api.EnumDisplayMonitors():
        info = win32api.GetMonitorInfo(monitor)
        if not info["Flags"]:  # not the primary monitor, where the client is
            left, top, right, bottom = info["Work"]
            # Room for the title bar and the two sliders under the image.
            scale = min(1.0, (right - left) / width, (bottom - top - 160) / height)
            cv2.resizeWindow(WINDOW, round(width * scale), round(height * scale))
            cv2.moveWindow(WINDOW, left, top)
            return
    print("Only one monitor: keep the viewer off the client, or it detects itself.")
    cv2.resizeWindow(WINDOW, width // 2, height // 2)


def _label(image: np.ndarray, text: str, row: int) -> None:
    y = 40 + row * 40
    cv2.putText(image, text, (12, y), FONT, 1.0, (0, 0, 0), 5, cv2.LINE_AA)
    cv2.putText(image, text, (12, y), FONT, 1.0, (255, 255, 255), 2, cv2.LINE_AA)


if __name__ == "__main__":
    main()
