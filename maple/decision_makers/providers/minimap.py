"""
The minimap: its reading, whether it is shown, where it is, and the character's
virtual position read from it.

`MinimapProvider` is built once per Bot, by assembly, when a DecisionMaker reads
one of its keys.

Two helpers are shared with DecisionMakers that need them:

- `MinimapRecovery` makes the minimap place the character again. The Provider
  holds one as `POSITION`'s error handler; `CheckStillInMap` holds its own.

`POSITION` is the latest Observation's (#706): `PositionReader`
(`maple.decision_makers.perception`) reads it in the perception thread, and a
read that failed raises here, when `POSITION` is read, for `MinimapRecovery`.
"""

import logging
import multiprocessing.connection
import time
from typing import Any, Protocol

import win32gui

from botting import PARENT_LOG, controller
from botting.core import (
    HANDLE,
    ActionRequest,
    BotData,
    Key,
    Provider,
    ProxyFactory,
    StartupRefused,
)
from botting.screen import Reading
from botting.utilities import Box
from maple.actions import ensure_minimap_displayed
from maple.decision_makers.perception import (
    UNPLACED_LIMIT,
    PositionReader,
    position_read_payload,
)
from maple.decision_makers.readings import HeldReading
from maple.screen.minimap import MinimapReader, MinimapState, MinimapView
from maple.screen.position import VirtualPosition

from .map import WORLD_MAP
from .perception import FRAME, OBSERVATION
from .screen_readers import MINIMAP_READER

__all__ = [
    "MINIMAP_BOX",
    "MINIMAP_READING",
    "MINIMAP_SHOWN",
    "POSITION",
    "UNPLACED_LIMIT",
    "MinimapProvider",
    "MinimapRecovery",
    "PositionReader",
    "minimap_position",
    "position_or_unsure",
    "position_read_payload",
]

logger = logging.getLogger(f"{PARENT_LOG}.{__name__}")


class MinimapProvider(Provider):
    """
    Serves the minimap's reading, whether it is shown, its box on the client,
    and the character's virtual position.

    `setup()` shows the minimap expanded (`ensure_minimap_displayed`), then
    registers the four keys, in that order: the reading, whether it is shown
    and its box are read at once; the position waits for its first reader.
    Each is the latest Observation's (#706), taken again after each new one.
    A position the minimap can't give goes to `MinimapRecovery`, when it is
    read: the same trigger as before Observations.
    """

    needs = (HANDLE, FRAME, OBSERVATION, MINIMAP_READER)

    #: Seconds the minimap key may be pressed for to show the minimap.
    TIME_LIMIT = 7.5

    def __init__(self, *args: Any, **settings: object) -> None:  # noqa: ANN401 - Provider's own
        super().__init__(*args, **settings)
        self._shown = HeldReading[MinimapView, bool](
            self,
            "minimap shown",
            lambda view: view.state is MinimapState.EXPANDED,
            False,
            absent=lambda: False,
        )
        self._bounds = HeldReading[MinimapView, Box | None](
            self, "minimap bounds", lambda view: view.bounds, None
        )
        self._recovery = MinimapRecovery(self, self.proxies)

    def setup(self) -> None:
        """
        :raises StartupRefused: the Bot has no minimap reader, which a MapleBot
            always has.
        """
        identifier = f"{self} Initial Setup"
        ensure_minimap_displayed(
            identifier,
            self.read(HANDLE),
            self.data.ign,
            self.pipe,
            self._reader(),
            self.proxies.instance(identifier, "Condition"),
            self.TIME_LIMIT,
        )
        self.register(
            MINIMAP_READING,
            lambda: self.read(OBSERVATION).minimap,
            follows=OBSERVATION,
        )
        self.register(MINIMAP_SHOWN, lambda: self._shown(self.read(MINIMAP_READING)))
        # Taken with the reading it comes from, so a client resized
        # mid-session moves it too.
        self.register(
            MINIMAP_BOX,
            lambda: self._bounds(self.read(MINIMAP_READING)),
            follows=OBSERVATION,
        )
        # Not taken here: the first consumer to ask takes it, so a read that
        # failed reaches the error handler only once a consumer asks, as it
        # always has.
        self.register(
            POSITION,
            self._position,
            initial_value=Reading.unsure(0.0, "not read yet"),
            error_handler=self._recovery,
            follows=OBSERVATION,
        )

    def _reader(self) -> MinimapReader:
        reader = self.read(MINIMAP_READER)
        if reader is None:
            raise StartupRefused(
                f"{self} has no minimap reader: the Bot's sprites have no minimap."
            )
        return reader

    def _position(self) -> Reading[VirtualPosition]:
        """
        The latest Observation's position.
        :raises ValueError: its read failed (`PositionReader`), for
            `MinimapRecovery`.
        """
        observation = self.read(OBSERVATION)
        if observation.position_failure is not None:
            raise ValueError(observation.position_failure)
        return observation.position


#: The minimap, read on the latest Observation's frame.
MINIMAP_READING: Key[Reading[MinimapView]] = Key("minimap_reading", MinimapProvider)
#: Whether the minimap is read expanded: a minimised one shows no map, so no
#: position. Not on screen is an answer (False); covered or unsure keeps the last
#: answer (`HeldReading`). Refreshed only when asked to: it has no threshold.
MINIMAP_SHOWN: Key[bool] = Key("minimap_shown", MinimapProvider)
#: The whole minimap, frame included, in client pixels: the last one read, or
#: None before the first (`HeldReading`).
MINIMAP_BOX: Key[Box | None] = Key("minimap_box", MinimapProvider)
#: The character's position, in virtual px, for every DecisionMaker (#398): the
#: latest Observation's, with `MinimapRecovery` as its error handler (#706).
POSITION: Key[Reading[VirtualPosition]] = Key("position", MinimapProvider)


