"""
The client state (#707): what Main Process publishes per client for its Engines,
in a `metadata` entry - the priority of the Action holding the client, and the
facing, the last `left`/`right` keydown delivered.
"""

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from pytest_mock import MockerFixture

from botting.controller.inputs.held_keys_ledger import HeldKeysLedger
from botting.core.action_data import ActionRequest
from botting.core.async_task_manager import AsyncTaskManager
from botting.core.client_state import (
    ClientState,
    ClientStates,
    read_client_state,
    state_key,
)
from botting.core.session_manager import SessionManager
from botting.screen import WindowNotFound

HANDLE = 4242
OTHER = 5151


@pytest.fixture(autouse=True)
def reset_ledger() -> Iterator[None]:
    HeldKeysLedger.reset()
    HeldKeysLedger.watch_facing(None)
    yield
    HeldKeysLedger.reset()
    HeldKeysLedger.watch_facing(None)


@pytest.fixture
def metadata() -> dict[str, Any]:
    """The Session's metadata, as a plain dict: a Manager dict behaves alike."""
    return {"ignored_keys": {"logging_queue"}}


def _request(ign: str, priority: int) -> ActionRequest:
    async def _procedure() -> None:
        await asyncio.sleep(10)

    return ActionRequest(
        f"Action({ign}, {priority})", _procedure, ign, priority=priority
    )


# --- The priority holding the client ---------------------------------------------


def test_a_client_holds_the_highest_priority_running_for_it(
    metadata: dict[str, Any],
) -> None:
    states = ClientStates(metadata)
    states.register("Tester", HANDLE)
    states.register("Other", OTHER)

    states.running([_request("Tester", 1), _request("Tester", 3), _request("Other", 2)])

    assert read_client_state(metadata, "Tester").priority == 3
    assert read_client_state(metadata, "Other").priority == 2


def test_no_action_running_is_no_priority(metadata: dict[str, Any]) -> None:
    states = ClientStates(metadata)
    states.register("Tester", HANDLE)
    states.running([_request("Tester", 3)])

    states.running([])

    assert read_client_state(metadata, "Tester") == ClientState(None, None)


def test_an_action_for_every_client_holds_each(metadata: dict[str, Any]) -> None:
    """Discord `KILL` is sent for "All"."""
    states = ClientStates(metadata)
    states.register("Tester", HANDLE)
    states.register("Other", OTHER)

    states.running([_request("All", 999), _request("Tester", 3)])

    assert read_client_state(metadata, "Tester").priority == 999
    assert read_client_state(metadata, "Other").priority == 999


def test_the_task_manager_publishes_while_an_action_runs(
    metadata: dict[str, Any], mocker: MockerFixture
) -> None:
    mocker.patch("botting.core.async_task_manager.emit_event")
    states = ClientStates(metadata)
    states.register("Tester", HANDLE)
    manager = AsyncTaskManager(mocker.Mock(), client_states=states)
    seen: list[int | None] = []

    async def main() -> None:
        request = _request("Tester", 5)
        await manager._process_request(request)
        seen.append(read_client_state(metadata, "Tester").priority)
        assert request.task is not None
        request.task.cancel()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        seen.append(read_client_state(metadata, "Tester").priority)

    asyncio.run(main())

    assert seen == [5, None]


def test_an_entry_is_never_taken_for_a_proxy_request(metadata: dict[str, Any]) -> None:
    """`_monitor_proxy` serves any key not in `ignored_keys`."""
    ClientStates(metadata).register("Tester", HANDLE)

    assert state_key("Tester") in metadata
    assert state_key("Tester") in metadata["ignored_keys"]
    assert "logging_queue" in metadata["ignored_keys"]


def test_an_engine_reads_an_empty_state_before_main_publishes() -> None:
    assert read_client_state({}, "Tester") == ClientState(None, None)


def test_only_a_change_is_written(mocker: MockerFixture) -> None:
    """A hold superseded on every decision changes nothing, and writes nothing."""
    metadata = mocker.MagicMock()
    states = ClientStates(metadata)
    states.register("Tester", HANDLE)
    states.running([_request("Tester", 1)])
    writes = metadata.__setitem__.call_count

    for _ in range(5):
        states.running([_request("Tester", 1)])

    assert metadata.__setitem__.call_count == writes


