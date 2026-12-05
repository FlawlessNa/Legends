"""
Base classes for in-game visuals.
Contains methods for reading text, detecting colors or images in the game window.
"""

import functools
import logging
import os
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Sequence
from types import ModuleType
from typing import Any, ClassVar

import cv2
import numpy as np
import torch.cuda
from cv2.typing import MatLike
from numpy import dtype, generic, ndarray
from ultralytics import YOLO
from ultralytics.engine.results import Results

from botting.telemetry import emit_event
from botting.telemetry_events import DETECTION_PASS, DetectionPassPayload
from botting.utilities import Box, find_image, group_rectangles, take_screenshot
from paths import ROOT

logger = logging.getLogger(__name__)


@functools.cache
def _tesseract() -> ModuleType:
    """
    `pytesseract`, pointed at the configured executable: imported, and set, on
    first use. Nothing else imports it, so a bot whose readers don't OCR never
    loads it.
    """
    import pytesseract

    from paths import TESSERACT

    pytesseract.pytesseract.tesseract_cmd = TESSERACT
    return pytesseract


class InGameBaseVisuals(ABC):
    """
    Base class for in-game visuals.
    Should be used for any on-screen component that is "fixed" in game,
    meaning that it will always be in the same position.
    """

    @abstractmethod
    def _preprocess_img(self, image: np.ndarray) -> np.ndarray:
        """
        For visuals that may contain characters, this method can be defined to preprocess
        the image before it is passed to pytesseract.
        Otherwise, it can be defined for enhancing detection of objects.
        :param image: The image to process.
        :return: Processed image.
        """

    def read_from_box(
        self,
        handle: int,
        box: Box,
        config: str | None = None,
        confidence_level: int = 15,
    ) -> str:
        """
        Takes a screenshot of the provided region (box) in the window associated
        to the handle, and reads text from it.
        :param handle: The handle to the game client window.
        :param box: A box defining the on-screen area to read from.
        :param config: Any additional configuration for pytesseract, which may
         improve its accuracy. If not provided, box.config is used.
        :param confidence_level: The minimum confidence level for a character
         to be considered valid. Defaults to 15 (this is quite low).
        :return: string read by pytesseract.
        """
        img = take_screenshot(handle, box)
        if config is None:
            config = box.config
        return self.read_from_img(img, config, confidence_level)

    def read_from_img(
        self, image: np.ndarray, config: str | None = None, confidence_level: int = 15
    ) -> str:
        """
        Reads text from a pre-processed image by passing it into pytesseract.
        :param image: The raw image to read from.
        :param config: Any additional config for pytesseract, for improved accuracy.
        :param confidence_level: The minimum confidence level for a character
         to be considered valid. Defaults to 15 (this is quite low).
        :return:
        """
        img = self._preprocess_img(image)
        pytesseract = _tesseract()
        result = pytesseract.image_to_data(
            img, lang="eng", config=config or "", output_type=pytesseract.Output.DICT
        )
        filtered_res = [
            result["text"][i]
            for i in range(len(result["text"]))
            if int(result["conf"][i]) >= confidence_level
        ]
        return " ".join(filtered_res)

    @staticmethod
    def _color_detection(
        detection_img: np.ndarray,
        color: tuple[tuple, tuple],
        pixel_threshold: int = 0,
    ) -> bool:
        """
        Detects a color in an image.
        :param detection_img: Image in which to detect the color.
        :param color: Lower and upper bounds for the color to be detected.
        :param pixel_threshold: Amount of pixels that need to be detected for the
         color to be considered present. Defaults to 0.
        :return: Whether the color was detected or not, based on the pixel threshold.
        """
        detection_array = cv2.inRange(detection_img, *color)
        return bool(np.count_nonzero(detection_array) > pixel_threshold)

    @staticmethod
    def _needle_detection(
        detection_img: np.ndarray,
        needle_img: np.ndarray,
        threshold: float = 0.99,
        method: int = cv2.TM_CCORR_NORMED,
    ) -> bool:
        """
        Detects a needle image in a haystack image.
        :param detection_img: Image in which to detect the needle.
        :param needle_img: Image to be detected.
        :param threshold: Threshold for the detection. Defaults to 0.99.
        :return: Whether the needle was detected or not, based on the threshold.
        """
        res = cv2.matchTemplate(detection_img, needle_img, method)
        return bool(np.max(res) > threshold)

    @staticmethod
    def _apply_contour_detection(
        image: np.ndarray,
        **kwargs: Any,  # noqa: ANN401
    ) -> Sequence[ndarray | ndarray[Any, dtype[generic]] | Any]:
        contours, _ = cv2.findContours(image, **kwargs)
        return contours

    @staticmethod
    def _apply_bounding_rectangles(
        contours: Sequence[MatLike],
        **kwargs: object,
    ) -> list[Sequence[int]]:
        return [cv2.boundingRect(cnt) for cnt in contours]

    @staticmethod
    def _apply_rectangle_grouping(
        rects: list[Sequence[int]],
        **kwargs: Any,  # noqa: ANN401
    ) -> Sequence[Sequence[int]]:
        # `groupThreshold` is spelled OpenCV's way in character_detection.ini,
        # so it is translated here rather than churning everyone's config.
        if "groupThreshold" in kwargs:
            kwargs["group_threshold"] = kwargs.pop("groupThreshold")
        return list(group_rectangles(rects, **kwargs)[0])

    @staticmethod
    def _apply_convex_hull(contour: MatLike, **kwargs: Any) -> MatLike:  # noqa: ANN401
        return cv2.convexHull(contour, **kwargs)

    @staticmethod
    def _apply_color_filtering(
        image: np.ndarray,
        lower: Sequence[int],
        upper: Sequence[int],
    ) -> np.ndarray:
        return cv2.inRange(image, np.array(lower), np.array(upper))

    def _apply_hsv_filtering(
        self,
        image: np.ndarray,
        lower: Sequence[int],
        upper: Sequence[int],
    ) -> np.ndarray:
        hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
        return self._apply_color_filtering(hsv, lower, upper)

    def _apply_template_matching(
        self,
        image: np.ndarray,
        template: np.ndarray,
        threshold: float,
    ) -> np.ndarray:
        raise NotImplementedError