class _Reader(Protocol):
    """Who `position_or_unsure` reads through: it declares `WORLD_MAP` and
    `POSITION`."""

    def read[T](self, key: Key[T]) -> T: ...


def position_or_unsure(reader: _Reader) -> Reading[VirtualPosition]:
    """
    `POSITION`, read when it is stale; `UNSURE`, without a read, on a map no
    position is read on (the map not known, or with no minimap), where a read
    could only fail into the minimap's error handler.
    """
    world_map = reader.read(WORLD_MAP)
    if world_map is None or world_map.minimap is None:
        return Reading.unsure(0.0, "no position is read on this map")
    return reader.read(POSITION)


class _Holder(Protocol):
    """Whoever holds a `MinimapRecovery`: a DecisionMaker, or the Provider."""

    data: BotData
    pipe: multiprocessing.connection.Connection

    def read[T](self, key: Key[T]) -> T: ...

    def refresh[T](self, key: Key[T]) -> T: ...

    def send(self, request: ActionRequest) -> None: ...


class MinimapRecovery:
    """
    Makes the minimap place the character again: moves the cursor off the
    minimap, shows the minimap expanded, and checks that it places the
    character, up to `ATTEMPTS` times. It blocks the Bot, and so its Engine,
    until it is done, uninterrupted by other tasks.

    It reads through its holder, whose `reads` (or `needs`) must declare every
    key in `reads`, and sends through it: its Actions are its holder's.
    """

    #: The keys it reads, which its holder declares.
    reads = (HANDLE, MINIMAP_READER, FRAME, MINIMAP_READING, MINIMAP_SHOWN, MINIMAP_BOX)
    #: How many times it shows the minimap before it gives up and raises.
    ATTEMPTS = 5

    def __init__(self, holder: _Holder, proxies: ProxyFactory) -> None:
        """
        :param holder: Who reads, sends, and names the Actions.
        :param proxies: Its holder's Bot's proxies, for the minimap's Condition.
        """
        self.holder = holder
        self.proxies = proxies

    def __call__(self) -> None:
        """
        :raises Exception: the minimap still doesn't place the character after
            `ATTEMPTS` tries: the last check's error.
        """
        holder = self.holder
        identifier = f"{holder}.current_position Error Handler"
        logger.warning("%s Attempt", identifier)
        condition = self.proxies.instance(identifier, "Condition")
        attempt = 0
        while True:
            # The cursor goes first: resting on a frame piece, it makes the minimap
            # read COVERED, and `ensure_minimap_displayed` would press the toggle
            # on an expanded minimap. The move runs during the pause below.
            self.move_cursor_off_minimap(identifier)
            time.sleep(1.5)
            reader = holder.read(MINIMAP_READER)
            assert reader is not None, "MinimapProvider refuses a Bot without one"
            ensure_minimap_displayed(
                identifier,
                holder.read(HANDLE),
                holder.data.ign,
                holder.pipe,
                reader,
                condition,
                MinimapProvider.TIME_LIMIT,
            )
            logger.info("Minimap fully displayed confirmed")
            try:
                # A new Observation, of a frame captured now (#706).
                minimap_position(holder.refresh(MINIMAP_READING))
                break
            except Exception:
                attempt += 1
                logger.error("%s Attempt %s failed", identifier, attempt)
                if attempt >= self.ATTEMPTS:
                    raise

        # The frame, the reading and the box are that Observation's already.
        holder.refresh(MINIMAP_SHOWN)

    def move_cursor_off_minimap(self, identifier: str) -> None:
        """
        Moves the cursor to a random point of the client that is not on the
        minimap: off its box when one was read, else off the client's top-left
        500 px square.
        :param identifier: The mouse move's Action name.
        """
        holder = self.holder
        box = holder.read(MINIMAP_BOX)
        region_to_avoid = (
            box if box is not None else Box(left=0, right=500, top=0, bottom=500)
        )
        # Both are in client pixels, which is what `controller.mouse_move` takes.
        handle = holder.read(HANDLE)
        _, _, width, height = win32gui.GetClientRect(handle)
        client_box = Box(left=0, right=width, top=0, bottom=height)
        while True:
            x, y = client_box.random()
            if (x, y) not in region_to_avoid:
                break

        holder.send(
            ActionRequest(
                identifier,
                controller.mouse_move,
                holder.data.ign,
                args=(handle, (x, y)),
                cancels_itself=True,
            )
        )


def minimap_position(reading: Reading[MinimapView]) -> tuple[int, int]:
    """
    The minimap marker's canvas pixel: whether the minimap places the character
    at all, which is what `MinimapRecovery` checks after each attempt. No
    DecisionMaker positions itself by it since #398: `POSITION` is the
    position, in virtual px.

    :raises ValueError: The minimap wasn't read, or the position wasn't (the
        map's canvas not found, or its marker covered).
    """
    if reading.value is None:
        raise ValueError(
            f"minimap {reading.status.value}: {reading.detail or 'no detail'}"
        )
    position = reading.value.self_position
    if position.value is None:
        raise ValueError(f"position {position.status.value}: {position.detail}")
    return position.value
