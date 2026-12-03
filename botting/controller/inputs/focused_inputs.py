"""
Low-level module that handles sending inputs to the focused window through SendInput().
"""

import asyncio
import contextlib
import ctypes
import logging
from collections.abc import AsyncGenerator, Callable, Generator, Iterable, Sequence
from ctypes import wintypes
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal, cast

import win32con
from win32api import HIBYTE, GetAsyncKeyState, GetKeyState
from win32com.client import Dispatch
from win32gui import GetForegroundWindow, SetForegroundWindow

from botting.telemetry_events import KeyCause

from . import key_times
from .held_keys_ledger import HeldKeysLedger, InputState, require_main_process
from .inputs_helpers import (
    _EXPORTED_FUNCTIONS,
    EXTENDED_KEYS,
    MAPVK_VK_TO_VSC_EX,
    OVERHEAD,
    TYPEMATIC_DELAY,
    _get_virtual_key,
    _keyboard_layout_handle,
    random_delay,
    typematic_delay,
)
from .shared_resources import SharedResources

if TYPE_CHECKING:
    from botting.core.action_data import Updates

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
KEYEVENTF_SCANCODE = 0x0008

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_XDOWN = 0x0080
MOUSEEVENTF_XUP = 0x0100
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_MOVE_NOCOALESCE = 0x2000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000

ULONG_PTR = ctypes.POINTER(ctypes.c_ulong)

logger = logging.getLogger(__name__)

KeyboardEvent = Literal["keydown", "keyup"]
MouseEvent = Literal["mousedown", "mouseup"]
ClickEvent = Literal["click"]
EVENTS = KeyboardEvent | MouseEvent | ClickEvent
InputValue = str | tuple[int, int] | None
InputEntry = InputValue | Sequence[InputValue]
EventValue = EVENTS | None
EventEntry = EventValue | Sequence[EventValue]
SendInputStructure = tuple[wintypes.UINT, Any, wintypes.INT]
OPPOSITES = {"up": "down", "down": "up", "left": "right", "right": "left"}


class MouseInputStruct(ctypes.Structure):
    """Contains information about a simulated mouse event."""

    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KeyBdInputStruct(ctypes.Structure):
    """Contains information about a simulated keyboard event."""

    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HardwareInputStruct(ctypes.Structure):
    """
    Contains information about a simulated message generated
    by an input device other than a keyboard or mouse.
    Not Implemented.
    """

    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class CombinedInput(ctypes.Union):
    """Contains information about a simulated event of any kind."""

    _fields_ = [
        ("ki", KeyBdInputStruct),
        ("mi", MouseInputStruct),
        ("hi", HardwareInputStruct),
    ]


class Input(ctypes.Structure):
    """
    Used by SendInput to store information for synthesizing input events
    such as keystrokes, mouse movement, and mouse clicks.
    """

    _fields_ = [("type", wintypes.DWORD), ("structure", CombinedInput)]


InputArray = Input * 1

# The Provenance entry of a Step no Movement Plan component produced: the terminal
# release, the precision pre-stop, anything a caller outside `compile_movements`
# builds. A sentinel rather than a neighbouring component's index, so "belongs to
# nothing" never reads as "belongs to whatever came before".
NO_COMPONENT = -1


MOUSE = wintypes.DWORD(0)
KEYBOARD = wintypes.DWORD(1)
HARDWARE = wintypes.DWORD(2)


