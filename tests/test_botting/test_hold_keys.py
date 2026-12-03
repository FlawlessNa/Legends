"""
`hold_keys`: the Desired Keys, held in Main Process (#707).

A hold keeps a set of direction keys down. Each reconcile reads the Held-Keys
Ledger and sends only the differences, the key owning typematic repeats at the
walk's cadence, the focus lock is taken per Step, and a newer request with the
same identifier updates the running hold instead of cancelling it.

Everything above the operating system runs as it does live: the Task Manager, the
ledger, the key times, the focus lock and `release_all`. Below it, `SendInput` is
recorded (`tests.sent_input`) and the foreground window is a variable. Time is the
event loop's own, on a virtual clock (`tests.virtual_time`), so a lease of 0.4 s
ends at `loop.time() == 0.4` and two tasks share one clock.
"""

import asyncio
import importlib
import itertools
from collections.abc import Callable, Coroutine, Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from pytest_mock import MockerFixture

from botting.communications.base_parser import BaseParser
from botting.controller.inputs import key_times
from botting.controller.inputs.focused_inputs import (
    HoldReport,
    focused_inputs,
    hold_keys,
    release_all,
)
from botting.controller.inputs.held_keys_ledger import HeldKeysLedger
from botting.controller.inputs.inputs_helpers import TYPEMATIC_DELAY
from botting.controller.inputs.shared_resources import SharedResources
from botting.core.action_data import ActionRequest
from botting.core.async_task_manager import AsyncTaskManager
from botting.core.bot import Bot
from tests import sent_input, virtual_time
from tests.sent_input import SentInput

HANDLE = 4242
OTHER = 5151
HOLD = "Pilot(Tester) hold"
#: The repeat spacing, pinned so the cadence is exact (`typematic_delay`).
GAP = 0.03

focused_inputs_module = importlib.import_module(
    "botting.controller.inputs.focused_inputs"
)


@pytest.fixture(autouse=True)
def reset_ledger() -> Iterator[None]:
    """The ledger is process-wide state: every test starts and ends from empty."""
    HeldKeysLedger.reset()
    yield
    HeldKeysLedger.reset()


class _Client:
    """The send path's fakes: what was sent, the foreground window, the key records."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture) -> None:
        self.foreground = HANDLE
        self.switches: list[int] = []
        self.records: list[tuple[str, dict[str, Any]]] = []
        self.sent: SentInput = sent_input.install(
            monkeypatch, HANDLE, clock=lambda: asyncio.get_running_loop().time()
        )
        virtual_time.ledger_on_loop_time(monkeypatch)
        monkeypatch.setattr(SharedResources, "focus_lock", asyncio.Lock())
        monkeypatch.setattr(
            focused_inputs_module, "typematic_delay", itertools.repeat(GAP)
        )
        monkeypatch.setattr(
            focused_inputs_module, "GetForegroundWindow", lambda: self.foreground
        )
        monkeypatch.setattr(focused_inputs_module, "SetForegroundWindow", self._switch)
        monkeypatch.setattr(focused_inputs_module, "Dispatch", mocker.Mock())
        monkeypatch.setattr(
            key_times,
            "emit_event",
            lambda _id, kind, payload, **_: self.records.append((kind, payload)),
        )

    def _switch(self, hwnd: int) -> None:
        self.switches.append(hwnd)
        self.foreground = hwnd

    def pairs(self) -> list[tuple[str, str]]:
        """Every key event without its time: `(key, event)` in order."""
        return [(step.key, str(step.event)) for step in self.sent.steps]

    def at(self) -> list[tuple[str, str, float]]:
        """Every key event with its time, rounded to the millisecond."""
        return [(s.key, s.event, round(s.at, 3)) for s in self.sent.steps]

    def causes(self) -> list[tuple[str, str, str]]:
        """Every key record: its Event Type, key and cause."""
        key_times.flush()
        return [(kind, p["key"], p["cause"]) for kind, p in self.records]


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture) -> _Client:
    return _Client(monkeypatch, mocker)


@pytest.fixture
def manager(mocker: MockerFixture) -> AsyncTaskManager:
    """A Task Manager with `action.*` telemetry silenced: not this file's."""
    mocker.patch("botting.core.async_task_manager.emit_event")
    return AsyncTaskManager(mocker.Mock())