class InGameToggleableVisuals(InGameBaseVisuals, ABC):
    """
    Base class for in-game visuals that can be toggled on and off
     (usually through a key press or mouse click).
    """

    @abstractmethod
    def is_displayed(self, handle: int, image: np.ndarray | None = None) -> bool:
        """
        Checks whether the visual is currently displayed on screen.
        Must be implemented for each subclass.
        This can be done through color detection, image detection, or custom methods.
        :param handle: Handle to the game client.
        :param image: If provided, use this image.
        :return: Whether the visual is currently displayed on screen.
        Note that if the visual is obstructed (by cursor or other object),
         this method may fail.
        """


class InGameDynamicVisuals(InGameToggleableVisuals, ABC):
    """
    Base class for a visual that is dynamic, meaning it can be moved around the screen.
    Subclasses should define a needle image (saved in the assets/ folder)
     used for detection.
    The needle image can be only a small portion of the visual,
     as long as it is unique enough to be detected only once.
    The detection is made through templateMatching.
     If the visual is obstructed, it may not be properly detected.
    """

    _menu_icon_detection_needle: np.ndarray

    @classmethod
    def _menu_icon_position(
        cls, handle: int, client_img: np.ndarray | None = None
    ) -> Box | None:
        """
        Use the detection image to find the menu icon position.
        Child classes can use the result of this method to pinpoint the entire visual.
        :param handle: Handle to the game client.
        :param client_img: If provided, use this image.
        Otherwise, a screenshot of the entire client is taken.
        :return: Box coordinates of the menu icon.
        """
        if client_img is None:
            client_img = take_screenshot(handle)
        boxes = find_image(client_img, cls._menu_icon_detection_needle)
        if len(boxes) > 1:
            raise ValueError("More than one menu icon detected")
        elif boxes:
            return boxes.pop()

    def get_abs_box(
        self, handle: int, relative_box: Box, image: np.ndarray | None = None
    ) -> Box | None:
        """
        Returns the absolute box coordinates of the visual. The relative box is
        added to the menu icon position.
        :param handle:
        :param relative_box:
        :param image:
        :return:
        """
        if image is None:
            image = take_screenshot(handle)
        if self.is_displayed(handle, image):
            icon = self._menu_icon_position(handle, image)
            if icon is not None:
                return icon + relative_box
        return None


