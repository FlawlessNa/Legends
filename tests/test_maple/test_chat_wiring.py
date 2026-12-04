"""
What the bot's DecisionMakers take from the chat reader: `ChatProvider`'s
`CHAT_LINES` and `CHAT_SHOWN`, whether the log is shown (`CheckMobsStillSpawn`),
where the chat starts (the Observation's play area, which the Pilot's hitting reaches
into), and what the character is not looked for in (`perceive`'s on-screen
box). Stubbed readers, no client.
"""

import dataclasses
from typing import Any

import numpy as np
import pytest
from pytest_mock import MockerFixture

from botting.core import Key
from botting.core.bot_data import BotData
from botting.screen import Frame, Reading, Status
from botting.utilities import Box
from maple.decision_makers import CheckMobsStillSpawn, Pilot
from maple.decision_makers.perception import Senses, perceive
from maple.decision_makers.providers import (
    CHAT_LINES,
    CHAT_SHOWN,
    FRAME,
    ChatProvider,
)
from maple.screen.chat import CHAT
from tests.test_maple.serving import serve


def frame(h: int = 300) -> Frame:
    return Frame(np.zeros((h, 400, 3), np.uint8), (400, h), 0.0, True, True)


def _chat(monkeypatch: pytest.MonkeyPatch, reader: object, current: Frame) -> BotData:
    """A Bot's data whose chat reader is `reader`, with `ChatProvider` built."""
    served = serve(monkeypatch, frames=lambda: current, chat=reader)
    served.providers.ensure(ChatProvider)
    return served.data


def test_chat_lines_is_read_only_when_refreshed(
    monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture
) -> None:
    """Each refresh returns what is new since the one before, so nothing reads
    it on its own, not even when it is set up."""
    current = frame()
    reader = mocker.Mock()
    reader.read.return_value = Reading.read([], 1.0)
    data = _chat(monkeypatch, reader, current)

    reader.read.assert_not_called()
    assert data.read(CHAT_LINES).status is Status.ABSENT
    assert data.chat_lines.status is Status.ABSENT, "unported code reads it by name"
    assert data.refresh(CHAT_LINES).value == []
    reader.read.assert_called_once_with(current)


def test_whether_the_chat_is_shown_is_read_only_when_refreshed(
    monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture
) -> None:
    """What `CheckMobsStillSpawn` asks the chat reader, served for its port."""
    current = frame()
    reader = mocker.Mock()
    reader.shown.return_value = Reading.read(True, 1.0)
    data = _chat(monkeypatch, reader, current)

    reader.shown.assert_not_called()
    assert data.read(CHAT_SHOWN).status is Status.ABSENT
    assert data.refresh(CHAT_SHOWN).value is True
    reader.shown.assert_called_once_with(current)


def test_mob_spawn_check_shows_and_hides_the_chat_by_the_reader() -> None:
    """A fresh frame, then `CHAT_SHOWN` read from it, both declared."""
    check = object.__new__(CheckMobsStillSpawn)
    check.data = BotData("T")
    readings = iter(
        [Reading.read(True, 1.0), Reading.read(False, 1.0), Reading.covered(1.0, "x")]
    )
    refreshed: list[Key[Any]] = []

    def refresh(key: Key[Any]) -> object:
        refreshed.append(key)
        return next(readings) if key is CHAT_SHOWN else frame()

    check.refresh = refresh  # type: ignore[method-assign]

    shown = [check._chat_shown() for _ in range(3)]  # pyright: ignore[reportPrivateUsage]

    assert shown == [True, False, None]
    assert refreshed == [FRAME, CHAT_SHOWN] * 3
    assert {FRAME, CHAT_SHOWN} <= set(CheckMobsStillSpawn.reads)
    assert CHAT in CheckMobsStillSpawn.screen_readers


def _senses(**readers: Any) -> Senses:  # noqa: ANN401 - the readers' stand-ins
    return Senses(handle=0, emit=lambda *_: None, **readers)


def test_the_play_area_stops_at_the_chat(mocker: MockerFixture) -> None:
    """Where the Pilot's hitting reaches down to: the chat's top, or the frame's
    bottom when the chat isn't found."""
    reader = mocker.Mock()
    reader.region.return_value = Box(left=10, right=300, top=220, bottom=290)
    assert perceive(frame(h=300), _senses(chat=reader)).play_area.bottom == 220

    reader.region.return_value = None
    assert perceive(frame(h=300), _senses(chat=reader)).play_area.bottom == 300
    assert CHAT in Pilot.screen_readers


def test_the_on_screen_position_hides_the_minimap_and_the_chat_as_read(
    mocker: MockerFixture,
) -> None:
    """The character found inside the minimap or the chat isn't ours: both are
    hidden, where their readers last placed them, in client pixels."""
    minimap = Box(left=20, right=152, top=20, bottom=167)
    chat = Box(left=10, right=300, top=220, bottom=290)
    reader, character = mocker.Mock(), mocker.Mock()
    reader.region.return_value = chat
    character.get_onscreen_position.return_value = None
    senses = _senses(chat=reader, character=character)
    # No minimap reader: the box is the one the Observation before held.
    held = dataclasses.replace(perceive(frame(), senses), minimap_box=minimap)

    perceive(frame(), senses, held)
    assert character.get_onscreen_position.call_args.args[2] == [minimap, chat]

    reader.region.return_value = None
    perceive(frame(), senses)
    assert character.get_onscreen_position.call_args.args[2] == []
