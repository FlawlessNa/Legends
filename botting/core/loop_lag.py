"""
How late an Engine's event loop runs (#699).

A probe sleeps `INTERVAL` in a loop on the event loop and measures how much
later than asked each sleep woke up: a callback that holds the loop (a model
run, a blocking read) delays every timer due meanwhile, and shows here. Once a
`WINDOW` it emits `engine.loop_lag` with the window's median and max.

The probe adds one timer to the loop and nothing else; its own cost, live, is
not measured offline (the ticket's "Can't be verified offline").
"""

import asyncio
import logging
import statistics
import time
from collections.abc import Awaitable, Callable
from typing import Final

from botting.telemetry import emit_event
from botting.telemetry_events import ENGINE_LOOP_LAG, EngineLoopLagPayload

logger = logging.getLogger(__name__)

#: Seconds the probe asks each sleep for.
INTERVAL: Final = 0.05
#: Seconds of sleeps one `engine.loop_lag` sums up.
WINDOW: Final = 1.0


async def probe_loop_lag(
    engine: str,
    *,
    interval: float = INTERVAL,
    window: float = WINDOW,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
) -> None:
    """
    Sleep `interval` in a loop until cancelled, emitting `engine.loop_lag` once
    every `window` of it.
    :param engine: The Engine, as `str(engine)` names it.
    :param clock: Seconds, monotonic.
    :param sleep: How the probe sleeps: `asyncio.sleep`, on the loop it measures.
    """
    lags: list[float] = []
    since = clock()
    while True:
        asked = clock()
        await sleep(interval)
        woke = clock()
        lags.append(max(0.0, woke - asked - interval))
        if woke - since >= window:
            payload: EngineLoopLagPayload = {
                "engine": engine,
                "median_ms": round(statistics.median(lags) * 1000, 2),
                "max_ms": round(max(lags) * 1000, 2),
                "samples": len(lags),
            }
            emit_event(None, ENGINE_LOOP_LAG, payload, logger_name=__name__)
            lags = []
            since = woke