def _same_args(
    last: tuple[np.ndarray, float] | None, image: np.ndarray, threshold: float
) -> bool:
    """
    Whether `image` and `threshold` are what the last prediction was made from:
    the same array, or one with the same pixels. Compared, never hashed: a
    hash read every byte of the 6 MB frame on each call, a cache hit included
    (about 3 ms, twice a pass, #721), where the same array is answered at once.
    The same array is a hit without a look at its pixels: this relies on frames
    never being written to in place, nor a capture buffer reused.
    """
    if last is None or last[1] != threshold:
        return False
    previous = last[0]
    return previous is image or (
        previous.shape == image.shape
        and previous.dtype == image.dtype
        and bool(np.array_equal(previous, image))
    )


class InGameDetectionVisuals(InGameBaseVisuals, ABC):
    """
    Base class for in-game objects for which a YOLO detection model may be used
    """

    _models: ClassVar[dict] = {}
    detection_model: YOLO | None = None
    _prediction_cache: ClassVar[dict[int, Results]] = {}
    #: What each cache id's prediction was made from: the image (kept, not
    #: hashed) and the threshold.
    _arg_cache: ClassVar[dict[int, tuple[np.ndarray, float] | None]] = {}
    device = torch.device("cuda") if torch.cuda.is_available() else torch.device("cpu")
    if device == torch.device("cpu"):
        logger.warning(
            "No CUDA device found. "
            "Using CPU for detection. Detections will be ~3x slower."
        )
    _model_cls_name: str | None = None
    DEFAULT_THRESHOLD = 0.65
    #: One inference at a time, in the whole process: `run_detection_model`
    #: holds it for its caches, the model call and its `detection.pass`, so a
    #: perception thread and the event loop never interleave in them (#706).
    _detection_lock: ClassVar[threading.Lock] = threading.Lock()

    def __init__(self) -> None:
        self._set_model_for_cls()

    @staticmethod
    def register_cache_id(cache_id: int) -> None:
        """
        Register a cache_id for the prediction cache.
        """
        InGameDetectionVisuals._prediction_cache[cache_id] = None  # pyright: ignore[reportArgumentType]
        InGameDetectionVisuals._arg_cache[cache_id] = None

    @staticmethod
    def register_models(models_path: dict[str, str] | None) -> None:
        """
        Register models based on their path specifications, if not already registered.
        All models are registered to the base class InGameDetectionVisuals.
        ``None`` registers none: a bot that detects nothing needs no model.
        """
        if models_path is None:
            return
        for class_, path in models_path.items():
            if class_ not in InGameDetectionVisuals._models:
                if not os.path.exists(path):
                    path = os.path.join(ROOT, path)
                assert os.path.exists(path), f"Model {path} does not exist."
                model = YOLO(os.path.join(path, "weights/best.pt"), task="detect")
                InGameDetectionVisuals._models[class_] = model

    @classmethod
    def _set_model_for_cls(cls) -> None:
        """
        Returns the model path for the current class.
        """
        if cls.detection_model is None:
            model = cls._get_model_for_cls()
            if model is not None and cls._is_detectable_by_model(model):
                cls.detection_model = model

    @classmethod
    def _get_model_for_cls(cls) -> YOLO | None:
        """
        Returns the model for the current class. If the class name is not in the
        registered models, look for the parent class recursively until found.
        If not found and "All" is in dictionary of models, then use that.
        Otherwise, return None.
        """
        if cls.__name__ in InGameDetectionVisuals._models:
            return InGameDetectionVisuals._models[cls.__name__]
        for parent in cls.__bases__:
            if issubclass(parent, InGameDetectionVisuals):
                return parent._get_model_for_cls()
        if "All" in InGameDetectionVisuals._models:
            return InGameDetectionVisuals._models["All"]
        return None

    @classmethod
    def _is_detectable_by_model(cls, model: YOLO) -> bool:
        """
        Returns whether the model is suitable for detection for the current class.
        """
        if model is None:
            return False
        detectable_classes = model.names.values()
        if cls.__name__.replace(" ", "").replace(".", "") in detectable_classes:
            cls._model_cls_name = cls.__name__
            return True
        else:
            for parent in cls.__bases__:
                if issubclass(parent, InGameDetectionVisuals):
                    return parent._is_detectable_by_model(model)
        return False

    @staticmethod
    def last_plot(cache_id: int) -> np.ndarray | None:
        """
        The last detection result for `cache_id`, drawn over the image it was
        run on (`Results.plot`); `None` before any. Runs no model.
        """
        result = InGameDetectionVisuals._prediction_cache.get(cache_id)
        return None if result is None else result.plot()

    @classmethod
    def run_detection_model(
        cls,
        cache_id: int,
        image: np.ndarray,
        threshold: float | None = None,
    ) -> Results:
        """
        Run the detection model on the image, and cache the result. Nothing is
        drawn: `last_plot` gives the last result drawn, for whoever shows it
        (`maple`'s live view, #693).

        Each call emits `detection.pass` (#699): a cache hit, or the model run's
        time, measured around the call that already returns the result, with no
        device synchronisation added.

        The whole of it holds `_detection_lock`: its caches, the model call and
        the emit, so two threads detect one after the other (#706).
        # TODO - Try to reduce iou for less overlapping.
        """
        with InGameDetectionVisuals._detection_lock:
            return cls._run_detection_model(cache_id, image, threshold)

    @classmethod
    def _run_detection_model(
        cls,
        cache_id: int,
        image: np.ndarray,
        threshold: float | None,
    ) -> Results:
        """`run_detection_model`, its lock held."""
        threshold = threshold or cls.DEFAULT_THRESHOLD
        cached = _same_args(
            InGameDetectionVisuals._arg_cache[cache_id], image, threshold
        )
        elapsed_ms: float | None = None
        if not cached:
            assert cls.detection_model is not None, (
                f"{cls.__name__} has no detection model to run."
            )
            started = time.perf_counter()
            res_list = list(
                cls.detection_model(
                    image,
                    conf=threshold,
                    verbose=False,
                    iou=0.3,
                )
            )
            elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
            assert len(res_list) == 1, (
                f"Expected only one YOLO detection result, got {len(res_list)}."
            )
            result = res_list.pop()
            assert isinstance(result, Results), (
                f"Expected a YOLO Results, got {type(result).__name__}."
            )
            InGameDetectionVisuals._prediction_cache[cache_id] = result
            InGameDetectionVisuals._arg_cache[cache_id] = (image, threshold)
        detected: DetectionPassPayload = {
            "model": cls.__name__,
            "width": int(image.shape[1]),
            "height": int(image.shape[0]),
            "cached": cached,
            "elapsed_ms": elapsed_ms,
        }
        emit_event(None, DETECTION_PASS, detected, logger_name=__name__)
        return InGameDetectionVisuals._prediction_cache[cache_id]

    @classmethod
    def extract_results(
        cls,
        res: Results,
        *,
        mask: np.ndarray | None,
        name: str | None = None,
    ) -> tuple[tuple[int, int, int, int], ...]:
        """
        Extract the results from the YOLO detection model, as x1, y1, x2, y2.
        When hide is provided, any results fully contained within any of the hide
        regions are removed.
        """
        if name is None:
            name = cls._model_cls_name
        vals: list[tuple[int, int, int, int]] = []
        for dct in res.summary():
            if dct["name"] == name:
                x1, y1, x2, y2 = (round(v) for v in dct["box"].values())
                vals.append((x1, y1, x2, y2))

        if mask is not None:
            assert mask.shape == res.orig_img.shape, (
                f"Mask shape {mask.shape} does not match image shape {res.orig_shape}."
            )
            # Remove any results if it is fully contained in a masked region
            # To do so, calculate the intersection of the result with the mask
            # if it is equal to the result, then it is fully contained in the mask
            intersection = cv2.bitwise_and(mask, res.orig_img)
            for pos in vals.copy():
                x1, y1, x2, y2 = pos
                if np.all(intersection[y1:y2, x1:x2] == 0):
                    vals.remove(pos)

        return tuple(vals)