@dataclass
class KeyboardInputWrapper:
    """
    Dataclass that stores the input structure and the delay to wait before sending
    the next input.

    `origins` carries the sequence's **Provenance**: one Movement Plan component index
    per Step, so `origins[i]` says which component produced `keys[i]`. It is not
    derivable from the Steps themselves - the compiler is the only layer that knows
    where one component ends and the next begins, and without it a jump that was *cut*
    is indistinguishable from a jump whose keyup was trimmed (**B1 Truncation
    Integrity**).

    Entries are written by whoever is building, through the `current_origin` cursor:
    `append` and `insert` stamp every Step they add with it, so `len(origins)` equals
    `len(keys)` at all times and an `insert` in the middle shifts Provenance exactly as
    it shifts Steps. `compile_movements` moves the cursor at each component boundary;
    everyone else leaves it at `NO_COMPONENT`, which is what makes Provenance free for
    callers that do not want it.
    """

    handle: int
    keys: list[str | list[str]] = field(default_factory=list["str | list[str]"])
    events: list[EVENTS | list[EVENTS]] = field(
        default_factory=list["EVENTS | list[EVENTS]"]
    )
    delays: list[float] = field(default_factory=list[float])
    forced_key_releases: list[str] = field(default_factory=list[str])
    initial_state: InputState | None = None
    origins: list[int] = field(default_factory=list[int])
    current_origin: int = NO_COMPONENT
    #: The Correlation ID of the `_decide()` call whose compiler built this sequence:
    #: baked into the compiler's partial (ADR 0001), stamped by the compiler, and
    #: handed by the send loop to the key records of its Steps (#538). None when
    #: no decision's compiler built it.
    correlation_id: str | None = None

    def __post_init__(self) -> None:
        """
        Before the instance is finalized, look into top-level held keys (directed to the
        relevant window).
        If opposites keys to the ones desired are held, release them.

        `initial_state` overrides the Held-Keys Ledger read below, so
        offline/deterministic compilation can supply the start state instead. Compiling
        outside Main Process must supply it: no other process owns a ledger.

        It is one value object rather than a held set beside a typematic owner, because
        a call site reading one half and forgetting the other is exactly issue #97 -
        `H0` and `T0` are one question, asked once. The resolved state is stored back
        onto the field, so it is an `InputState` for the rest of the instance's life,
        `keys_held` has an `H0` to accumulate from and `typematic_owner` a `T0`. It also
        stops `truncate` re-reading the ledger for the copy.

        `desired_keys` stays sequence-local - what these Steps want held, which is not
        the same question as what is already down.
        """
        if self.initial_state is None:
            self.initial_state = get_input_state(self.handle)
        # Steps handed in at construction predate the cursor, so they take its current
        # value - `NO_COMPONENT` unless the caller set one. Padding here rather than
        # demanding an `origins` of matching length is what keeps the field optional,
        # and it has to happen before `_clear_opposites`, whose `insert` assumes the
        # two lists are already the same length.
        self.origins.extend(
            [self.current_origin] * (len(self.keys) - len(self.origins))
        )
        self._clear_opposites(
            held_keys=set(self.initial_state.held_keys),
            desired_keys=self.get_held_movement_keys(self.keys, self.events),
        )

    def _clear_opposites(
        self, held_keys: set[str], desired_keys: set[str], idx: int | None = None
    ) -> None:
        """
        Utility function that compares the desired keys to be held versus those already
        held. If the opposites are held, a release event is inserted.

        Only keys `held_keys` reports as down are released. This used to also release
        the opposite of any desired `left`/`right` unconditionally, as a blunt guard
        against a stale direction latching the character - a guard that only existed
        because compile-time held-keys state was untrustworthy. The Held-Keys Ledger
        makes it authoritative, so the guard goes and **A6 No Phantom Release** holds:
        no keyup targets a key that is not down.
        """
        to_release: list[str] = []
        for key in filter(lambda k: k in ("left", "right", "up", "down"), desired_keys):
            if OPPOSITES[key] in held_keys:
                to_release.append(OPPOSITES[key])

        if to_release:
            releases: list[EVENTS] = ["keyup"] * len(to_release)
            self.insert(idx or 0, to_release, releases, next(random_delay))

    def __str__(self) -> str:
        result: list[str] = []
        current_key = None
        current_event = None
        total_delay = 0.0
        for key, event, delay in zip(self.keys, self.events, self.delays):
            if key != current_key or event != current_event:
                if current_key is not None:
                    result.append(
                        f"{current_key} {current_event} for {total_delay:.3f}s"
                    )
                current_key = key
                current_event = event
                total_delay = delay
            else:
                total_delay += delay + OVERHEAD
        if current_key is not None:
            result.append(f"{current_key} {current_event} for {total_delay:.3f}s")
        return "\n".join(
            result
            + [
                f"Total Duration: {self.duration:.3f}s",
                f"Forced Key Releases: {self.forced_key_releases}",
            ],
        )

    @property
    def c_input(self) -> list[SendInputStructure]:
        inputs = cast(Sequence[InputEntry], self.keys)
        events = cast(Sequence[EventEntry], self.events)
        return input_constructor(self.handle, inputs, events)

    @property
    def duration(self) -> float:
        return sum(self.delays) + OVERHEAD * len(self.delays)

    def append(
        self, keys: str | list[str], events: EVENTS | list[EVENTS], delay: float
    ) -> None:
        """
        Before appending new keys, retrospectively look at prior held keys and insert
        release events on opposites, if any.

        The release goes at the end - immediately ahead of the Step about to be
        appended. It used to go at `-1`, which lands *before* the last existing Step:
        when that Step was the keydown of the very key being released, the sequence
        read `keyup, keydown, <opposite> keydown`, leaving both directions down (A3)
        off a keyup for a key that was not yet pressed (A6).
        """
        self._clear_opposites(
            held_keys=self.keys_held,
            desired_keys=self.get_held_movement_keys([keys], [events]),
            idx=len(self.keys),
        )
        self.keys.append(keys)
        self.events.append(events)
        self.delays.append(delay)
        self.origins.append(self.current_origin)

    def insert(
        self,
        index: int,
        keys: str | list[str],
        events: EVENTS | list[EVENTS],
        delay: float,
    ) -> None:
        """
        A Step spliced in at `index`, Provenance included.

        `origins` is inserted into at the same index as the other three lists, never
        appended: a release going in at the front of a component would otherwise leave
        every Provenance entry after it naming the wrong Step - the silently-shifted
        index B1 cannot survive.
        """
        self.keys.insert(index, keys)
        self.events.insert(index, events)
        self.delays.insert(index, delay)
        self.origins.insert(index, self.current_origin)

    def attribute(self, origin: int) -> None:
        """
        Declares Movement Plan component `origin` the producer of every Step still
        unattributed, and of every Step added until the cursor moves again.

        Only `compile_movements` calls this, and only to close the one gap the cursor
        cannot cover on its own: the first component's builder *constructs* the wrapper,
        so its Steps are stamped before the compiler has an object to set
        `current_origin` on. Every later component gets the cursor ahead of its build,
        leaves no sentinel behind, and the back-fill is a no-op.

        Deliberately not a tail-fill. A component whose builder `insert`s a release at
        its own start would have that release attributed to whatever follows it in
        `origins`, which is the silently-shifted index the sentinel exists to avoid.
        :param origin: The component index to attribute to.
        """
        self.origins[:] = [
            origin if entry == NO_COMPONENT else entry for entry in self.origins
        ]
        self.current_origin = origin

    def fill(
        self,
        key: str,
        event: EVENTS,
        delay_generator: Generator[float],
        limit: float,
    ) -> None:
        """
        Spends the sequence's budget up to `limit` holding `key` down.

        A fill is a run of repeat keydowns, and **A7 Typematic Legality** makes those
        legal only while `key` owns typematic. Three shapes reach here:

        - `key` is not down. The first Step is a genuine press, which claims ownership,
          so every Step after it is a legal repeat. `move` on a fresh direction, and
          `teleport`'s and `cast_skill`'s skill-key fills.
        - `key` is down and owns typematic. The repeats continue a run it already owns.
        - `key` is down and does **not** own typematic. A later keydown took ownership
          and its keyup ended repetition outright rather than handing it back, so no
          human-producible input repeats the key here. The budget is carried by a single
          delay-only Step and the key simply stays down. This is the **Continuation**
          case in `move`, and the `repeat_key` branches of `teleport` and `single_jump`.

        The key reaches the game as held either way: movement follows key *state*, not
        repeat messages, so the silent branch moves the character exactly as the
        repeating one did. That is what makes the fill a clock rather than something the
        game needs - settled on a live client, see the catalogue's A7 note.
        :param key: The key to hold for the duration of the fill.
        :param event: The event each Step carries. Only `keydown` can be a repeat.
        :param delay_generator: Supplies the spacing between repeat Steps. Unused on the
            silent branch, which emits one Step whose delay is the whole remainder.
        :param limit: Absolute sequence duration to fill up to, not a delta.
        :return: None
        """
        if event == "keydown" and key in self.keys_held and self.typematic_owner != key:
            remaining = limit - self.duration - OVERHEAD
            if remaining > 0:
                self.append([], [], remaining)
            return
        while self.duration < limit:
            self.append(key, event, next(delay_generator))

    @property
    def keys_held(self) -> set[str]:
        """
        The keys down at the end of this sequence: `down(n-1)` in the invariant
        catalogue's terms.

        Accumulates from `initial_state.held_keys` - the catalogue's `down(-1) = H0` -
        so a key the Held-Keys Ledger reported at the sequence's start is reported here
        until a Step releases it. Walking from an empty set instead meant every
        builder after the first in a Movement Plan lost the inherited state
        (issue #97): `_resolve_held_keys` returns this property whenever a structure
        already exists.
        :return:
        """
        return self.get_held_movement_keys(
            self.keys,
            self.events,
            initial=self.initial_state.held_keys if self.initial_state else None,
        )

    @property
    def holds(self) -> dict[str, list[tuple[float, float]]]:
        """
        Every key's **Hold** intervals in this sequence: `(t_down, t_up)` pairs,
        half-open over `[t_down, t_up)` in the invariant catalogue's terms.

        Seeded from `initial_state.held_keys` for the same reason `keys_held` is -
        a key already down entering the sequence (`H0`) gets a Hold opening at
        `t_down = 0.0`, the sequence's own origin, rather than being invisible until
        a Step happens to touch it. A key still down at the end is closed at
        `self.duration`, `down(-1) = H0`'s counterpart at the other end - the
        catalogue's "`t_up` is the sequence end when the key is never released".

        One traversal, one source of truth: `keys_held` performs the identical walk
        while discarding the timing this keeps. `toolkit/movement_timeline.visualize`
        consumes this rather than re-walking the Steps itself.
        """
        t = 0.0
        held: dict[str, float] = dict.fromkeys(
            self.initial_state.held_keys if self.initial_state else (), 0.0
        )
        intervals: dict[str, list[tuple[float, float]]] = {key: [] for key in held}
        for key_or_list, event_or_list, delay in zip(
            self.keys, self.events, self.delays
        ):
            pairs = (
                [(key_or_list, event_or_list)]
                if isinstance(key_or_list, str)
                else list(zip(key_or_list, cast(list[EVENTS], event_or_list)))
            )
            for key, event in pairs:
                intervals.setdefault(key, [])
                if event == "keydown" and key not in held:
                    held[key] = t
                elif event == "keyup" and key in held:
                    intervals[key].append((held.pop(key), t))
            t += delay + OVERHEAD
        # Closed against `self.duration`, not the loop's own running `t` - the two
        # are the same sum taken in a different order (accumulated per Step here,
        # `sum(delays) + OVERHEAD * len(delays)` there), and floating-point addition
        # is not associative. A still-held key's Hold has to agree with `duration`
        # exactly, since that is what every other caller measures the sequence end by.
        for key, t_down in held.items():
            intervals.setdefault(key, []).append((t_down, self.duration))
        return intervals

    @property
    def typematic_owner(self) -> str | None:
        """
        The key entitled to repeat at the end of this sequence: `own(n-1)` in the
        invariant catalogue's terms, and the `T0` the next sequence inherits.

        Seeded from `initial_state.typematic_owner` for the same reason `keys_held` is
        seeded from `H0`: a builder chaining onto an existing structure asks this of the
        structure rather than of the ledger, so a walk from `None` would lose the carry
        at the second builder in a Movement Plan - issue #97's defect, in the other half
        of the start state.
        :return: The owning key, or None when nobody owns.
        """
        return self.get_typematic_owner(
            self.keys,
            self.events,
            initial=self.initial_state.typematic_owner if self.initial_state else None,
        )

    @staticmethod
    def get_held_movement_keys(
        keys: list[str | list[str]],
        events: list[EVENTS | list[EVENTS]],
        initial: frozenset[str] | set[str] | None = None,
    ) -> set[str]:
        """
        Walks the Steps, tracking which keys a KEYDOWN left down and no KEYUP closed.

        :param initial: The keys already down before the first Step - the sequence's
            `H0`. Omitted, the walk starts from nothing, which is the right question
            for "what do these Steps want held" and the wrong one for "what is down".
        """
        keys_down: set[str] = set(initial) if initial else set()
        for key, event in zip(keys, events):
            if isinstance(key, list) and isinstance(event, list):
                for k, e in zip(key, event):
                    if e == "keydown":
                        keys_down.add(k)
                    elif e == "keyup":
                        keys_down.discard(k)
            elif isinstance(key, str) and isinstance(event, str):
                if event == "keydown":
                    keys_down.add(key)
                elif event == "keyup":
                    keys_down.discard(key)
            else:
                raise TypeError(f"Invalid key {key} or event {event}")
        return keys_down

    @staticmethod
    def get_typematic_owner(
        keys: list[str | list[str]],
        events: list[EVENTS | list[EVENTS]],
        initial: str | None = None,
    ) -> str | None:
        """
        Walks the Steps, tracking which key owns typematic, by the rule Spy++ settled on
        a live client: a keydown claims ownership, a later keydown takes it, and any
        keyup ends repetition outright rather than handing it back to a key still held.

        Within a simultaneous batch the walk keeps Step order, so the last keydown owns
        and a keyup anywhere in the batch drops ownership - the same order the game
        sees, since `SendInput` delivers the batch as a single array.

        :param initial: The key owning before the first Step - the sequence's `T0`.
            Omitted, the walk starts from nobody owning.
        :return: The key owning after the last Step, or None when nobody owns.
        """
        owner = initial
        for key, event in zip(keys, events):
            if isinstance(key, list) and isinstance(event, list):
                pairs = list(zip(key, event))
            elif isinstance(key, str) and isinstance(event, str):
                pairs = [(key, event)]
            else:
                raise TypeError(f"Invalid key {key} or event {event}")
            for k, e in pairs:
                if e == "keydown":
                    owner = k
                elif e == "keyup":
                    owner = None
        return owner

    async def send(self) -> int:
        return await focused_inputs(
            self.handle,
            self.c_input,
            self.delays,
            self.forced_key_releases,
            keys=self.keys,
            events=self.events,
        )

    def truncate(self, limit: float) -> KeyboardInputWrapper:
        """
        A copy of this sequence cut at `limit` seconds.

        The cut lands **exactly** on the limit: the Step that would overshoot is copied
        with its delay shortened, rather than taken whole. A delay is elapsed time, and
        shortening elapsed time is precisely what truncating means - the keydown still
        reaches the game, the character just walks for less of it.

        Taking whole Steps made the granularity an accident of how finely a builder
        happened to chop its budget: ~44ms while a walk emitted a Step every 33ms, and a
        whole 2.0s once issue #99 replaced an illegal fill with one delay-only Step.
        Trimming the last delay makes it exact at any Step size, which is what lets a
        builder express duration in whichever shape **A7** allows. It does not fix
        **B1**: the cut still lands wherever the clock says, blind to which Movement
        Plan component it is inside. It does carry each Step's Provenance onto the copy,
        which is what makes the landing spot *visible* - B1 becomes checkable, not true.
        :param limit: Absolute duration to cut at.
        :return: A new sequence, never longer than `limit`.
        """
        result = KeyboardInputWrapper(
            self.handle,
            forced_key_releases=self.forced_key_releases,
            initial_state=self.initial_state,
            correlation_id=self.correlation_id,
        )
        generator = zip(self.keys, self.events, self.delays, self.origins)
        while True:
            try:
                key, event, delay, origin = next(generator)
            except StopIteration:
                break
            # The copy inherits the Step's own Provenance, not the cursor's: a
            # truncated sequence has to answer "which component was this Step in" the
            # same way the full one did, or the cut cannot be located against a
            # component boundary at all. Set before `append` so an opposite-key release
            # it inserts is attributed to the component it was inserted for.
            result.current_origin = origin
            # What this Step's delay may be and still land inside the limit. Every Step
            # costs `OVERHEAD` on top of its delay, and no trim can take that back, so
            # the room has to be checked *before* appending: trimming afterwards let a
            # Step in whenever floating-point error left the running total a hair short,
            # overshooting by that fixed cost.
            room = limit - result.duration - OVERHEAD
            if room < 0:
                # No Step fits, yet less than `OVERHEAD` of the limit is left. That
                # remainder is time the game spends still holding the last Step's
                # state, so it belongs to that Step's delay: without it the cut
                # landed short by a random amount below `OVERHEAD`, whichever way
                # the random delays happened to fall.
                if result.delays:
                    result.delays[-1] += max(0.0, limit - result.duration)
                break
            result.append(key, event, min(delay, room))
            if result.duration > limit:
                # `append` can also insert an opposite-key release, which spends budget
                # this Step did not account for. **A5 Delays** forbids going negative to
                # win it back.
                result.delays[-1] = max(
                    0.0, result.delays[-1] - (result.duration - limit)
                )
        # The copy is finished, so the cursor stops naming the last Step copied.
        # `compile_movements` appends its precision pre-stop to this very object, and
        # that release belongs to no component.
        result.current_origin = NO_COMPONENT
        return result