def _hold(
    desired: set[str],
    lease: float = 0.4,
    *,
    reports: list[object] | None = None,
    correlation_id: str | None = None,
) -> ActionRequest:
    """The request a Pilot would send for its hold."""
    return ActionRequest(
        HOLD,
        hold_keys,
        "Tester",
        priority=1,
        supersedes_itself=True,
        args=(HANDLE, frozenset(desired), lease),
        result_callbacks=[reports.append] if reports is not None else [],
        correlation_id=correlation_id,
    )


async def _until(t: float) -> None:
    """Wait until the loop's clock reads `t`."""
    loop = asyncio.get_running_loop()
    await asyncio.sleep(max(t - loop.time(), 0.0))


def _run(main: Callable[[], Coroutine[Any, Any, None]]) -> None:
    virtual_time.run(main())


async def _settle(manager: AsyncTaskManager) -> None:
    """Let every running Action end, and the clean-up after it run."""
    for request in list(manager.running_tasks.values()):
        assert request.task is not None
        try:
            await request.task
        except asyncio.CancelledError:
            pass
    await asyncio.sleep(0)


# --- Reconciling against the ledger --------------------------------------------


def test_a_hold_presses_its_keys_and_releases_them_when_the_lease_runs_out(
    client: _Client,
) -> None:
    async def main() -> None:
        await hold_keys(HANDLE, {"right"}, lease=0.4)

    _run(main)

    assert client.at() == [("right", "keydown", 0.0), ("right", "keyup", 0.4)]
    assert HeldKeysLedger.keys_held(HANDLE) == frozenset()
    assert client.causes() == [
        ("key.down", "right", "hold"),
        ("key.up", "right", "lease"),
    ]


def test_the_typematic_owner_repeats_at_the_walks_cadence(client: _Client) -> None:
    """The first repeat waits out the typematic delay, then one every `GAP`."""

    async def main() -> None:
        await hold_keys(HANDLE, {"right"}, lease=0.6)

    _run(main)

    downs = [at for key, event, at in client.at() if event == "keydown"]
    assert downs[0] == 0.0
    assert downs[1] == pytest.approx(TYPEMATIC_DELAY)
    assert all(b - a == pytest.approx(GAP) for a, b in itertools.pairwise(downs[1:]))
    assert downs[-1] <= 0.6
    assert client.at()[-1] == ("right", "keyup", 0.6)
    # A repeat is not a transition: one key.down, one key.up.
    assert client.causes() == [
        ("key.down", "right", "hold"),
        ("key.up", "right", "lease"),
    ]


def test_a_key_held_going_in_is_not_pressed_again(client: _Client) -> None:
    """A Continuation: what the ledger already holds is left down."""

    async def main() -> None:
        HeldKeysLedger.record_step(HANDLE, "right", "keydown")
        await hold_keys(HANDLE, {"right"}, lease=0.02)

    _run(main)

    assert client.pairs() == [("right", "keyup")]


def test_a_key_that_does_not_own_typematic_stays_down_silently(
    client: _Client,
) -> None:
    """A7: the skill key that took ownership was released, so nobody repeats."""

    async def main() -> None:
        HeldKeysLedger.record_step(HANDLE, ["right", "x"], ["keydown", "keydown"])
        HeldKeysLedger.record_step(HANDLE, "x", "keyup")
        await hold_keys(HANDLE, {"right"}, lease=1.0)

    _run(main)

    assert client.pairs() == [("right", "keyup")]


@pytest.mark.parametrize(
    "desired",
    [{"right", "left"}, {"up", "down"}, {"right", "x"}],
    ids=["both horizontals", "both verticals", "a skill key"],
)
def test_a_hold_refuses_what_is_not_one_direction_per_axis(
    client: _Client, desired: set[str]
) -> None:
    async def main() -> None:
        await hold_keys(HANDLE, desired)

    with pytest.raises(ValueError, match="A hold"):
        _run(main)
    assert client.pairs() == []


# --- Superseding -----------------------------------------------------------------


def test_the_same_keys_desired_again_send_nothing_and_renew_the_lease(
    client: _Client, manager: AsyncTaskManager
) -> None:
    """{right} held, {right} desired: no Step, and the lease starts again."""

    async def main() -> None:
        await manager._process_request(_hold({"right"}))
        await _until(0.3)
        await manager._process_request(_hold({"right"}))
        await _until(0.35)
        assert client.pairs() == [("right", "keydown")]
        await _settle(manager)

    _run(main)

    assert client.at()[0] == ("right", "keydown", 0.0)
    # No release at 0.4, the first lease's end: the second runs to 0.3 + 0.4.
    assert [k for k in client.at() if k[1] == "keyup"] == [("right", "keyup", 0.7)]
    assert [k for k in client.at() if k[1] == "keydown" and 0.0 < k[2] < 0.5] == []


