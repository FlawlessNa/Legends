"""
`AreaWatch` (#580): the alert when someone settles in the Hunting Area, the
Pause it holds on the mob-spawn failsafe meanwhile (D8), the stand-by when
nothing is left to go for (a Claim on `DESTINATION` at the character's spot
until `RESUME`, #710), and the message when they leave.

The Pauses and the Supervisor that holds them are the production ones, and the
keys are served as a Bot serves them; the presence is scripted, one value per
decision, and the clock and the wait between two decisions are stood in for, so
a run of minutes takes no time. Nothing is sent to Main Process: the Actions
are read off the pipe. No game client.
"""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import numpy as np
import pytest
from pytest_mock import MockerFixture

from botting.core import BotData, WindowProvider
from botting.core.supervisor import PauseKind, Supervisor, resolve_pauses
from botting.screen import Frame, Reading
from maple.decision_makers import (
    AreaWatch,
    CheckMobsStillSpawn,
    Pilot,
)
from maple.decision_makers.area_watch import STAND_BY_AFTER, STAND_BY_REASON
from maple.decision_makers.providers import (
    AREA_PRESENCE,
    DESTINATION,
    FRAME,
    HANDLE,
    POSITION,
    WORLD_MAP,
    AreaPresence,
    HuntingAreaProvider,
    PerceptionProvider,
)
from maple.screen.position import PositionSource, VirtualPosition
from maple.telemetry_events import (
    AREA_PLAYER_LEFT,
    AREA_PLAYER_SETTLED,
    AREA_STAND_BY,
)

NOBODY = AreaPresence(settled=False, others=(), free_share=1.0, inside=0)
SETTLED = AreaPresence(settled=True, others=((0.0, 0.0),), free_share=0.5, inside=1)
CROWDED = AreaPresence(settled=True, others=((0.0, 0.0),), free_share=0.0, inside=2)
PIXELS = np.full((4, 6, 3), 9, np.uint8)
HANDLE_VALUE = 4242
#: Where the character stands, and where `DESTINATION` points unclaimed.
HERE = (120.0, -40.0)
HUNTED = (500.0, 0.0)


def _alerts(sent: list[Any]) -> list[Any]:
    return [r for r in sent if r.discord_request is not None]