async def activate(hwnd: int) -> bool:
    """
    Activates the window associated with the handle.
    Any key press or mouse click will be sent to the active window.
    :return: None
    """
    acquired = False
    if GetForegroundWindow() != hwnd:
        acquired = await SharedResources.focus_lock.acquire()
        _bring_to_front(hwnd)

    elif not acquired and not SharedResources.focus_lock.locked():
        acquired = await SharedResources.focus_lock.acquire()
    return acquired


def _bring_to_front(hwnd: int) -> None:
    """
    The focus switch itself, made while holding the focus lock: every key of the
    window losing focus is released first (ADR 0002's load-bearing assumption), then
    `hwnd` is brought to the foreground. A hold running on the window losing focus
    keeps running, and presses its keys again on its next Step.
    """
    logger.debug("Activating window %s", hwnd)
    _release_and_reconcile(GetForegroundWindow())
    Dispatch("WScript.Shell").SendKeys("%")
    SetForegroundWindow(hwnd)


def release_all(hwnd: int | None = None) -> None:
    """
    Releases every key the Held-Keys Ledger holds for the window, then clears its
    entry. This is one of the two reconciliation points against physical key state -
    the other being the session-start sweep - so it also releases any key found down
    that the ledger did not know about (a human keystroke, or a leftover from a
    previous Session).

    It ends every hold running on the window first (`end_holds`), so the keys stay
    up: a Session ending, `KILL`, a chat message. The focus switch's release, which a
    hold outlives, is `_release_and_reconcile` alone.
    :param hwnd: Handle to the window to release the keys from. Defaults to foreground.
    :return: None
    """
    require_main_process("release_all")
    if hwnd is None:
        hwnd = GetForegroundWindow()
    end_holds(hwnd)
    _release_and_reconcile(hwnd)