def test_a_new_direction_releases_the_old_one_and_presses_it(
    client: _Client, manager: AsyncTaskManager
) -> None:
    """{right} -> {left}: release right, press left, in one Step."""

    async def main() -> None:
        await manager._process_request(_hold({"right"}))
        await _until(0.1)
        await manager._process_request(_hold({"left"}))
        await _settle(manager)

    _run(main)

    assert client.at() == [
        ("right", "keydown", 0.0),
        ("right", "keyup", 0.1),
        ("left", "keydown", 0.1),
        ("left", "keyup", 0.5),
    ]


def test_nothing_desired_releases_what_is_held(
    client: _Client, manager: AsyncTaskManager
) -> None:
    """{right} -> {}: release right, then nothing until the lease runs out."""

    async def main() -> None:
        await manager._process_request(_hold({"right"}))
        await _until(0.1)
        await manager._process_request(_hold(set()))
        await _settle(manager)

    _run(main)

    assert client.at() == [("right", "keydown", 0.0), ("right", "keyup", 0.1)]
    assert client.causes() == [
        ("key.down", "right", "hold"),
        ("key.up", "right", "hold"),
    ]


def test_a_superseding_request_does_not_cancel_the_hold(
    client: _Client, manager: AsyncTaskManager
) -> None:
    """No release Step: the running hold takes the request, and keeps its task."""

    async def main() -> None:
        await manager._process_request(_hold({"right"}))
        task = manager.running_tasks[HOLD].task
        await _until(0.1)
        await manager._process_request(_hold({"right", "up"}))
        assert manager.running_tasks[HOLD].task is task
        await _until(0.2)
        assert task is not None
        assert not task.done()
        await _settle(manager)

    _run(main)

    assert client.at()[:2] == [("right", "keydown", 0.0), ("up", "keydown", 0.1)]
    assert [k for k in client.at() if k[2] < 0.5 and k[1] == "keyup"] == []


def test_the_steps_after_an_update_carry_its_correlation_id(
    client: _Client, manager: AsyncTaskManager, mocker: MockerFixture
) -> None:
    ids: list[str | None] = []
    mocker.patch.object(
        key_times,
        "emit_event",
        side_effect=lambda correlation_id, *_a, **_k: ids.append(correlation_id),
    )

    async def main() -> None:
        await manager._process_request(_hold({"right"}, correlation_id="first"))
        await _until(0.1)
        await manager._process_request(_hold({"left"}, correlation_id="second"))
        await _settle(manager)
        key_times.flush()

    _run(main)

    assert ids == ["first", "second", "second", "second"]


def test_a_hold_that_ended_is_replaced_by_the_next_request(
    client: _Client, manager: AsyncTaskManager
) -> None:
    """After its lease, a hold is gone: the next request starts a new one."""

    async def main() -> None:
        await manager._process_request(_hold({"right"}, lease=0.1))
        await _until(0.2)
        assert HOLD not in manager.running_tasks
        await manager._process_request(_hold({"left"}, lease=0.1))
        await _settle(manager)

    _run(main)

    assert client.at() == [
        ("right", "keydown", 0.0),
        ("right", "keyup", 0.1),
        ("left", "keydown", 0.2),
        ("left", "keyup", 0.3),
    ]


def test_an_ended_actions_late_clean_up_keeps_the_request_that_replaced_it(
    manager: AsyncTaskManager,
) -> None:
    """
    A hold whose lease ran out ends on its own, and the next request with its
    identifier can be scheduled before the ended task's clean-up runs. That
    clean-up used to pop the entry by name, and so forgot the new hold: the one
    after it would then start a second hold beside it.
    """
    ended = asyncio.Event()

    async def _ends(**_: object) -> None:
        ended.set()

    async def _runs(**_: object) -> None:
        await asyncio.sleep(10)

    first = ActionRequest(HOLD, _ends, "Tester", supersedes_itself=True)
    second = ActionRequest(HOLD, _runs, "Tester", supersedes_itself=True)

    async def main() -> None:
        await manager._process_request(first)
        # Woken before the ended task's done-callbacks run.
        await ended.wait()
        await manager._process_request(second)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert manager.running_tasks.get(HOLD) is second
        assert second.task is not None
        second.task.cancel()

    _run(main)


