"""
The client state: what Main Process knows about each game client that an Engine
cannot see, published for it to read.

Main Process alone sends input and arbitrates the Actions (ADR 0002), so only it
knows which Action holds a client and which way the last direction key turned the
character. An Engine deciding what to send next needs both: a decision made while
a higher-priority Action holds the client is dropped by Main, and a cast's facing
tap is wasted when the character already faces its mobs.

Per client, one entry in the Session's `metadata` (a Manager dict), keyed by
`client_state/<ign>`:

- ``priority``: the highest priority among the Actions running for the client
  (those for every client, ``ign="All"``, included), or None when none runs. An
  Engine's own Actions count too: a DecisionMaker compares it with its own
  priorities.
- ``facing``: the last ``left`` or ``right`` keydown delivered to the client, kept
  by the Held-Keys Ledger beside what it holds. None until one is delivered. A
  release does not change it: the character keeps facing that way.

Main writes an entry only when it changes, so a hold superseded on every decision
writes nothing. Each write is one call to the Manager process; the facing is
written after the send loop yields, never from inside a Step.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable, Mapping, MutableMapping
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

from botting.controller import HeldKeysLedger

if TYPE_CHECKING:
    from .action_data import ActionRequest

logger = logging.getLogger(__name__)

#: The ign of an Action meant for every client (Discord ``KILL``).
EVERY_CLIENT = "All"


@dataclass(frozen=True)
class ClientState:
    """One client's state, as Main Process last published it."""

    #: The highest priority among the Actions running for the client, or None.
    priority: int | None = None
    #: The last ``left``/``right`` keydown delivered to the client, or None.
    facing: str | None = None


def state_key(ign: str) -> str:
    """The `metadata` key a client's state is published under."""
    return f"client_state/{ign}"


def read_client_state(metadata: Mapping[str, Any], ign: str) -> ClientState:
    """
    A client's state, read from an Engine (or anywhere the Session's `metadata`
    reaches). One call to the Manager process.
    :param metadata: The Session's metadata.
    :param ign: The client's character.
    :return: The state Main Process last published, or an empty one before it
        published any.
    """
    entry = metadata.get(state_key(ign))
    return ClientState(**entry) if entry else ClientState()


class ClientStates:
    """
    Main Process's side: keeps each client's state and publishes it when it
    changes. The Task Manager tells it which Actions run; the Held-Keys Ledger
    tells it the facing, through `faced`.
    """

    def __init__(self, metadata: MutableMapping[str, Any] | None = None) -> None:
        """
        :param metadata: The Session's metadata. Omitted, the states are kept in a
            dict of this process, which nothing else reads.
        """
        self._metadata: MutableMapping[str, Any] = (
            metadata if metadata is not None else {}
        )
        self._igns: dict[int, str] = {}
        self._priorities: dict[str, int | None] = {}
        self._published: dict[str, ClientState] = {}

    def register(self, ign: str, handle: int | None) -> None:
        """
        Start publishing a client's state. Its key joins ``ignored_keys`` before
        it is written, so the proxy monitor never takes it for a proxy request.
        :param ign: The client's character.
        :param handle: Its window, which the ledger knows it by; None when it was
            not found, and then its facing is not published.
        """
        if handle is not None:
            self._igns[handle] = ign
        key = state_key(ign)
        if "ignored_keys" in self._metadata:
            self._metadata["ignored_keys"] = self._metadata["ignored_keys"] | {key}
        self._priorities.setdefault(ign, None)
        self._publish(ign)

    def running(self, requests: Iterable[ActionRequest]) -> None:
        """
        The Actions running now: each client's highest priority among them.
        :param requests: Every request whose task runs.
        """
        highest: dict[str, int] = {}
        for request in requests:
            for ign in self._clients_of(request.ign):
                highest[ign] = max(highest.get(ign, request.priority), request.priority)
        for ign in self._priorities:
            self._priorities[ign] = highest.get(ign)
            self._publish(ign)

    def faced(self, handle: int, facing: str) -> None:
        """
        The ledger's listener: a ``left``/``right`` keydown turned the character.
        Called from inside a Step, so the write waits until the send loop yields.
        :param handle: The client window the keydown went to.
        :param facing: The direction.
        """
        ign = self._igns.get(handle)
        if ign is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._publish(ign)
            return
        loop.call_soon(self._publish, ign)

    def state(self, ign: str) -> ClientState:
        """A client's state as this process knows it now."""
        handle = next((h for h, i in self._igns.items() if i == ign), None)
        facing = None if handle is None else HeldKeysLedger.facing(handle)
        return ClientState(self._priorities.get(ign), facing)

    def _clients_of(self, ign: str) -> Iterable[str]:
        if ign == EVERY_CLIENT:
            return list(self._priorities)
        return [ign] if ign in self._priorities else []

    def _publish(self, ign: str) -> None:
        """Write a client's state when it differs from what was last written."""
        state = self.state(ign)
        if self._published.get(ign) == state:
            return
        try:
            self._metadata[state_key(ign)] = asdict(state)
        except Exception:
            # The Manager process is gone (a Session ending on Ctrl+C): the
            # Engines reading it are too.
            logger.exception("Could not publish the client state of %s.", ign)
            return
        self._published[ign] = state