def _release_and_reconcile(hwnd: int) -> None:
    """`release_all` without ending the holds: the focus switch's release."""
    require_main_process("release_all")
    keys_to_release = set(HeldKeysLedger.keys_held(hwnd))
    stragglers = _physically_held(hwnd) - keys_to_release
    if stragglers:
        logger.warning(
            "Keys %s were physically down on window %s without being in the Held-Keys "
            "Ledger. Releasing them as well.",
            sorted(stragglers),
            hwnd,
        )
        keys_to_release |= stragglers
    if keys_to_release:
        logger.debug("Releasing keys %s from window %s", sorted(keys_to_release), hwnd)
    release_keys(sorted(keys_to_release), hwnd)
    HeldKeysLedger.clear(hwnd)


def _physically_held(hwnd: int) -> set[str]:
    """
    The reconciliation sweep itself: one `GetAsyncKeyState` per candidate key. Note the
    query is system-wide, so it describes the physical keyboard rather than this
    window - which is exactly what a reconciliation needs, and why it is only ever
    used while `hwnd` is the foreground window.
    :param hwnd: Handle to the window whose keyboard layout resolves the key names.
    :return: The candidate keys currently down.
    """
    layout = _keyboard_layout_handle(hwnd)
    return {
        key
        for key in HeldKeysLedger.sweep_candidates()
        if HIBYTE(GetAsyncKeyState(_get_virtual_key(key, False, layout))) != 0
    }


def release_directions(hwnd: int | None = None) -> None:
    """
    Releases every direction key the Held-Keys Ledger holds for the window. Unlike
    `release_all` this is not a reconciliation point: it reads the ledger and sends
    nothing for keys the ledger does not hold.

    Note this sends outside the focus lock, so it only reaches `hwnd` while `hwnd` is
    the foreground window. Cancelling a movement Action does not need it - the send
    loop releases directions from inside its own critical section (see
    `focused_inputs`).
    :param hwnd: Handle to the window to release from. Defaults to foreground.
    :return: None
    """
    require_main_process("release_directions")
    if hwnd is None:
        hwnd = GetForegroundWindow()
    held = HeldKeysLedger.keys_held(hwnd)
    _release_keys = [key for key in OPPOSITES if key in held]
    if _release_keys:
        logger.debug("Releasing keys %s from window %s", _release_keys, hwnd)
        release_keys(_release_keys, hwnd)


