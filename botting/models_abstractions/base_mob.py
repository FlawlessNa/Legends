from abc import ABC, abstractmethod
from collections.abc import Sequence
from typing import Any

import cv2
import numpy as np

from botting.visuals import InGameDetectionVisuals

#: Draws each detection in its own window. Off: `maple`'s live view shows the
#: detections (#693).
DEBUG = False


class BaseMob(InGameDetectionVisuals, ABC):
    """
    Base class for all in-game Mobs.
    Defines contour detection method used for on-screen mob detection.
    This behavior can be overridden by the inheriting class.
    """

    # Subclass responsibilities
    _hsv_lower: np.ndarray = NotImplemented
    _hsv_upper: np.ndarray = NotImplemented
    _color_lower: np.ndarray = NotImplemented
    _color_upper: np.ndarray = NotImplemented

    _minimal_rect_height: int = NotImplemented
    _maximal_rect_height: int = NotImplemented
    _minimal_rect_width: int = NotImplemented
    _maximal_rect_width: int = NotImplemented
    _minimal_rect_area: int = NotImplemented
    _maximal_rect_area: int = NotImplemented

    # Used to count mobs on screen, since some mobs are counted as multiple contours.
    _multiplier: int = NotImplemented

    @classmethod
    @abstractmethod
    def _filter(cls, contours: Sequence[np.ndarray]) -> list[np.ndarray]:
        """
        Filters the contours found to only return the ones assumed to be "mob-like".
        """

    def get_onscreen_mobs(
        self,
        image: np.ndarray,
        handle: int,  # must be provided if detection model is used
        threshold: float | None = None,
        mask: np.ndarray | None = None,
        debug: bool = True,
    ) -> tuple[tuple[int, int, int, int], ...]:
        """
        Returns a list of tuples of the coordinates for each mob found on-screen.
        If a detection model exists for the current mob, it is used by default.
        :return: Coordinates are, in order, x1, y1, x2, y2 on both paths.
        """
        if self.detection_model is not None:
            detections = self.run_detection_model(
                handle, image, threshold, debug=DEBUG, mask=mask
            )
            res = self.extract_results(detections, mask=mask)
            return res

        else:
            processed = self._preprocess_img(image)
            contours, _ = cv2.findContours(
                processed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE
            )
            try:
                if DEBUG and debug:
                    _debug(image, list(self._filter(contours)))
                return tuple(
                    (x, y, x + w, y + h)
                    for x, y, w, h in map(cv2.boundingRect, self._filter(contours))
                )
            except Exception as e:
                raise RuntimeError(
                    f"Error processing contours for {self.__class__.__name__}: {e}"
                ) from e

    def get_mob_count(self, image: np.ndarray, handle: int, **kwargs: Any) -> int:  # noqa: ANN401
        """
        Returns the number of mobs found on-screen.
        """
        multiplier = self._multiplier if self.detection_model is None else 1
        return round(len(self.get_onscreen_mobs(image, handle, **kwargs)) / multiplier)


def _debug(image: np.ndarray, contours: Sequence[np.ndarray]) -> None:
    # Draw all contours
    if contours:
        cv2.drawContours(image, contours, -1, (0, 255, 255), 4)
    cv2.imshow("_DEBUG_ BaseMob.get_onscreen_mobs", image)
    cv2.waitKey(1)
