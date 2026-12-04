"""
The Pilot's hitting (`hitting.Hitting`, #710; before it MobsHitting's, #638, spec
#631 § 4 "On screen" and § 6): which attack an Observation offers and which way
it faces, the cast it builds, and what it records. The order a decision takes,
and the cast's Action, are the Pilot's (`test_pilot.py`).

A look runs against stand-ins for the Pilot's keys and the Observation it takes
its mobs from (#706): no game client, no Manager, no Main Process. The attacks are the swordsman's,
armed on `test_reach`'s fixture (`swordOL`'s real boxes), so Power Strike and
Slash Blast reach (-73, -30) -> (-22, -16) facing left.
"""

import logging
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from pytest_mock import MockerFixture

from botting.controller.inputs.held_keys_ledger import HeldKeysLedger, InputState
from botting.core import (
    BotData,
    Key,
    StartupRefused,
)
from botting.models_abstractions import base_skill
from botting.utilities import Box
from maple.bots.training import TrainingBot
from maple.decision_makers import Pilot
from maple.decision_makers.hitting import PARTIAL_REACH_EVERY, Hitting, send_cast
from maple.decision_makers.perception import SeenMob
from maple.decision_makers.providers import (
    ATTACKS,
    CHAT_READER,
    FACING,
    ON_SCREEN_POSITION,
    Attack,
    Facing,
    PerceptionProvider,
)
from maple.launchers.profile import ProfileError
from maple.model.characters.reach import armed
from maple.telemetry_events import (
    COMBAT_IN_REACH,
    COMBAT_IN_SIGHT,
    COMBAT_LOOKED,
    COMBAT_MOBS_HIT,
    COMBAT_PARTIAL_REACH,
    InReachPayload,
    InSightPayload,
)
from tests.test_maple.serving import observed
from tests.test_maple.test_reach import (
    CATALOGUE,
    HEAL,
    POWER_STRIKE,
    SLASH_BLAST,
    SWORD,
)

IGN = "Tester"
#: 1:1: the play area is the client's own size.
CLIENT = (800, 600)
#: Where the client's top left is on the screen.
CLIENT_ORIGIN = (120, 40)
#: When the decision's frame was captured, on the frames' clock.
FRAME_AT = 1234.5
#: The feet of `CHARACTER_BOX` and the origin, as the events anchor their offsets.
ANCHOR = {"feet_x": 400.0, "feet_y": 300.0, "client_left": 120, "client_top": 40}
#: The character's feet at (400, 300).
CHARACTER_BOX = (390, 200, 410, 300)
#: Power Strike's and Slash Blast's reach on screen, facing left, at 1:1:
#: x 327 to 378, y 270 to 284.
REACH_LEFT, REACH_RIGHT, REACH_TOP, REACH_BOTTOM = 327, 378, 270, 284


def _armed(skill: Any, min_mobs: int) -> Attack:  # noqa: ANN401 - a fixture skill
    return Attack(armed(skill, SWORD, CATALOGUE), min_mobs)


SLASH_BLAST_3 = _armed(SLASH_BLAST, 3)
POWER_STRIKE_1 = _armed(POWER_STRIKE, 1)
SWORDSMAN = (SLASH_BLAST_3, POWER_STRIKE_1)
#: Two-sided: Heal's box, symmetric about the feet.
HEAL_1 = Attack(armed(HEAL, None, None), 1)


def left_mob(x1: int, x2: int | None = None) -> tuple[int, int, int, int]:
    """A mob on the character's platform, from `x1` to `x2`: its box spans
    the reach's band."""
    return (x1, 250, x1 + 10 if x2 is None else x2, 300)


