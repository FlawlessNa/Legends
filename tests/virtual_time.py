"""
An event loop on a virtual clock: time passes only when nothing is ready to run,
and then jumps straight to the next timer.

Every timer asyncio has (`asyncio.sleep`, `wait_for`, `call_later`) reads
`loop.time()`, so a coroutine that waits 0.4 s finishes at once in real time and
at `loop.time() == 0.4`, and two tasks waiting at once see one clock. That is
what a test of something running beside another (a hold and an Action between
its Steps) needs, and what `tests.sent_input`'s summed sleep cannot give.

Nothing here reads a file descriptor: the selector never waits on one, so a
callback another thread schedules (`call_soon_threadsafe`) is not woken for.
`asyncio.to_thread` has no place in a test on this loop.
"""

import asyncio
import selectors
from typing import Any

import pytest

from botting.controller.inputs import held_keys_ledger


class _InstantSelector(selectors.SelectSelector):
    """A selector whose `select` advances the loop's clock instead of waiting."""

    def __init__(self, loop: VirtualTimeLoop) -> None:
        super().__init__()
        self._loop = loop

    def select(self, timeout: float | None = None) -> list[Any]:
        if timeout is None:
            raise RuntimeError(
                "Nothing is scheduled and nothing is ready: the test would wait "
                "forever."
            )
        self._loop.now += max(timeout, 0.0)
        return []


class VirtualTimeLoop(asyncio.SelectorEventLoop):
    """The loop. `now` is its clock, in seconds from 0."""

    def __init__(self) -> None:
        self.now = 0.0
        super().__init__(selector=_InstantSelector(self))

    def time(self) -> float:
        return self.now


def run(coroutine: Any) -> Any:  # noqa: ANN401
    """Run `coroutine` to completion on a fresh virtual-time loop."""
    with asyncio.Runner(loop_factory=VirtualTimeLoop) as runner:
        return runner.run(coroutine)


def ledger_on_loop_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Make the Held-Keys Ledger stamp typematic ownership on the running loop's
    clock, as it does live (`time.monotonic()` is what asyncio's loop reads).
    """

    class _Time:
        @staticmethod
        def monotonic() -> float:
            return asyncio.get_running_loop().time()

    monkeypatch.setattr(held_keys_ledger, "time", _Time)


__all__ = ["VirtualTimeLoop", "ledger_on_loop_time", "run"]