def input_constructor(
    hwnd: int,
    inputs: Sequence[InputEntry],
    events: Sequence[EventEntry],
    as_unicode: bool = False,
    mouse_data: int | None = None,
) -> list[SendInputStructure]:
    """
    Constructs the input structures for the given inputs and events.
    These must be of the same length. When an item in inputs is a list, the
    corresponding item in events must also be a list. Those are considered as a single
    input array for the purpose of SendInput, so they are sent simultaneously.
    :param hwnd: Handle to the window that will receive the inputs.
    :param inputs: keystrokes (str), mouse coordinates (tuple), None, or a list of those
    :param events: "keydown", "keyup", "click", "mousedown", "mouseup",
        or a list of those
    :param as_unicode: TODO
    :param mouse_data: TODO
    :return: Series of input structures to be sent to the active window with SendInput.
    """
    structures: list[SendInputStructure] = []
    for lst_inputs, lst_events in zip(inputs, events):
        if isinstance(lst_inputs, str):  # Keyboard input
            assert isinstance(lst_events, str)
            assert lst_events in {"keydown", "keyup"}
            HeldKeysLedger.note_sent(lst_inputs)
            input_array_class = Input * 1
            input_array = input_array_class(
                _single_input_constructor(
                    hwnd,
                    lst_inputs,
                    cast(KeyboardEvent, lst_events),
                    as_unicode,
                )
            )
            structures.append(
                (
                    wintypes.UINT(1),
                    ctypes.POINTER(input_array_class)(input_array),
                    wintypes.INT(ctypes.sizeof(Input)),
                )
            )
        elif isinstance(lst_inputs, tuple) and lst_events is None:  # Mouse move input
            x, y = cast(tuple[int, int], lst_inputs)
            input_array_class = Input * 1
            input_array = input_array_class(
                _single_input_mouse_constructor(x, y, None, mouse_data)
            )
            structures.append(
                (
                    wintypes.UINT(1),
                    ctypes.POINTER(input_array_class)(input_array),
                    wintypes.INT(ctypes.sizeof(Input)),
                )
            )
        elif lst_inputs is None:  # Click events
            assert lst_events in {None, "mousedown", "mouseup", "click"}
            input_array_class = Input * 1
            input_array = input_array_class(
                _single_input_mouse_constructor(
                    None,
                    None,
                    cast(MouseEvent | ClickEvent | None, lst_events),
                    mouse_data,
                )
            )
            structures.append(
                (
                    wintypes.UINT(1),
                    ctypes.POINTER(input_array_class)(input_array),
                    wintypes.INT(ctypes.sizeof(Input)),
                )
            )

        elif isinstance(lst_inputs, list) and isinstance(lst_events, list):
            assert len(lst_inputs) == len(lst_events)
            built_inputs: list[Input] = []
            for i, e in zip(lst_inputs, lst_events):
                if isinstance(i, str):
                    assert isinstance(e, str)
                    assert e in {"keydown", "keyup"}
                    built_inputs.append(
                        _single_input_constructor(
                            hwnd, i, cast(KeyboardEvent, e), as_unicode
                        )
                    )
                    HeldKeysLedger.note_sent(i)
                elif isinstance(i, tuple):
                    assert e is None
                    x, y = i
                    built_inputs.append(
                        _single_input_mouse_constructor(x, y, None, mouse_data)
                    )
                elif i is None:
                    assert e in {None, "mousedown", "mouseup", "click"}
                    built_inputs.append(
                        _single_input_mouse_constructor(
                            None,
                            None,
                            cast(MouseEvent | ClickEvent | None, e),
                            mouse_data,
                        )
                    )
                else:
                    raise TypeError(f"Unsupported input item: {i!r}")

            num_inputs = len(built_inputs)
            array_class = Input * num_inputs
            array_pointer = ctypes.POINTER(array_class)
            input_array = array_class()
            for index, value in enumerate(built_inputs):
                input_array[index] = value
            structures.append(
                (
                    wintypes.UINT(num_inputs),
                    array_pointer(input_array),
                    # `sizeof(Input)`, not `sizeof(input_array[0])`: identical for every
                    # non-empty batch, and the empty one has no element 0 to measure. An
                    # empty batch is a delay-only Step - nothing is sent and only its
                    # delay elapses - and `SendInput(0, ...)` returns 0, which is the
                    # success count `_send_input` checks against.
                    wintypes.INT(ctypes.sizeof(Input)),
                )
            )

    return structures


async def focused_inputs(
    hwnd: int,
    inputs: list[SendInputStructure] | None = None,
    delays: list[float] | None = None,
    forced_key_releases: list[str] | None = None,
    keys: list[str | list[str]] | None = None,
    events: list[EVENTS | list[EVENTS]] | None = None,
    compiler: Callable[[InputState | None], KeyboardInputWrapper | None] | None = None,
) -> int:
    """
    Sends the inputs to the active window.
    A small delay is added between each input.
    :param hwnd: handle to the window to send the inputs to.
    :param inputs: input structures to send. Omitted when `compiler` is provided.
    :param delays: delays between each input. Omitted when `compiler` is provided.
    :param forced_key_releases: If provided, these are sure to be released at the end,
    even if the task is cancelled.
    :param keys: The keys each input structure carries, index-aligned with `inputs`.
    :param events: The events each input structure carries, index-aligned with `inputs`.
    :param compiler: Dispatch-time compilation. When provided, the Input Sequence is
    built here - after focus is acquired, from the Held-Keys Ledger - instead of being
    handed in pre-compiled. It is called with the whole `InputState`: held keys and
    typematic owner together. See `compile_and_send`.
    :return: Nbr of inputs successfully sent.

    Note:
        `keys` and `events` are what the Held-Keys Ledger is written from - the input
        structures themselves are opaque C buffers. A Step is recorded only once
        `_send_input` has returned, so the ledger describes the Delivered Prefix
        rather than the Input Sequence when cancellation truncates the loop.
        Callers sending no keyboard input (mouse moves, clicks) leave them None.

        `compiler` exists because held keys shape the *structure* of an Input
        Sequence, so the state it compiles against must be the state at dispatch, in
        this window. Compiling here rather than in the caller keeps the read and the
        first Step inside one focus-lock critical section, and keeps the compile
        window under the same cancellation handling as the send loop.

        Cancellation additionally releases every direction key the ledger holds for
        the window - invariant D2, "after a Preemption, no direction key remains
        down". This is the one release that `forced_key_releases` cannot express:
        that list fires on normal completion too, whereas a Continuation carries its
        direction key across the route-cycle boundary on purpose. Being here rather
        than in a task done-callback keeps the release inside the focus-lock critical
        section, so it reaches this client rather than whichever one the preempting
        Action has meanwhile brought to the foreground.
    """
    require_main_process("focused_inputs")
    res = 0
    acquired = False
    cancelled = False
    # The sequence's Correlation ID, once a `compiler` has produced it: the key
    # records of its Steps and of the releases below carry it.
    correlation_id: str | None = None
    try:
        acquired = await activate(hwnd)

        origins: list[int] | None = None
        if compiler is not None:
            structure = compiler(get_input_state(hwnd))
            if structure is None:
                return res
            inputs = structure.c_input
            delays = structure.delays
            keys = structure.keys
            events = structure.events
            forced_key_releases = structure.forced_key_releases
            origins = structure.origins
            correlation_id = structure.correlation_id

        # Either a `compiler` produced them just above, or the caller handed them in.
        assert inputs is not None, "focused_inputs needs inputs or a compiler"
        assert delays is not None, "focused_inputs needs delays or a compiler"

        for i in range(len(inputs)):
            _send_input(inputs[i])
            res += 1
            if keys is not None and events is not None:
                _record_delivered(
                    hwnd,
                    keys[i],
                    events[i],
                    "step",
                    None if origins is None else _origin(origins[i]),
                    correlation_id,
                )
            await asyncio.sleep(delays[i])
        return res

    except asyncio.CancelledError:
        cancelled = True
        raise

    except Exception:
        raise

    finally:
        held = HeldKeysLedger.keys_held(hwnd)
        keys_to_release = {k for k in forced_key_releases or () if k in held}
        if cancelled:
            keys_to_release.update(k for k in OPPOSITES if k in held)
        if keys_to_release:
            release_keys(sorted(keys_to_release), hwnd, correlation_id=correlation_id)
        if acquired:
            SharedResources.focus_lock.release()