# --- The facing --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("steps", "facing"),
    [
        pytest.param([], None, id="nothing delivered"),
        pytest.param([("left", "keydown")], "left", id="left"),
        pytest.param([("left", "keydown"), ("right", "keydown")], "right", id="last"),
        pytest.param([("left", "keydown"), ("left", "keyup")], "left", id="released"),
        pytest.param([("right", "keydown"), ("up", "keydown")], "right", id="up"),
        pytest.param([("right", "keydown"), ("x", "keydown")], "right", id="a skill"),
    ],
)
def test_the_facing_is_the_last_left_or_right_keydown(
    steps: list[tuple[str, str]], facing: str | None
) -> None:
    for key, event in steps:
        HeldKeysLedger.record_step(HANDLE, key, event)

    assert HeldKeysLedger.facing(HANDLE) == facing


def test_a_focus_switch_keeps_the_facing() -> None:
    """`release_all` clears what is held; the character still faces that way."""
    HeldKeysLedger.record_step(HANDLE, "left", "keydown")
    HeldKeysLedger.record_step(HANDLE, "left", "keyup")
    HeldKeysLedger.clear(HANDLE)

    assert HeldKeysLedger.facing(HANDLE) == "left"


def test_the_facing_is_per_client() -> None:
    HeldKeysLedger.record_step(HANDLE, "left", "keydown")
    HeldKeysLedger.record_step(OTHER, "right", "keydown")

    assert (HeldKeysLedger.facing(HANDLE), HeldKeysLedger.facing(OTHER)) == (
        "left",
        "right",
    )


def test_a_change_of_facing_is_published_after_the_step(
    metadata: dict[str, Any],
) -> None:
    """Off the send path: written once the send loop yields."""
    states = ClientStates(metadata)
    states.register("Tester", HANDLE)
    HeldKeysLedger.watch_facing(states.faced)
    seen: list[str | None] = []

    async def main() -> None:
        HeldKeysLedger.record_step(HANDLE, "left", "keydown")
        seen.append(read_client_state(metadata, "Tester").facing)
        await asyncio.sleep(0)
        seen.append(read_client_state(metadata, "Tester").facing)
        HeldKeysLedger.record_step(HANDLE, "right", "keydown")
        await asyncio.sleep(0)
        seen.append(read_client_state(metadata, "Tester").facing)

    asyncio.run(main())

    assert seen == [None, "left", "right"]


def test_a_facing_listener_that_raises_never_reaches_the_send_loop(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def _broken(handle: int, facing: str) -> None:
        raise RuntimeError("the Manager process is gone")

    HeldKeysLedger.watch_facing(_broken)

    HeldKeysLedger.record_step(HANDLE, "left", "keydown")

    assert HeldKeysLedger.keys_held(HANDLE) == frozenset({"left"})
    assert "facing listener raised" in caplog.text


# --- The Session publishes it ------------------------------------------------------


def test_the_session_publishes_each_clients_state_in_its_metadata(
    mocker: MockerFixture, tmp_path: Path
) -> None:
    """
    Registered at launch, before any Engine starts; a client whose window is not
    found still gets its priority published.
    """
    manager = mocker.patch("botting.core.session_manager.multiprocessing.Manager")
    manager.return_value.dict.side_effect = dict
    mocker.patch("botting.core.session_manager.new_session_dir", return_value=tmp_path)
    mocker.patch("botting.core.session_manager.logging.config.dictConfig")
    mocker.patch("botting.core.session_manager.full_config")
    mocker.patch("botting.core.session_manager.TelemetryHandler")
    mocker.patch("botting.core.session_manager.logging.handlers.QueueListener")
    mocker.patch("botting.core.session_manager.logging.getLogger")
    mocker.patch("botting.core.session_manager.PeripheralsProcess")
    session = SessionManager(mocker.Mock())
    found, missing = mocker.Mock(), mocker.Mock()
    found.ign, missing.ign = "Tester", "Other"
    found.find_handle.return_value = HANDLE
    missing.find_handle.side_effect = WindowNotFound("no window")

    session._publish_client_states([found, missing])  # pyright: ignore[reportPrivateUsage]
    session.task_manager.client_states.running([_request("Other", 4)])
    HeldKeysLedger.record_step(HANDLE, "right", "keydown")

    assert read_client_state(session.metadata, "Tester") == ClientState(None, "right")
    assert read_client_state(session.metadata, "Other") == ClientState(4, None)
    assert state_key("Tester") in session.metadata["ignored_keys"]