def mirrored(mob: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    """The mob, mirrored about the feet (x = 400)."""
    x1, y1, x2, y2 = mob
    return (800 - x2, y1, 800 - x1, y2)


# --- what it declares -----------------------------------------------------------


def test_the_pilot_reads_the_attacks_and_the_on_screen_position() -> None:
    assert {ATTACKS, FACING, ON_SCREEN_POSITION, CHAT_READER} <= set(Pilot.reads)


def test_the_on_screen_position_is_the_observations() -> None:
    assert ON_SCREEN_POSITION.provider is PerceptionProvider


# --- stand-ins ------------------------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


class _Pilot:
    """What `Hitting` reads, peeks and emits through: the Pilot's stand-in."""

    def __init__(self, values: dict[Key[Any], Any]) -> None:
        self.values = values
        self.data = BotData(IGN)
        self.correlation_id: str | None = "decision"
        self.events: list[tuple[str, dict[str, Any]]] = []
        #: Each record's Correlation ID: its decision's, as `emit` stamps it.
        self.ids: list[tuple[str, str | None]] = []
        self.peeked: Sequence[int] | None = None

    def read(self, key: Key[Any]) -> Any:  # noqa: ANN401 - any key's value
        return self.values[key]

    def peek(self, key: Key[Any]) -> Any:  # noqa: ANN401 - any key's value
        return self.peeked if key is ON_SCREEN_POSITION else None

    def emit(self, event: str, payload: Any, *args: object, **kwargs: object) -> None:  # noqa: ANN401 - any payload
        self.events.append((event, payload))
        self.ids.append((event, self.correlation_id))

    def __str__(self) -> str:
        return f"Pilot({IGN})"


class _Hitting:
    """A `Hitting` past `setup()`, and what it did."""

    def __init__(
        self,
        mocker: MockerFixture,
        *,
        attacks: tuple[Attack, ...] = SWORDSMAN,
        facing: Facing = Facing.CLOSEST,
        mobs: Sequence[tuple[int, int, int, int]] = (),
        on_ladder: bool = False,
        on_screen: Sequence[int] | None = CHARACTER_BOX,
        client: tuple[int, int] = CLIENT,
        chat_top: int | None = None,
    ) -> None:
        self.clock = _Clock()
        self.mobs = list(mobs)
        self.on_ladder = on_ladder
        self.pilot = _Pilot(
            {CHAT_READER: mocker.Mock(), FACING: facing, ATTACKS: attacks}
        )
        hitting = Hitting(self.pilot, self.clock)  # pyright: ignore[reportArgumentType] - a stand-in
        hitting.setup()
        self.hitting = hitting
        self.on_screen = None if on_screen is None else tuple(on_screen)
        width, height = client
        self.frame = SimpleNamespace(
            pixels=np.zeros((height, width, 3), np.uint8),
            client_size=client,
            origin=CLIENT_ORIGIN,
            captured_at=FRAME_AT,
        )
        self.play_area = Box(
            left=0, right=width, top=0, bottom=height if chat_top is None else chat_top
        )
        #: The casts' procedures and arguments.
        self.sent: list[tuple[Any, tuple[Any, ...]]] = []

    def decide(self, correlation_id: str = "decision") -> None:
        """One look, and the cast it offers, as the Pilot sends it."""
        self.pilot.correlation_id = correlation_id
        observation = observed(
            self.frame,
            play_area=self.play_area,
            on_screen=self.on_screen,
            on_rope=self.on_ladder,
            mobs=tuple(SeenMob(mob) for mob in self.mobs),
        )
        offer = self.hitting.look(observation, free=not self.on_ladder)
        if offer is not None:
            self.sent.append(self.hitting.hit(offer, CLIENT_ORIGIN, 7))

    @property
    def cast(self) -> tuple[Any, tuple[Any, ...]]:
        [cast] = self.sent
        return cast

    @property
    def compiler(self) -> Any:  # noqa: ANN401 - a partial
        return self.cast[1][1]

    def cast_skill(self) -> str:
        """The name of the skill the cast sends."""
        return self.compiler.keywords["skill"].name

    def direction(self) -> str | None:
        return self.compiler.keywords["direction"]

    @property
    def events(self) -> list[tuple[str, dict[str, Any]]]:
        return self.pilot.events

    @property
    def ids(self) -> list[tuple[str, str | None]]:
        return self.pilot.ids

    def emitted(self, event: str) -> list[dict[str, Any]]:
        return [payload for kind, payload in self.events if kind == event]


# --- the cast -------------------------------------------------------------------


def test_the_cast_is_capped_at_twice_its_cast_time_and_a_second(
    mocker: MockerFixture,
) -> None:
    hitting = _Hitting(mocker, mobs=[left_mob(340)])

    hitting.decide()

    procedure, (handle, _compiler, timeout) = hitting.cast
    assert procedure is send_cast
    assert handle == 7
    # The attack's own cast time: the weapon's, 699 ms for a sword at speed 4.
    assert timeout == 2 * 0.699 + 1.0


@pytest.mark.parametrize(
    "hitting_with",
    [
        {"on_ladder": True, "mobs": [left_mob(340)]},
        {"mobs": []},
        {"mobs": [left_mob(340)], "on_screen": None},
        {"mobs": [left_mob(340)], "client": (3000, 2000)},
    ],
    ids=["on a ladder", "no mob", "no character box", "no known play area"],
)
def test_an_observation_offers_nothing(
    mocker: MockerFixture, hitting_with: dict[str, Any]
) -> None:
    hitting = _Hitting(mocker, **hitting_with)

    hitting.decide()

    assert not hitting.sent


def test_the_last_box_found_is_used_when_this_read_finds_none(
    mocker: MockerFixture,
) -> None:
    hitting = _Hitting(mocker, mobs=[left_mob(340)], on_screen=None)
    hitting.pilot.peeked = CHARACTER_BOX

    hitting.decide()

    assert hitting.cast_skill() == "Power Strike"


def test_a_client_with_no_known_play_area_is_logged_once_per_session(
    mocker: MockerFixture, caplog: pytest.LogCaptureFixture
) -> None:
    hitting = _Hitting(mocker, mobs=[left_mob(340)], client=(3000, 2000))

    with caplog.at_level(logging.WARNING):
        hitting.decide()
        hitting.decide()

    assert not hitting.sent
    assert len([r for r in caplog.records if "no known play area" in r.message]) == 1


# --- setup ----------------------------------------------------------------------


def test_a_profile_with_no_attacks_offers_nothing_and_records_nothing(
    mocker: MockerFixture,
) -> None:
    """The Pilot moves and never casts: no chat reader is needed either."""
    pilot = _Pilot({CHAT_READER: None, ATTACKS: None})
    hitting = Hitting(pilot, _Clock())  # pyright: ignore[reportArgumentType] - a stand-in
    hitting.setup()
    frame = SimpleNamespace(client_size=CLIENT, origin=CLIENT_ORIGIN, captured_at=1.0)
    observation = observed(
        frame, on_screen=CHARACTER_BOX, mobs=(SeenMob(left_mob(340)),)
    )

    assert hitting.look(observation, free=True) is None
    assert pilot.events == []


def test_attacks_with_no_chat_reader_refuse_the_start(mocker: MockerFixture) -> None:
    pilot = _Pilot({CHAT_READER: None, ATTACKS: SWORDSMAN})
    hitting = Hitting(pilot, _Clock())  # pyright: ignore[reportArgumentType] - a stand-in

    with pytest.raises(StartupRefused, match="chat"):
        hitting.setup()


def test_training_skill_refuses_the_start_naming_attacks() -> None:
    with pytest.raises(
        ProfileError, match=r"`training_skill: Power Strike` is retired.*`attacks`"
    ):
        TrainingBot(
            "Someone",
            {},  # pyright: ignore[reportArgumentType] - metadata is never read here
            map="auto",
            character_class="Swordsman",
            training_skill="Power Strike",
        )


def test_mob_count_threshold_refuses_the_start_naming_attacks() -> None:
    with pytest.raises(
        ProfileError, match=r"`mob_count_threshold: 3` is retired.*`attacks`"
    ):
        TrainingBot(
            "Someone",
            {},  # pyright: ignore[reportArgumentType] - metadata is never read here
            map="auto",
            character_class="Swordsman",
            mob_count_threshold=3,
        )


# --- the attack list ------------------------------------------------------------


@pytest.mark.parametrize(
    ("mobs", "cast"),
    [
        ([left_mob(330), left_mob(350)], "Power Strike"),
        ([left_mob(330), left_mob(345), left_mob(360)], "Slash Blast"),
    ],
    ids=["2 mobs", "3 mobs"],
)
def test_the_first_attack_with_its_min_mobs_in_reach_is_cast(
    mocker: MockerFixture, mobs: list[tuple[int, int, int, int]], cast: str
) -> None:
    hitting = _Hitting(mocker, mobs=mobs)

    hitting.decide()

    assert hitting.cast_skill() == cast
    assert hitting.direction() == "left"


def test_three_mobs_split_across_both_sides_dont_fire_a_one_sided_slash_blast(
    mocker: MockerFixture,
) -> None:
    """A one-sided reach is counted each way, never both ways added up."""
    mobs = [left_mob(330), left_mob(350), mirrored(left_mob(340))]
    hitting = _Hitting(mocker, mobs=mobs)

    hitting.decide()

    assert hitting.cast_skill() == "Power Strike"


def test_a_mob_box_overlapping_the_reach_by_one_pixel_counts(
    mocker: MockerFixture,
) -> None:
    hitting = _Hitting(mocker, mobs=[left_mob(300, REACH_LEFT + 1)])

    hitting.decide()

    assert hitting.cast_skill() == "Power Strike"


@pytest.mark.parametrize(
    "mob",
    [
        left_mob(300, REACH_LEFT),
        left_mob(REACH_RIGHT, REACH_RIGHT + 10),
        (340, REACH_BOTTOM, 360, 320),
        (340, 200, 360, REACH_TOP),
    ],
    ids=["left", "right", "below", "above"],
)
def test_a_mob_box_a_pixel_clear_of_the_reach_doesnt_count(
    mocker: MockerFixture, mob: tuple[int, int, int, int]
) -> None:
    """It ends where the reach starts, or starts where it ends: no pixel shared."""
    hitting = _Hitting(mocker, mobs=[mob])

    hitting.decide()

    assert not hitting.sent


def test_the_reach_is_cut_at_the_chats_top(mocker: MockerFixture) -> None:
    mob = (340, REACH_BOTTOM - 4, 360, 320)
    reached = _Hitting(mocker, mobs=[mob])
    reached.decide()
    cut = _Hitting(mocker, mobs=[mob], chat_top=REACH_BOTTOM - 4)
    cut.decide()

    assert reached.cast_skill() == "Power Strike"
    assert not cut.sent


def test_the_reach_is_scaled_by_the_frame_over_the_play_area(
    mocker: MockerFixture,
) -> None:
    """
    2560 x 1440 draws a 1366 x 768 play area: a virtual px is 1.874 client px
    across, so the reach facing left goes from 1143 to 1239, feet at 1280.
    """
    character = (1270, 700, 1290, 800)
    near_far_edge = (1150, 700, 1160, 800)
    scaled = _Hitting(
        mocker, mobs=[near_far_edge], client=(2560, 1440), on_screen=character
    )
    scaled.decide()
    clear = _Hitting(
        mocker, mobs=[(1130, 700, 1143, 800)], client=(2560, 1440), on_screen=character
    )
    clear.decide()

    assert scaled.cast_skill() == "Power Strike"
    assert not clear.sent


# --- facing ---------------------------------------------------------------------


def test_a_two_sided_attack_sends_no_facing_prelude(
    mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(base_skill, "skill_keys", lambda ign: {"Heal": "h"})
    hitting = _Hitting(mocker, attacks=(HEAL_1,), mobs=[left_mob(340)])

    hitting.decide()

    assert hitting.direction() is None
    keys = hitting.compiler(InputState()).keys
    assert "h" in keys
    assert not {"left", "right"} & {k for k in keys if isinstance(k, str)}


def test_a_one_sided_attack_sends_its_facing_then_its_key(
    mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(base_skill, "skill_keys", lambda ign: {"Power Strike": "a"})
    hitting = _Hitting(mocker, mobs=[mirrored(left_mob(340))])

    hitting.decide()

    keys = [k for k in hitting.compiler(InputState()).keys if isinstance(k, str)]
    assert keys.index("right") < keys.index("a")


def _sent(sequence: Any) -> list[tuple[str, str]]:  # noqa: ANN401 - an Input Sequence
    """Each key and its event, in order (a chord's keys one by one)."""
    out: list[tuple[str, str]] = []
    for key, event in zip(sequence.keys, sequence.events, strict=True):
        keys = [key] if isinstance(key, str) else list(key)
        events = [event] * len(keys) if isinstance(event, str) else list(event)
        out += list(zip(keys, events, strict=True))
    return out


def test_the_facing_tap_presses_nothing_when_the_published_facing_matches(
    mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    #710: the facing the Held-Keys Ledger keeps (the one Main publishes) is
    read at dispatch; already facing the mob's side, the cast is its key only.
    """
    monkeypatch.setattr(base_skill, "skill_keys", lambda ign: {"Power Strike": "a"})
    monkeypatch.setitem(HeldKeysLedger._facing, 7, "right")  # pyright: ignore[reportPrivateUsage]
    hitting = _Hitting(mocker, mobs=[mirrored(left_mob(340))])

    hitting.decide()

    assert hitting.direction() == "right"
    sent = _sent(hitting.compiler(InputState()))
    assert {key for key, _ in sent} == {"a"}


def test_the_facing_tap_is_sent_when_the_published_facing_differs(
    mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(base_skill, "skill_keys", lambda ign: {"Power Strike": "a"})
    monkeypatch.setitem(HeldKeysLedger._facing, 7, "left")  # pyright: ignore[reportPrivateUsage]
    hitting = _Hitting(mocker, mobs=[mirrored(left_mob(340))])

    hitting.decide()

    sent = _sent(hitting.compiler(InputState()))
    assert sent[:2] == [("right", "keydown"), ("right", "keyup")]
    assert ("a", "keydown") in sent


def test_already_facing_a_held_direction_key_goes_up_without_a_tap(
    mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A walk the cast cut, its key still down at dispatch: released, not tapped."""
    monkeypatch.setattr(base_skill, "skill_keys", lambda ign: {"Power Strike": "a"})
    monkeypatch.setitem(HeldKeysLedger._facing, 7, "right")  # pyright: ignore[reportPrivateUsage]
    hitting = _Hitting(mocker, mobs=[mirrored(left_mob(340))])

    hitting.decide()

    held = InputState(held_keys=frozenset({"right"}), typematic_owner="right")
    sent = _sent(hitting.compiler(held))
    assert [e for k, e in sent if k == "right"] == ["keyup"]
    assert sent.index(("right", "keyup")) < sent.index(("a", "keydown"))


@pytest.mark.parametrize(
    ("facing", "expected"),
    [(Facing.CLOSEST, "right"), (Facing.MOST, "left")],
)
def test_facing_picks_the_side_of_the_closest_mob_or_of_the_most_mobs(
    mocker: MockerFixture, facing: Facing, expected: str
) -> None:
    # Two mobs far left, one near right: all in Power Strike's reach.
    mobs = [left_mob(330), left_mob(340), mirrored(left_mob(365))]
    hitting = _Hitting(mocker, mobs=mobs, facing=facing)

    hitting.decide()

    assert hitting.cast_skill() == "Power Strike"
    assert hitting.direction() == expected


# --- telemetry ------------------------------------------------------------------


def test_mobs_hit_names_the_attack_and_each_counted_mobs_box_from_the_feet(
    mocker: MockerFixture,
) -> None:
    hitting = _Hitting(mocker, mobs=[left_mob(330), left_mob(350), (0, 0, 10, 10)])

    hitting.decide()

    [hit] = hitting.emitted(COMBAT_MOBS_HIT)
    assert hit == {
        "mob_count": 2,
        "direction": "left",
        "attack": "Power Strike",
        "mobs": [
            {"left": -70, "top": -50, "right": -60, "bottom": 0},
            {"left": -50, "top": -50, "right": -40, "bottom": 0},
        ],
        "frame_at": FRAME_AT,
        # The first decision that saw them in reach and in sight: this one.
        "in_reach": "decision",
        "in_sight": "decision",
        **ANCHOR,
    }


def test_partial_reach_fires_for_a_mob_in_a_swing_and_out_of_the_reach(
    mocker: MockerFixture,
) -> None:
    """
    `swingO3` reaches 102 px in front, the overlap of the swings only 73: a mob
    from 300 to 320 is in the first and out of the second.
    """
    hitting = _Hitting(mocker, mobs=[left_mob(300, 320)])

    hitting.decide()

    assert not hitting.sent
    assert hitting.emitted(COMBAT_PARTIAL_REACH) == [
        {
            "attack": "Slash Blast",
            "mobs": [{"left": -100, "top": -50, "right": -80, "bottom": 0}],
            **ANCHOR,
        }
    ]


def test_partial_reach_doesnt_fire_for_a_mob_out_of_every_swing(
    mocker: MockerFixture,
) -> None:
    hitting = _Hitting(mocker, mobs=[left_mob(100, 200)])

    hitting.decide()

    assert not hitting.emitted(COMBAT_PARTIAL_REACH)


def test_partial_reach_doesnt_fire_for_a_skill_based_reach(
    mocker: MockerFixture,
) -> None:
    hitting = _Hitting(mocker, attacks=(HEAL_1,), mobs=[left_mob(100, 140)])

    hitting.decide()

    assert not hitting.emitted(COMBAT_PARTIAL_REACH)


def test_partial_reach_fires_at_most_once_a_second(mocker: MockerFixture) -> None:
    hitting = _Hitting(mocker, mobs=[left_mob(300, 320)])

    hitting.decide()
    hitting.clock.now += PARTIAL_REACH_EVERY / 2
    hitting.decide()
    hitting.clock.now += PARTIAL_REACH_EVERY / 2
    hitting.decide()

    assert len(hitting.emitted(COMBAT_PARTIAL_REACH)) == 2


def test_a_decision_that_casts_reports_no_partial_reach(mocker: MockerFixture) -> None:
    hitting = _Hitting(mocker, mobs=[left_mob(340), left_mob(300, 320)])

    hitting.decide()

    assert hitting.cast_skill() == "Power Strike"
    assert not hitting.emitted(COMBAT_PARTIAL_REACH)


def test_a_decision_that_casts_nothing_records_what_it_looked_at(
    mocker: MockerFixture,
) -> None:
    """`combat.looked` (#699): the frame's capture time, and every mob found."""
    hitting = _Hitting(mocker, mobs=[left_mob(100, 200), (0, 0, 10, 10)])

    hitting.decide()

    assert not hitting.sent
    assert hitting.emitted(COMBAT_LOOKED) == [{"frame_at": FRAME_AT, "mobs": 2}]


def test_a_decision_that_finds_no_mob_still_records_that_it_looked(
    mocker: MockerFixture,
) -> None:
    hitting = _Hitting(mocker, mobs=[])

    hitting.decide()

    assert hitting.emitted(COMBAT_LOOKED) == [{"frame_at": FRAME_AT, "mobs": 0}]


def test_a_decision_that_casts_records_no_look(mocker: MockerFixture) -> None:
    hitting = _Hitting(mocker, mobs=[left_mob(340)])

    hitting.decide()

    assert hitting.cast_skill() == "Power Strike"
    assert not hitting.emitted(COMBAT_LOOKED)


# --- in sight, in reach (#706) ----------------------------------------------------


def test_the_first_decisions_to_see_mobs_and_to_reach_them_are_named_by_the_cast(
    mocker: MockerFixture,
) -> None:
    """
    `combat.in_sight` on the first decision with a mob on screen, and
    `combat.in_reach` on the first with an attack to choose, each after one
    without; the first cast that follows carries both their Correlation IDs.
    """
    hitting = _Hitting(mocker, mobs=[left_mob(200)])  # on screen, out of reach

    hitting.decide("d1")
    hitting.mobs = [left_mob(340)]
    hitting.decide("d2")
    hitting.decide("d3")

    assert [i for i in hitting.ids if i[0] != COMBAT_LOOKED] == [
        (COMBAT_IN_SIGHT, "d1"),
        (COMBAT_IN_REACH, "d2"),
        (COMBAT_MOBS_HIT, "d2"),
        (COMBAT_MOBS_HIT, "d3"),
    ]
    first, again = hitting.emitted(COMBAT_MOBS_HIT)
    assert (first["in_reach"], first["in_sight"]) == ("d2", "d1")
    assert (again["in_reach"], again["in_sight"]) == (None, None), "named once"


def test_a_decision_with_nothing_in_sight_starts_both_runs_over(
    mocker: MockerFixture,
) -> None:
    hitting = _Hitting(mocker, mobs=[left_mob(340)])
    hitting.decide("d1")
    hitting.mobs = []
    hitting.decide("d2")
    hitting.mobs = [left_mob(340)]

    hitting.decide("d3")

    assert hitting.emitted(COMBAT_IN_SIGHT) == [
        {"mobs": 1, "frame_at": FRAME_AT},
        {"mobs": 1, "frame_at": FRAME_AT},
    ]
    assert [i for i in hitting.ids if i[0] == COMBAT_IN_REACH] == [
        (COMBAT_IN_REACH, "d1"),
        (COMBAT_IN_REACH, "d3"),
    ]
    _, last = hitting.emitted(COMBAT_MOBS_HIT)
    assert (last["in_reach"], last["in_sight"]) == ("d3", "d3")


def test_on_a_rope_mobs_are_in_sight_and_none_in_reach(mocker: MockerFixture) -> None:
    hitting = _Hitting(mocker, mobs=[left_mob(340)], on_ladder=True)

    hitting.decide()

    assert [kind for kind, _ in hitting.events] == [COMBAT_IN_SIGHT]


def test_in_reach_and_in_sight_carry_their_payloads(mocker: MockerFixture) -> None:
    hitting = _Hitting(mocker, mobs=[left_mob(330), left_mob(350)])

    hitting.decide()

    [sight] = hitting.emitted(COMBAT_IN_SIGHT)
    [reach] = hitting.emitted(COMBAT_IN_REACH)
    assert set(sight) == InSightPayload.__required_keys__
    assert set(reach) == InReachPayload.__required_keys__
    assert sight == {"mobs": 2, "frame_at": FRAME_AT}
    assert reach == {
        "attack": "Power Strike",
        "mob_count": 2,
        "frame_at": FRAME_AT,
        **ANCHOR,
    }