async def compile_and_send(
    hwnd: int,
    compiler: Callable[[InputState | None], KeyboardInputWrapper | None],
) -> int:
    """
    The live path's entry point: an ActionRequest procedure that carries the plan
    rather than a compiled Input Sequence, and compiles it at dispatch.

    Acquire focus -> read the Held-Keys Ledger for `hwnd` -> compile through the
    `initial_state` seam -> stream the Steps, all inside one critical section.
    A DecisionMaker deciding in its own process cannot do the read: only Main Process
    owns a ledger, and by dispatch its snapshot would be stale anyway (see ADR 0002).
    :param hwnd: Handle to the client window the sequence targets.
    :param compiler: Called with the `InputState` the ledger reports for `hwnd` - the
    movement keys held, the typematic owner, and how long it has owned; returns the
    Input Sequence to send, or None when there is nothing to send.
    :return: Nbr of inputs successfully sent.
    """
    return await focused_inputs(hwnd, compiler=compiler)


# --- Desired Keys: a hold --------------------------------------------------

#: The keys a hold manages, in the order it presses them: the only keys it presses
#: or releases, so a key another Action holds (a skill key mid-cast) is never its
#: business. A vertical key goes after a horizontal one, so it owns typematic, as a
#: walk into a rope's `secondary_direction` does in `movements_v2.move`.
DIRECTIONS: tuple[str, ...] = ("left", "right", "up", "down")


@dataclass(frozen=True)
class HoldReport:
    """
    What a hold hands its `result_callbacks` on every reconcile: the direction keys
    that stayed down since the previous reconcile, and for how many seconds. Summed
    by the reader, it is how long each key was held, which a key held against a wall
    still counts (the Delivery Gate).
    """

    keys: frozenset[str]
    seconds: float


#: Every running hold, per client window, by its task. `end_holds` cancels them.
_holds: dict[int, dict[asyncio.Task[Any], _Hold]] = {}


def end_holds(hwnd: int) -> None:
    """
    Cancel every hold running on `hwnd`, so that none presses again. Called by
    `release_all`, and by Discord `PAUSE`'s release, each of which releases the
    keys itself at once.

    So a hold ended here releases nothing as it ends: its clean-up runs a loop
    iteration later, by when the caller may have pressed a direction of its own
    (a Reflex's jump), which the hold would release mid-sequence.
    :param hwnd: Handle to the client window.
    """
    try:
        current = asyncio.current_task()
    except RuntimeError:  # no running loop: a Session starting or ending
        current = None
    for task, hold in list(_holds.get(hwnd, {}).items()):
        if task is not current:
            hold.ended = True
            task.cancel()


async def hold_keys(
    hwnd: int,
    desired: Iterable[str],
    lease: float = 0.4,
    *,
    updates: Updates | None = None,
) -> None:
    """
    Keep the **Desired Keys** down on `hwnd` until the lease runs out: an Action
    procedure that holds direction keys, rather than a script that presses them.

    Each reconcile reads the Held-Keys Ledger and sends only the differences: the
    direction keys held and not desired go up, the desired ones not held go down, in
    one Step. Keys in both stay down, and a desired set that agrees with the ledger
    sends nothing. Between reconciles it repeats the key that owns typematic, if it
    is desired, at the cadence `movements_v2` fills a walk with: the first repeat
    `TYPEMATIC_DELAY` after this hold pressed it, then every `typematic_delay`. A key
    that does not own typematic stays down silently (**A7**).

    **The focus lock is taken for each Step only**, so another Action runs between
    two of them. A Step waits for the lock, then brings `hwnd` to the front if a
    focus switch took it away. That switch released the keys (ADR 0002), so the
    Step presses them again.

    **Superseding.** Sent with `supersedes_itself`, a newer request with the same
    identifier reaches the running hold through `updates` instead of cancelling it:
    its desired keys and lease replace these, and the hold reconciles at once. Its
    Steps then carry the newer request's Correlation ID.

    **Releases.** When the lease runs out, the direction keys are released (cause
    ``lease``), so a stalled Engine never leaves a key down. A cancellation (a
    Preemption) releases every direction key the ledger holds (D2). One by
    `end_holds` releases nothing: its caller has released them already.

    :param hwnd: Handle to the client window.
    :param desired: The direction keys that should be down now; empty releases them.
        Never both keys of an axis.
    :param lease: Seconds the hold lasts past its last request.
    :param updates: What the Task Manager passes a superseding request's procedure.
    :raises ValueError: A desired key is not a direction, or both of an axis are.
    """
    require_main_process("hold_keys")
    hold = _Hold(hwnd, desired, lease, updates)
    task = asyncio.current_task()
    assert task is not None, "a hold runs as a task"
    _holds.setdefault(hwnd, {})[task] = hold
    try:
        await hold.run()
    finally:
        _holds[hwnd].pop(task, None)
        if not _holds[hwnd]:
            del _holds[hwnd]
        # A cancellation, or a raise: every direction key goes up (D2). After the
        # lease ran out, the ledger holds none and nothing is sent. After
        # `end_holds`, its caller released them, and may have pressed since.
        left_down = sorted(set(HeldKeysLedger.keys_held(hwnd)) & set(DIRECTIONS))
        if left_down and not hold.ended:
            release_keys(left_down, hwnd, correlation_id=hold.correlation_id)


@dataclass(frozen=True)
class _HoldStep:
    """One Step of a hold: its keys and events, and whether it is a repeat."""

    keys: list[str]
    events: list[EVENTS]
    presses: list[str]
    repeat: bool