# --- Reports ---------------------------------------------------------------------


def test_every_reconcile_reports_the_keys_held_and_for_how_long(
    client: _Client, manager: AsyncTaskManager
) -> None:
    reports: list[object] = []

    async def main() -> None:
        await manager._process_request(_hold({"right"}, reports=reports))
        await _until(0.3)
        await manager._process_request(_hold({"left"}, reports=reports))
        await _until(0.4)
        await manager._process_request(_hold(set(), reports=reports))
        await _settle(manager)

    _run(main)

    assert all(isinstance(r, HoldReport) for r in reports)
    rounded = [(r.keys, round(r.seconds, 3)) for r in reports]  # pyright: ignore[reportAttributeAccessIssue]
    assert rounded[:3] == [
        (frozenset(), 0.0),  # the first reconcile: nothing was held before it
        (frozenset({"right"}), 0.3),
        (frozenset({"left"}), 0.1),
    ]
    # Then the empty set until the lease ends: nothing held, time still reported.
    assert all(keys == frozenset() for keys, _ in rounded[3:])
    assert sum(s for _, s in rounded) == pytest.approx(0.8)


def test_a_cancelled_hold_reports_nothing_more(
    client: _Client, manager: AsyncTaskManager
) -> None:
    reports: list[object] = []

    async def main() -> None:
        await manager._process_request(_hold({"right"}, reports=reports))
        await _until(0.1)
        task = manager.running_tasks[HOLD].task
        assert task is not None
        task.cancel()
        await _settle(manager)

    _run(main)

    assert len(reports) == 1


# --- Releases: D2, PAUSE, KILL, release_all ---------------------------------------


def test_a_higher_priority_preempting_the_hold_releases_every_direction_key(
    client: _Client, manager: AsyncTaskManager
) -> None:
    """D2: after a Preemption, no direction key remains down."""

    async def _cast() -> None:
        return None

    async def main() -> None:
        await manager._process_request(_hold({"right", "up"}, lease=5.0))
        await _until(0.1)
        await manager._process_request(
            ActionRequest(
                "Pilot(Tester) cast",
                _cast,
                "Tester",
                priority=2,
                cancel_tasks=[HOLD],
            )
        )
        await _settle(manager)
        await _until(1.0)

    _run(main)

    assert client.pairs() == [
        ("right", "keydown"),
        ("up", "keydown"),
        ("right", "keyup"),
        ("up", "keyup"),
    ]
    assert HeldKeysLedger.keys_held(HANDLE) == frozenset()


def test_discord_pause_ends_the_hold_and_its_keys_stay_up(
    client: _Client, manager: AsyncTaskManager
) -> None:
    """`Bot.pause`'s release, run in Main: the hold does not press again."""

    async def main() -> None:
        await manager._process_request(_hold({"right"}, lease=5.0))
        await _until(0.1)
        await Bot._release_movement_keys(HANDLE)  # pyright: ignore[reportPrivateUsage]
        await _until(2.0)
        assert HOLD not in manager.running_tasks

    _run(main)

    # Its release sends every direction's keyup, held or not, as it always has.
    assert client.pairs()[0] == ("right", "keydown")
    assert ("right", "keyup") in client.pairs()
    assert all(event == "keyup" for _, event in client.pairs()[1:])
    assert HeldKeysLedger.keys_held(HANDLE) == frozenset()


