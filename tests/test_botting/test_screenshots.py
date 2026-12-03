"""
`take_screenshot`: which part of a window's device context it copies (#703).

The Win32 calls are faked: each records the rectangle copied, and no screen is
read.
"""

from typing import Any

import pytest

from botting.utilities import screenshots

#: The desktop's handle in the fake, and a game window's.
DESKTOP = 1
WINDOW = 2
#: The screen's size, and the game window's client size.
SCREEN = (2560, 1440)
CLIENT = (1920, 1080)


class _Win32:
    """Fakes `win32gui` and `win32ui` enough for one screenshot."""

    def __init__(self) -> None:
        #: The copies made: the source DC's window, its top left and the size.
        self.copies: list[tuple[int, tuple[int, int], tuple[int, int]]] = []
        self._window = 0
        self._size = (0, 0)

    # win32gui
    def GetDesktopWindow(self) -> int:
        return DESKTOP

    def GetClientRect(self, handle: int) -> tuple[int, int, int, int]:
        width, height = SCREEN if handle == DESKTOP else CLIENT
        return (0, 0, width, height)

    def GetWindowDC(self, handle: int) -> int:
        self._window = handle
        return handle

    def ReleaseDC(self, *_: object) -> None:
        pass

    def DeleteObject(self, *_: object) -> None:
        pass

    # win32ui
    def CreateDCFromHandle(self, _dc: int) -> Any:  # noqa: ANN401
        return self

    def CreateCompatibleDC(self) -> Any:  # noqa: ANN401
        return self

    def CreateBitmap(self) -> Any:  # noqa: ANN401
        return self

    def CreateCompatibleBitmap(self, _dc: object, width: int, height: int) -> None:
        self._size = (width, height)

    def SelectObject(self, *_: object) -> None:
        pass

    def BitBlt(
        self,
        _dest: tuple[int, int],
        size: tuple[int, int],
        _src: object,
        origin: tuple[int, int],
        _rop: int,
    ) -> None:
        self.copies.append((self._window, origin, size))

    def GetBitmapBits(self, _signed: bool) -> bytes:
        return bytes(self._size[0] * self._size[1] * 4)

    def GetHandle(self) -> int:
        return 0

    def DeleteDC(self) -> None:
        pass


@pytest.fixture
def win32(monkeypatch: pytest.MonkeyPatch) -> _Win32:
    fake = _Win32()
    monkeypatch.setattr(screenshots, "win32gui", fake)
    monkeypatch.setattr(screenshots, "win32ui", fake)
    return fake


def test_a_screenshot_of_the_screen_is_the_whole_screen_from_its_top_left(
    win32: _Win32,
) -> None:
    # The recorder's: the desktop has no title bar, so nothing is skipped.
    # It used to start at (3, 29), so every recording showed the screen 3 px
    # left and 29 px up of where a client's logged origin put it (#703).
    image = screenshots.take_screenshot()

    assert win32.copies == [(DESKTOP, (0, 0), SCREEN)]
    assert image.shape == (SCREEN[1], SCREEN[0], 3)


def test_a_screenshot_of_a_window_skips_its_title_bar_and_border(
    win32: _Win32,
) -> None:
    screenshots.take_screenshot(WINDOW)

    assert win32.copies == [(WINDOW, (3, 29), CLIENT)]