class _Hold:
    """One running hold: its Desired Keys, its lease, and its repeat clock."""

    def __init__(
        self,
        hwnd: int,
        desired: Iterable[str],
        lease: float,
        updates: Updates | None,
    ) -> None:
        self.hwnd = hwnd
        self.updates = updates
        self.loop = asyncio.get_running_loop()
        self.desired: frozenset[str] = _desired_keys(desired)
        self.deadline = self.loop.time() + lease
        self.correlation_id = (
            None if updates is None else updates.request.correlation_id
        )
        # The key this hold pressed and has not repeated yet: its first repeat waits
        # out the typematic delay. A key owning on its own (held going in, or
        # repeated already) repeats at the cadence.
        self.pressed: str | None = None
        self.gap = next(typematic_delay)
        # What the previous reconcile left down, and when: the next report's base.
        self.reported_at = self.loop.time()
        self.reported_keys: frozenset[str] = frozenset()
        #: Set by `end_holds`: the caller releases the keys, not this hold.
        self.ended = False

    async def run(self) -> None:
        while True:
            if self.loop.time() >= self.deadline:
                self.desired = frozenset()
                await self.reconcile("lease")
                return
            await self.reconcile("hold")
            await self.wait()

    async def reconcile(self, cause: KeyCause) -> None:
        """Send the Step the ledger and the Desired Keys call for, if any; report."""
        held_before = _directions_held(self.hwnd)
        if self.step(get_input_state(self.hwnd)) is not None:
            async with _focus_for_step(self.hwnd):
                # Read again inside the lock: the wait for it, or the focus switch,
                # may have changed what is down.
                step = self.step(get_input_state(self.hwnd))
                if step is not None:
                    self.send(step, cause)
        now = self.loop.time()
        report = HoldReport(self.reported_keys & held_before, now - self.reported_at)
        self.reported_at = now
        self.reported_keys = _directions_held(self.hwnd)
        if self.updates is not None:
            self.updates.report(report)

    def step(self, state: InputState) -> _HoldStep | None:
        """The Step due now, or None."""
        held = state.held_keys
        releases = [key for key in DIRECTIONS if key in held - self.desired]
        presses = [key for key in DIRECTIONS if key in self.desired - held]
        if releases or presses:
            ups: list[EVENTS] = ["keyup"] * len(releases)
            downs: list[EVENTS] = ["keydown"] * len(presses)
            return _HoldStep(releases + presses, ups + downs, presses, repeat=False)
        owner = state.typematic_owner
        if (
            owner is not None
            and owner in self.desired
            and state.owner_elapsed >= self.repeat_after(owner)
        ):
            return _HoldStep([owner], ["keydown"], [owner], repeat=True)
        return None

    def repeat_after(self, owner: str) -> float:
        """How long after its last keydown `owner` repeats."""
        return TYPEMATIC_DELAY if owner == self.pressed else self.gap

    def send(self, step: _HoldStep, cause: KeyCause) -> None:
        """One Step: to the client, then to the ledger and the key times."""
        structure = input_constructor(self.hwnd, [step.keys], [step.events])[0]
        _send_input(structure)
        _record_delivered(
            self.hwnd,
            list(step.keys),
            list(step.events),
            cause,
            None,
            self.correlation_id,
        )
        if step.repeat:
            self.pressed = None
            self.gap = next(typematic_delay)
        else:
            # The last keydown owns typematic; a release-only Step leaves no owner.
            self.pressed = step.presses[-1] if step.presses else None

    async def wait(self) -> None:
        """Until the next repeat is due, the lease runs out, or an update arrives."""
        until = self.deadline
        state = get_input_state(self.hwnd)
        owner = state.typematic_owner
        if owner is not None and owner in self.desired:
            due = self.repeat_after(owner) - state.owner_elapsed
            until = min(until, self.loop.time() + max(due, 0.0))
        timeout = max(until - self.loop.time(), 0.0)
        if self.updates is None:
            await asyncio.sleep(timeout)
        elif await self.updates.wait(timeout):
            request = self.updates.request
            self.take(request.args, request.kwargs)
            self.correlation_id = request.correlation_id

    def take(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
        """A superseding request's arguments: its Desired Keys and a new lease."""
        hwnd, desired, lease = _hold_arguments(*args, **kwargs)
        if hwnd != self.hwnd:
            logger.error(
                "A hold on %s was superseded by a request for %s; ignored.",
                self.hwnd,
                hwnd,
            )
            return
        self.desired = _desired_keys(desired)
        self.deadline = self.loop.time() + lease


def _hold_arguments(
    hwnd: int, desired: Iterable[str], lease: float = 0.4
) -> tuple[int, Iterable[str], float]:
    """`hold_keys`'s own arguments, read off a superseding request's."""
    return hwnd, desired, lease


def _desired_keys(desired: Iterable[str]) -> frozenset[str]:
    keys = frozenset(desired)
    if not keys <= set(DIRECTIONS):
        raise ValueError(f"A hold holds direction keys only, not {sorted(keys)}")
    if {"left", "right"} <= keys or {"up", "down"} <= keys:
        raise ValueError(f"A hold never holds both keys of an axis: {sorted(keys)}")
    return keys


def _directions_held(hwnd: int) -> frozenset[str]:
    return HeldKeysLedger.keys_held(hwnd) & frozenset(DIRECTIONS)


@contextlib.asynccontextmanager
async def _focus_for_step(hwnd: int) -> AsyncGenerator[None]:
    """
    The focus lock, for one Step of a hold: waited for, then `hwnd` brought to the
    front if it is not. Unlike `activate`, it always takes the lock, so the Step
    never lands inside another Action's critical section.
    """
    async with SharedResources.focus_lock:
        if GetForegroundWindow() != hwnd:
            _bring_to_front(hwnd)
        yield


def get_held_movement_keys(hwnd: int) -> list[str]:
    """
    Returns a list of the currently held movement keys, read from the Held-Keys Ledger.
    Only Main Process owns a ledger, so a call from an Engine process reports none held
    (and warns once) - live compilation must be fed ledger state at dispatch instead.
    :param hwnd: Handle to the client window.
    :return: The movement keys currently down for that client.
    """
    held = HeldKeysLedger.keys_held(hwnd)
    return [key for key in OPPOSITES if key in held]


def get_input_state(hwnd: int) -> InputState:
    """
    The compiler seam's start state, read from the Held-Keys Ledger: the movement keys
    held for this client, the key that owns typematic, and how long it has owned.

    `held_keys` is narrowed to movement keys, which is what the seam has always
    described - held state shapes a movement's structure and no other key's does. The
    owner is deliberately *not* narrowed: a teleport or skill key can own typematic, and
    collapsing that into "nobody owns" would wrongly forbid `teleport`'s own skill-key
    fill, which is legal precisely because its first Step is a genuine press.

    Only Main Process owns a ledger, so a call from an Engine process reports nothing
    held and nobody owning (and warns once) - live compilation must be fed this at
    dispatch instead.
    :param hwnd: Handle to the client window.
    :return: The state to compile that client's next Input Sequence against.
    """
    state = HeldKeysLedger.input_state(hwnd)
    return replace(
        state, held_keys=frozenset(key for key in OPPOSITES if key in state.held_keys)
    )


def _send_input(structure: SendInputStructure) -> None:
    """
    Sends the input structure to the active window.
    :param structure: A single input structure.
    :return:
    """
    failure_count = 0
    count = int(structure[0].value)
    array_class = Input * count
    pointer = ctypes.POINTER(array_class)
    send_input: Any = _EXPORTED_FUNCTIONS["SendInput"]
    send_input.argtypes = [wintypes.UINT, pointer, wintypes.INT]
    while send_input(*structure) != count:
        logger.error("Failed to send input %s", structure)
        failure_count += 1
        if failure_count > 10:
            logger.critical("Unable to send structure %s to active window", structure)
            raise RuntimeError(f"Unable to send structure {structure} to active window")


def _single_input_constructor(
    hwnd: int,
    key: str,
    event: KeyboardEvent,
    as_unicode: bool = False,
) -> Input:
    """
    Constructs a single input structure for the given key and event.
    :param hwnd:
    :param key:
    :param event:
    :param as_unicode:
    :return:
    """
    assert isinstance(key, str)
    assert isinstance(event, str)
    assert event in ["keyup", "keydown"], f"Event type {event} is not supported"
    flags = KEYEVENTF_EXTENDEDKEY if key in EXTENDED_KEYS else 0
    vk_key = _get_virtual_key(key, False, _keyboard_layout_handle(hwnd))
    if as_unicode:
        assert len(key) == 1, (
            f"Key {key} must be a single character when as_unicode=True"
        )
        scan_code = _get_virtual_key(key, True, _keyboard_layout_handle(hwnd))
        vk_key = 0
        flags |= KEYEVENTF_UNICODE
    else:
        scan_code = _EXPORTED_FUNCTIONS["MapVirtualKeyExW"](
            vk_key,
            MAPVK_VK_TO_VSC_EX,
            _keyboard_layout_handle(hwnd),
        )
    flags = flags | KEYEVENTF_KEYUP if event == "keyup" else flags

    keybd_input = KeyBdInputStruct(
        wintypes.WORD(vk_key),
        wintypes.WORD(scan_code),
        wintypes.DWORD(flags),
        wintypes.DWORD(0),
        None,
    )
    input_struct = Input(type=KEYBOARD, structure=CombinedInput(ki=keybd_input))
    return input_struct


def _single_input_mouse_constructor(
    x: int | None,
    y: int | None,
    event: MouseEvent | ClickEvent | None,
    mouse_data: int | None,
) -> Input:
    """
    :param x: Absolute X target mouse cursor position.
    :param y: Absolute Y target mouse cursor position.
    :param event: Whether the event is a click, down or up, or nothing.
    :param mouse_data: Set to 0 unless mouse scroll is used.
    :return:
    """
    if mouse_data is None:
        mouse_data = 0
    flags = 0
    if x is not None and y is not None:
        flags = MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_MOVE
    else:
        x = 0
        y = 0

    if event is not None:
        if event == "mousedown":
            flags |= MOUSEEVENTF_LEFTDOWN
        elif event == "mouseup":
            flags |= MOUSEEVENTF_LEFTUP
        else:
            raise ValueError(f"Event {event} is not supported.")

    assert flags != 0, "Either x, y or event must be provided."
    mouse_input = MouseInputStruct(
        wintypes.LONG(x),
        wintypes.LONG(y),
        wintypes.DWORD(mouse_data),
        wintypes.DWORD(flags),
        wintypes.DWORD(0),
        None,
    )
    input_struct = Input(type=MOUSE, structure=CombinedInput(mi=mouse_input))
    return input_struct


def _remove_num_lock() -> None:
    """
    Removes the num lock if it is on.
    :return:
    """
    if GetKeyState(win32con.VK_NUMLOCK) != 0:
        logger.info("NumLock is on. Turning it off.")
        array_class = Input * 2
        array_pointer = ctypes.POINTER(array_class)
        _input = [
            _single_input_constructor(GetForegroundWindow(), "num_lock", "keydown"),
            _single_input_constructor(GetForegroundWindow(), "num_lock", "keyup"),
        ]

        input_array = array_class()
        for index, value in enumerate(_input):
            input_array[index] = value
        _send_input(
            (
                wintypes.UINT(2),
                array_pointer(input_array),
                wintypes.INT(ctypes.sizeof(input_array[0])),
            )
        )


_remove_num_lock()


def release_keys(
    keys: list[str], handle: int | None = None, *, correlation_id: str | None = None
) -> None:
    """
    Releases the given keys.
    :param keys: Keys to release.
    :param handle: Handle to the window to release the keys.
    :param correlation_id: The Correlation ID of the sequence these releases close,
        for their key records (#538). None for a release outside an Action.
    :return: Input structure to release the given keys.
    """
    require_main_process("release_keys")
    if handle is None:
        handle = GetForegroundWindow()
    if keys:
        events: list[Literal["keyup"]] = ["keyup"] * len(keys)
        inputs = input_constructor(
            handle,
            [keys],
            [events],
        )
        if inputs:
            _send_input(inputs[0])
            _record_delivered(
                handle, list(keys), events, "release", correlation_id=correlation_id
            )


def _record_delivered(
    hwnd: int,
    keys: str | list[str],
    events: EVENTS | list[EVENTS] | list[Literal["keyup"]],
    cause: KeyCause,
    origin: int | None = None,
    correlation_id: str | None = None,
) -> None:
    """
    A Step that `_send_input` just delivered: recorded to the Held-Keys Ledger, as it
    always was, and its key transitions buffered as key times (`key_times`, #538).

    The times are stamped first, so they are the moment `SendInput` returned. The
    ledger is read before the Step is recorded to it, which is what tells a keydown
    that presses a key from a typematic repeat. Nothing here writes or awaits: the
    records are written after the send loop next yields.
    :param hwnd: The client window the Step went to.
    :param keys: The key or keys of the Step.
    :param events: The matching event or events.
    :param cause: ``step`` from the send loop, ``release`` from `release_keys`,
        ``hold`` or ``lease`` from a hold.
    :param origin: The Step's Provenance, when it has one.
    :param correlation_id: The sequence's Correlation ID, None outside an Action.
    """
    sent_at = key_times.stamp()
    held_before = HeldKeysLedger.keys_held(hwnd)
    HeldKeysLedger.record_step(hwnd, keys, events)
    key_times.record(
        hwnd, keys, events, held_before, cause, sent_at, origin, correlation_id
    )


def _origin(origin: int) -> int | None:
    """A Step's Provenance for a record: `NO_COMPONENT` is null."""
    return None if origin == NO_COMPONENT else origin