def test_release_all_ends_the_hold_and_its_keys_stay_up(
    client: _Client, manager: AsyncTaskManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(focused_inputs_module, "_physically_held", lambda hwnd: set())

    async def main() -> None:
        await manager._process_request(_hold({"right"}, lease=5.0))
        await _until(0.1)
        release_all(HANDLE)
        await _until(2.0)
        assert HOLD not in manager.running_tasks

    _run(main)

    assert client.pairs() == [("right", "keydown"), ("right", "keyup")]


def test_a_direction_pressed_right_after_release_all_is_not_released_by_the_hold(
    client: _Client, manager: AsyncTaskManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    #714's review: the hold ended by `release_all` cleans up a loop iteration
    later. A caller that presses a direction before its first `await` (a Reflex's
    jump) must keep it: the hold released its keys through `release_all` already.
    """
    monkeypatch.setattr(focused_inputs_module, "_physically_held", lambda hwnd: set())

    def press(key: str) -> None:
        structure = focused_inputs_module.input_constructor(
            HANDLE, [[key]], [["keydown"]]
        )[0]
        focused_inputs_module._send_input(structure)  # pyright: ignore[reportPrivateUsage]
        focused_inputs_module._record_delivered(  # pyright: ignore[reportPrivateUsage]
            HANDLE, [key], ["keydown"], "step", None, None
        )

    async def main() -> None:
        await manager._process_request(_hold({"right"}, lease=5.0))
        await _until(0.1)
        release_all(HANDLE)
        press("right")
        press("left")
        await _until(2.0)
        assert HOLD not in manager.running_tasks

    _run(main)

    assert client.pairs() == [
        ("right", "keydown"),
        ("right", "keyup"),
        ("right", "keydown"),
        ("left", "keydown"),
    ]
    assert HeldKeysLedger.keys_held(HANDLE) == frozenset({"right", "left"})


def test_discord_kill_releases_the_keys(
    client: _Client, manager: AsyncTaskManager
) -> None:
    """
    `KILL` raises `KeyboardInterrupt` out of the event loop; the loop's tasks are
    then cancelled, the hold with them, and its cancellation releases its keys.
    """
    kill = BaseParser.kill(SimpleNamespace(_kill=BaseParser._kill))  # pyright: ignore[reportArgumentType, reportPrivateUsage]

    async def main() -> None:
        await manager._process_request(_hold({"right"}, lease=5.0))
        await _until(0.1)
        await manager.queue.put(kill)
        await manager.start()

    with pytest.raises(KeyboardInterrupt):
        _run(main)

    assert client.pairs() == [("right", "keydown"), ("right", "keyup")]


# --- The focus lock, per Step ------------------------------------------------------


def test_an_action_of_the_same_priority_runs_between_two_hold_steps(
    client: _Client, manager: AsyncTaskManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A potion for the same client, sent while the hold walks right: its Steps run
    inside its own critical section, 0.6 s to 0.7 s. The Pilot turns left at
    0.65 s, inside it: that Step waits for the lock, and lands at 0.7 s.
    """

    async def _activate(hwnd: int) -> bool:
        await SharedResources.focus_lock.acquire()
        return True

    monkeypatch.setattr(focused_inputs_module, "activate", _activate)

    async def _potion() -> int:
        return await focused_inputs(
            HANDLE,
            focused_inputs_module.input_constructor(
                HANDLE, ["a", "a"], ["keydown", "keyup"]
            ),
            [0.1, 0.0],
            keys=["a", "a"],
            events=["keydown", "keyup"],
        )

    async def main() -> None:
        await manager._process_request(_hold({"right"}, lease=1.0))
        await _until(0.6)
        await manager._process_request(
            ActionRequest("Consumables(Tester)", _potion, "Tester", priority=1)
        )
        await _until(0.65)
        await manager._process_request(_hold({"left"}, lease=0.35))
        await _settle(manager)

    _run(main)

    steps = client.at()
    potion = [i for i, step in enumerate(steps) if step[0] == "a"]
    assert [steps[i] for i in potion] == [("a", "keydown", 0.6), ("a", "keyup", 0.7)]
    # A hold Step before it, and the turn right after it, its keys never inside.
    assert potion[1] == potion[0] + 1
    assert steps[potion[0] - 1] == ("right", "keydown", 0.59)
    assert steps[potion[1] + 1 :] == [
        ("right", "keyup", 0.7),
        ("left", "keydown", 0.7),
        ("left", "keyup", 1.0),
    ]


def test_after_a_focus_switch_released_its_keys_the_next_step_presses_them_again(
    client: _Client, manager: AsyncTaskManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R6: another client takes the focus, which releases the keys (ADR 0002)."""
    monkeypatch.setattr(focused_inputs_module, "_physically_held", lambda hwnd: set())

    async def main() -> None:
        await manager._process_request(_hold({"right"}, lease=5.0))
        await _until(0.1)
        # What another client's Action does when it activates its window.
        focused_inputs_module._bring_to_front(OTHER)  # pyright: ignore[reportPrivateUsage]
        assert HeldKeysLedger.keys_held(HANDLE) == frozenset()
        await _until(0.2)
        await manager._process_request(_hold({"right"}, lease=0.1))
        await _settle(manager)

    _run(main)

    assert client.switches == [OTHER, HANDLE]
    assert client.at() == [
        ("right", "keydown", 0.0),
        ("right", "keyup", 0.1),
        ("right", "keydown", 0.2),
        ("right", "keyup", 0.3),
    ]