class _Bot:
    """An `AreaWatch`, the DecisionMakers it pauses, and the Supervisor."""

    def __init__(
        self, mocker: MockerFixture, tmp_path: Path, *, discord: bool = True
    ) -> None:
        self.emitted: list[tuple[str, Any]] = []
        mocker.patch(
            "botting.core.decision_maker.emit_event",
            side_effect=lambda _cid, event_type, payload=None, **_: self.emitted.append(
                (event_type, payload)
            ),
        )
        config = tmp_path / "discord.ini"
        if discord:
            config.write_text("[discord]\n", encoding="utf-8")
        self.now = 1000.0
        #: What `AREA_PRESENCE` reads now.
        self.presence = NOBODY
        #: What `presence` becomes after each wait; the run is cancelled when
        #: it is used up while someone is still settled.
        self.script: list[AreaPresence] = []
        #: What the Pauses on the failsafe were, at each wait.
        self.failsafe_paused: list[bool] = []
        data = BotData("T")
        data.provide(
            AREA_PRESENCE,
            object.__new__(HuntingAreaProvider),
            lambda: self.presence,
            threshold=1e-9,  # read afresh each time
        )
        frame = Frame(PIXELS, (6, 4), 0.0, True, True)
        #: How many times the frame was captured: once, when it is provided.
        self.captures = 0

        def capture() -> Frame:
            self.captures += 1
            return frame

        data.provide(FRAME, object.__new__(PerceptionProvider), capture)
        data.provide(HANDLE, object.__new__(WindowProvider), lambda: HANDLE_VALUE)
        data.provide(
            WORLD_MAP,
            object.__new__(WORLD_MAP.provider),
            lambda: SimpleNamespace(minimap=1),
        )
        #: Where the character is; None when the position is unsure.
        self.here: tuple[float, float] | None = HERE
        data.provide(
            POSITION,
            object.__new__(POSITION.provider),
            self._position,
            threshold=1e-9,
        )
        data.provide(
            DESTINATION,
            object.__new__(DESTINATION.provider),
            lambda: HUNTED,
            threshold=1e-9,
        )
        self.data = data
        self.pipe = Mock()
        self.watch = AreaWatch(
            {},  # pyright: ignore[reportArgumentType] - nothing asks it for a proxy
            data,
            self.pipe,
            discord_config=config,
            clock=lambda: self.now,
            sleep=self._wait,
        )
        self.watch.setup()
        self.rotation = object.__new__(Pilot)
        self.check = object.__new__(CheckMobsStillSpawn)
        self.supervisor = Supervisor(
            "T",
            [self.watch, self.rotation, self.check],
            resolve_pauses([AreaWatch]),
        )

    def _position(self) -> Reading[VirtualPosition]:
        if self.here is None:
            return Reading.unsure(0.0, "a stand-in")
        x, y = self.here
        return Reading.read(VirtualPosition(x, y, PositionSource.FUSED), 0.0)

    async def _wait(self, seconds: float) -> None:
        self.failsafe_paused.append(bool(self.supervisor.held(CheckMobsStillSpawn)))
        self.now += seconds
        if not self.script:
            raise asyncio.CancelledError
        self.presence = self.script.pop(0)

    def decide(self, *presences: AreaPresence) -> None:
        """One decision, which reads `presences[0]` and then each next one after
        a wait; cancelled when they run out while someone is settled."""
        self.presence, *self.script = presences
        try:
            asyncio.run(self.watch._decide())  # pyright: ignore[reportPrivateUsage]
        except asyncio.CancelledError:
            pass

    @property
    def sent(self) -> list[Any]:
        return [call.args[0] for call in self.pipe.send.call_args_list]

    def stand_by(self) -> None:
        """Crowded for the stand-by time: it stands by."""
        self.decide(SETTLED, *[CROWDED] * (int(STAND_BY_AFTER) + 5))

    def destination(self) -> object:
        return self.data.read(DESTINATION)

    def events(self, event_type: str) -> list[Any]:
        return [payload for kind, payload in self.emitted if kind == event_type]

    def paused(self, cls: type) -> list[PauseKind]:
        return [pause.kind for pause in self.supervisor.held(cls)]


@pytest.fixture
def bot(mocker: MockerFixture, tmp_path: Path) -> _Bot:
    return _Bot(mocker, tmp_path)


def test_when_someone_settles_it_alerts_once_with_the_game_window(bot: _Bot) -> None:
    bot.decide(SETTLED, SETTLED, SETTLED, SETTLED)

    [alert] = _alerts(bot.sent)
    assert alert.discord_request.img is PIXELS or np.array_equal(
        alert.discord_request.img, PIXELS
    )
    assert "settled" in alert.discord_request.msg
    assert bot.events(AREA_PLAYER_SETTLED) == [{"inside": 1, "free_share": 0.5}]
    assert len(bot.sent) == 1, "the alert is the only Action: no key, no cancel"
    assert alert.cancel_tasks == []


def test_the_alert_shows_the_latest_frame_and_captures_nothing(bot: _Bot) -> None:
    """A refresh would block the loop for a pass or two (#721): the alert
    shows the latest Observation's frame, a gap old at most."""
    bot.decide(SETTLED, SETTLED, SETTLED, SETTLED)

    assert len(_alerts(bot.sent)) == 1
    assert bot.captures == 1


def test_it_alerts_again_for_the_next_player_who_settles(bot: _Bot) -> None:
    bot.decide(SETTLED, NOBODY)
    bot.decide(SETTLED, NOBODY)

    assert len(bot.events(AREA_PLAYER_SETTLED)) == 2
    assert len(bot.events(AREA_PLAYER_LEFT)) == 2


def test_d8_the_failsafe_is_paused_from_settled_until_it_ends(bot: _Bot) -> None:
    assert bot.paused(CheckMobsStillSpawn) == []

    bot.decide(SETTLED, SETTLED, SETTLED, NOBODY)

    assert bot.failsafe_paused == [True, True, True]
    assert bot.paused(CheckMobsStillSpawn) == [], "released when settled ends"
    assert bot.paused(Pilot) == []


def test_d8_the_pause_is_released_when_area_watch_is_cancelled(bot: _Bot) -> None:
    bot.decide(SETTLED, SETTLED)  # cancelled while still settled

    assert bot.failsafe_paused == [True, True]
    assert bot.paused(CheckMobsStillSpawn) == []


def test_a_cancelled_area_watch_resumed_does_not_alert_twice(bot: _Bot) -> None:
    bot.decide(SETTLED, SETTLED)
    bot.decide(SETTLED, SETTLED)

    assert len(bot.events(AREA_PLAYER_SETTLED)) == 1
    assert len(_alerts(bot.sent)) == 1
    assert bot.failsafe_paused == [True, True, True, True]


def test_it_stands_by_once_nothing_is_left_for_the_stand_by_time(bot: _Bot) -> None:
    """#710: the Pilot is not paused: it still hits what comes into reach."""
    bot.stand_by()

    [_, alert] = _alerts(bot.sent)
    assert "standing by" in alert.discord_request.msg
    assert "still hits" in alert.discord_request.msg
    assert np.array_equal(alert.discord_request.img, PIXELS)
    assert [r.cancel_tasks for r in bot.sent] == [[], []], "no key, no cancel"
    assert bot.events(AREA_STAND_BY) == [{"inside": 2, "free_share": 0.0}]
    assert bot.paused(Pilot) == []
    assert bot.paused(CheckMobsStillSpawn) == [PauseKind.USER]
    assert bot.paused(AreaWatch) == []


def test_standing_by_claims_the_destination_at_its_spot_until_resume(
    bot: _Bot,
) -> None:
    bot.stand_by()

    async def scenario() -> None:
        holding = asyncio.create_task(bot.watch._stand_by_here())  # pyright: ignore[reportPrivateUsage]
        await asyncio.sleep(0)
        claim = bot.data.claim_on(DESTINATION)
        assert claim is not None
        assert claim.reason == STAND_BY_REASON
        assert bot.destination() == HERE
        await asyncio.sleep(0.01)
        assert not holding.done(), "held until RESUME"

        bot.supervisor.resume_for_user()
        await asyncio.wait_for(holding, 1.0)

    asyncio.run(scenario())

    assert bot.data.claim_on(DESTINATION) is None
    assert bot.destination() == HUNTED
    assert bot.paused(CheckMobsStillSpawn) == []
    # The next decision of the loop does nothing.
    asyncio.run(bot.watch._stand_by_here())  # pyright: ignore[reportPrivateUsage]
    assert bot.data.claim_on(DESTINATION) is None


def test_a_resume_while_area_watch_was_paused_ends_the_stand_by(bot: _Bot) -> None:
    """A GM's line paused it, its Claim went with the loop; RESUME came then."""
    bot.stand_by()
    bot.supervisor.resume_for_user()

    asyncio.run(bot.watch._stand_by_here())  # pyright: ignore[reportPrivateUsage]

    assert bot.data.claim_on(DESTINATION) is None


def test_a_cancelled_stand_by_releases_its_claim_and_takes_it_again(
    bot: _Bot,
) -> None:
    """Paused (a GM's line): released; running again: claimed where it is now."""
    bot.stand_by()

    async def hold_then_cancel() -> None:
        holding = asyncio.create_task(bot.watch._stand_by_here())  # pyright: ignore[reportPrivateUsage]
        await asyncio.sleep(0)
        holding.cancel()
        await asyncio.gather(holding, return_exceptions=True)

    asyncio.run(hold_then_cancel())
    assert bot.data.claim_on(DESTINATION) is None

    bot.here = (130.0, -40.0)
    assert asyncio.run(_claimed_now(bot)) == (130.0, -40.0)


async def _claimed_now(bot: _Bot) -> object:
    """Start the stand-by loop's decision, and stop it once it claims: what
    `DESTINATION` served meanwhile."""
    holding = asyncio.create_task(bot.watch._stand_by_here())  # pyright: ignore[reportPrivateUsage]
    await asyncio.sleep(0)
    assert bot.data.claim_on(DESTINATION) is not None
    served = bot.destination()
    holding.cancel()
    await asyncio.gather(holding, return_exceptions=True)
    return served


def test_an_unsure_position_claims_nothing_until_the_next_decision(
    bot: _Bot,
) -> None:
    bot.stand_by()
    bot.here = None

    asyncio.run(bot.watch._stand_by_here())  # pyright: ignore[reportPrivateUsage]

    assert bot.data.claim_on(DESTINATION) is None


def test_it_does_not_stand_by_before_the_stand_by_time(bot: _Bot) -> None:
    bot.decide(SETTLED, *[CROWDED] * (int(STAND_BY_AFTER) - 5))

    assert bot.events(AREA_STAND_BY) == []
    assert bot.paused(Pilot) == []


def test_a_break_in_the_crowding_restarts_the_stand_by_time(bot: _Bot) -> None:
    half = int(STAND_BY_AFTER) - 20
    bot.decide(SETTLED, *[CROWDED] * half, SETTLED, *[CROWDED] * half)

    assert bot.events(AREA_STAND_BY) == []


def test_it_stands_by_again_only_after_free_share_rose_and_fell(bot: _Bot) -> None:
    ticks = int(STAND_BY_AFTER) + 5
    # `RESUME` is never asked about: the long crowding alone stands by once.
    bot.decide(SETTLED, *[CROWDED] * (2 * ticks))
    assert len(bot.events(AREA_STAND_BY)) == 1

    # Crowded again with no rise in between: no second stand-by. After a rise
    # to above 0, each long crowding stands by once more.
    bot.decide(CROWDED, *[CROWDED] * ticks)
    assert len(bot.events(AREA_STAND_BY)) == 1
    bot.decide(SETTLED, *[CROWDED] * ticks, SETTLED, *[CROWDED] * ticks)
    assert len(bot.events(AREA_STAND_BY)) == 3


def test_when_settled_ends_it_says_so(bot: _Bot) -> None:
    bot.decide(SETTLED, SETTLED, NOBODY)

    assert len(bot.events(AREA_PLAYER_LEFT)) == 1
    last = _alerts(bot.sent)[-1].discord_request.msg
    assert "left" in last
    assert "RESUME" not in last
    assert len(_alerts(bot.sent)) == 2


def test_after_standing_by_the_last_message_adds_resume(bot: _Bot) -> None:
    bot.decide(SETTLED, *[CROWDED] * (int(STAND_BY_AFTER) + 5), NOBODY)

    assert len(bot.events(AREA_PLAYER_LEFT)) == 1
    assert "; send `RESUME` if the bot is still standing by" in (
        _alerts(bot.sent)[-1].discord_request.msg
    )


def test_a_stand_by_from_an_earlier_player_is_not_told_for_the_next(
    bot: _Bot,
) -> None:
    bot.decide(SETTLED, *[CROWDED] * (int(STAND_BY_AFTER) + 5), NOBODY)
    bot.decide(SETTLED, NOBODY)

    assert "RESUME" not in _alerts(bot.sent)[-1].discord_request.msg


def test_with_no_discord_config_it_sends_no_request_and_does_the_rest(
    mocker: MockerFixture, tmp_path: Path
) -> None:
    bot = _Bot(mocker, tmp_path, discord=False)

    bot.decide(SETTLED, *[CROWDED] * (int(STAND_BY_AFTER) + 5), NOBODY)

    assert _alerts(bot.sent) == []
    assert len(bot.events(AREA_PLAYER_SETTLED)) == 1
    assert len(bot.events(AREA_STAND_BY)) == 1
    assert len(bot.events(AREA_PLAYER_LEFT)) == 1
    assert bot.sent == [], "no input either"
    assert bot.paused(Pilot) == []


def test_with_no_one_settled_it_does_nothing(bot: _Bot) -> None:
    bot.decide(NOBODY)

    assert bot.sent == []
    assert bot.emitted == []


def test_what_it_pauses_steers_and_cancels_is_declared() -> None:
    assert AreaWatch.pauses == (CheckMobsStillSpawn,)
    assert AreaWatch.cancels == ()
    assert AreaWatch.steers == (DESTINATION,)
    assert resolve_pauses([AreaWatch])[AreaWatch] == {CheckMobsStillSpawn}
    assert AreaWatch.reads == (AREA_PRESENCE, FRAME, HANDLE, WORLD_MAP, POSITION)


def test_the_stand_by_time_is_180_seconds() -> None:
    assert STAND_BY_AFTER == 180.0
