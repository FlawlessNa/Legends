"""
Destination sources (#577): each rotation is a source registered by name in
`maple/decision_makers/providers/destination.py`, and `DestinationProvider`
serves the one the profile's rotation names. The Provider's `needs` is every
registered source's. A source decides a `Target` from an Observation (#708),
and a Claim on `DESTINATION` makes the Target its point, `claimed`.

Faked at the BotData level: no game client is involved. The Provider is built
as assembly builds it (`serving.destination`).
"""

from collections.abc import Callable
from typing import Any, ClassVar

import pytest

from botting.core import Key, StartupRefused
from botting.screen import Reading
from maple.decision_makers import rotation_setting
from maple.decision_makers.perception import Observation
from maple.decision_makers.providers import (
    AREA_PRESENCE,
    AREA_STRETCHES,
    ATTACKS,
    DESTINATION,
    MAP_ID,
    OBSERVATION,
    DestinationProvider,
    Target,
    wander,
)
from maple.decision_makers.providers import destination as destination_module
from maple.decision_makers.providers.destination import SOURCES, register_source
from maple.decision_makers.providers.map import WORLD_MAP
from maple.decision_makers.providers.minimap import POSITION
from maple.decision_makers.providers.sources.hunting_area import (
    AreaWanderSource,
    HuntingAreaSource,
)
from maple.decision_makers.providers.sources.random import RandomSource
from maple.decision_makers.providers.sources.smart import SmartSource
from maple.decision_makers.rotation_setting import ROTATIONS
from maple.model.navigation import Point
from maple.model.world import WorldMap
from maple.screen.position import PositionSource, VirtualPosition
from maple.telemetry_events import DESTINATION_TARGET
from tests.test_maple.movement_lab.fixture_maps import walk_corridor
from tests.test_maple.serving import attack, destination

#: One floor from x 0 to 700.
WORLD = WorldMap.from_map_data(walk_corridor())
#: Where the test source heads, and where its Abandon goes: on the floor.
SPOT = (42.0, 0.0)
ELSEWHERE = (600.0, -20.0)


def _here() -> Reading[VirtualPosition]:
    return Reading.read(VirtualPosition(50.0, 0.0, PositionSource.FUSED), 0.0)


class _Spot:
    """A source that always heads for `SPOT`, and reads the map's id to do so."""

    needs: ClassVar[tuple[Key[Any], ...]] = (MAP_ID,)

    def __init__(self, provider: DestinationProvider) -> None:
        self.provider = provider
        self.abandoned = 0

    def target(self, observation: Observation) -> Target:
        self.provider.read(MAP_ID)  # refused unless the Provider needs it
        return Target(SPOT, "mobs", score=2.0)

    def abandon(self, observation: Observation) -> Target:
        self.abandoned += 1
        return Target(ELSEWHERE, "abandon")

    def allows(self, point: Point) -> bool:
        return True


@pytest.fixture
def spot(monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    """
    Registers `_Spot` as the `spot` rotation, as a new rotation is added: a name
    in `ROTATIONS` and a line in the registry. Undone after the test.
    """
    monkeypatch.setattr(rotation_setting, "ROTATIONS", (*ROTATIONS, "spot"))
    monkeypatch.setattr(destination_module, "SOURCES", dict(SOURCES))
    monkeypatch.setattr(DestinationProvider, "needs", DestinationProvider.needs)
    return lambda: register_source("spot", _Spot)


# --- the registry --------------------------------------------------------------


def test_the_registrys_names_are_the_rotations() -> None:
    assert list(SOURCES) == list(ROTATIONS)


def test_random_smart_and_hunting_area_are_registered_sources() -> None:
    assert SOURCES["random"] is RandomSource
    assert SOURCES["smart"] is SmartSource
    assert SOURCES["hunting_area"] is HuntingAreaSource


def test_the_providers_needs_are_every_registered_sources() -> None:
    sources = {key for source in SOURCES.values() for key in source.needs}
    own = {OBSERVATION, WORLD_MAP, POSITION, *AreaWanderSource.needs}

    assert set(DestinationProvider.needs) == sources | own
    assert {AREA_STRETCHES, AREA_PRESENCE, ATTACKS} <= set(DestinationProvider.needs)
    assert len(DestinationProvider.needs) == len(set(DestinationProvider.needs))


def test_settings_the_setting_refuses_refuse_the_start() -> None:
    with pytest.raises(StartupRefused, match="smart_rotation_enabled"):
        destination(WORLD, _here, rotation="random", smart_rotation_enabled=False)


# --- the source served -----------------------------------------------------------


@pytest.mark.parametrize(
    ("settings", "served"),
    [
        ({}, RandomSource),
        ({"smart_rotation_enabled": False}, RandomSource),
        ({"smart_rotation_enabled": True}, SmartSource),
        ({"rotation": "random"}, RandomSource),
        ({"rotation": "smart"}, SmartSource),
    ],
    ids=["neither", "smart-off", "smart-on", "random", "smart"],
)
def test_the_provider_serves_the_source_the_settings_name(
    settings: dict[str, Any], served: type
) -> None:
    provider = destination(WORLD, _here, attacks=(attack(2),), **settings)

    assert type(provider.source) is served


def test_the_smart_sources_threshold_is_the_lists_smallest_min_mobs() -> None:
    provider = destination(
        WORLD,
        _here,
        rotation="smart",
        attacks=(attack(3), attack(5), attack(1, name="Other")),
    )

    assert isinstance(provider.source, SmartSource)
    assert provider.source.mob_count_threshold == 1


def test_smart_with_no_attacks_refuses_the_start() -> None:
    with pytest.raises(StartupRefused, match="attacks"):
        destination(WORLD, _here, rotation="smart")


def test_a_registered_source_is_served_when_the_settings_name_it(
    spot: Callable[[], None],
) -> None:
    spot()

    provider = destination(WORLD, _here, rotation="spot")
    provider.data.update_attribute(DESTINATION.name)

    assert isinstance(provider.source, _Spot)
    assert provider.data.read(DESTINATION) == SPOT
    assert MAP_ID in DestinationProvider.needs


def test_a_new_rotation_must_be_in_rotations(
    spot: Callable[[], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    spot()
    monkeypatch.setattr(rotation_setting, "ROTATIONS", ROTATIONS)  # name left out

    with pytest.raises(StartupRefused, match="`rotation: spot` is not a rotation"):
        destination(WORLD, _here, rotation="spot")


# --- Abandon, and the Claim's wander ---------------------------------------------


def test_abandon_takes_the_served_sources_new_destination(
    spot: Callable[[], None],
) -> None:
    spot()
    provider = destination(WORLD, _here, rotation="spot")
    assert isinstance(provider.source, _Spot)

    assert provider.abandon() == ELSEWHERE
    assert provider.data.read(DESTINATION) == ELSEWHERE
    assert provider.source.abandoned == 1


def test_abandon_asks_the_source_nothing_while_the_destination_is_claimed(
    spot: Callable[[], None],
) -> None:
    spot()
    provider = destination(WORLD, _here, rotation="spot")
    assert isinstance(provider.source, _Spot)
    provider.data.claim(
        DESTINATION, lambda _: (300.0, 0.0), holder="Claimant(T)", reason="test"
    )

    assert provider.abandon() is None
    assert provider.source.abandoned == 0
    assert provider.data.read(DESTINATION) == (300.0, 0.0)


def test_a_wander_claim_serves_the_random_source_whatever_the_rotation(
    spot: Callable[[], None],
) -> None:
    spot()
    provider = destination(WORLD, _here, rotation="spot")
    provider.data.update_attribute(DESTINATION.name)
    assert provider.data.read(DESTINATION) == SPOT  # within arrival of `_here`

    # Taking the Claim refreshes it once: the random source judges SPOT reached.
    provider.data.claim(DESTINATION, wander, holder="X(T)", reason="test")

    assert isinstance(provider.wanderer, RandomSource)
    assert provider.data.read(DESTINATION) != SPOT
    assert WORLD.platform_at(provider.data.read(DESTINATION)) is not None


def test_a_claim_on_the_destination_makes_the_target_its_point_claimed(
    spot: Callable[[], None],
) -> None:
    spot()
    provider = destination(WORLD, _here, rotation="spot")
    assert provider.target() == Target(SPOT, "mobs", score=2.0)

    claim = provider.data.claim(
        DESTINATION, lambda _: (300.0, 0.0), holder="Claimant(T)", reason="test"
    )
    assert provider.target() == Target((300.0, 0.0), "claimed")

    provider.data.release(claim)
    assert provider.target() == Target(SPOT, "mobs", score=2.0)


def test_a_wander_claims_target_is_claimed_with_no_mobs(
    spot: Callable[[], None],
) -> None:
    spot()
    provider = destination(WORLD, _here, rotation="spot")
    provider.data.claim(DESTINATION, wander, holder="X(T)", reason="test")

    found = provider.target()

    assert found.why == "claimed"
    assert found.mobs == ()
    assert found.point == provider.data.read(DESTINATION)


@pytest.mark.parametrize("rotation", ["random", "smart"])
def test_random_and_smart_allow_every_point(rotation: str) -> None:
    provider = destination(WORLD, _here, rotation=rotation, attacks=(attack(2),))

    assert provider.source.allows((-1e6, 1e6))
    assert provider.source.allows((350.0, 0.0))


def test_the_target_is_said_when_it_changes_and_not_when_it_is_kept(
    spot: Callable[[], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    emitted: list[tuple[str, Any]] = []
    monkeypatch.setattr(
        DestinationProvider,
        "emit",
        lambda _, event_type, payload=None: emitted.append((event_type, payload)),
    )
    spot()
    provider = destination(WORLD, _here, rotation="spot")

    for _ in range(3):
        provider.target()
    provider.abandon()

    said = [p for t, p in emitted if t == DESTINATION_TARGET]
    assert said == [
        {
            "why": "mobs",
            "x": 42.0,
            "y": 0.0,
            "mobs": [],
            "facing": None,
            "score": 2.0,
            "frame_at": 0.0,
        },
        {
            "why": "abandon",
            "x": 600.0,
            "y": -20.0,
            "mobs": [],
            "facing": None,
            "score": None,
            "frame_at": 0.0,
        },
    ]


@pytest.mark.parametrize(
    ("settings", "refused"),
    [
        ({"hunt_travel_offset": 0}, "hunt_travel_offset: 0` must be above 0"),
        ({"hunt_travel_offset": "1s"}, "hunt_travel_offset: 1s` is not a number"),
        ({"hunt_switch_margin": -0.1}, "hunt_switch_margin: -0.1` must be at least"),
        ({"hunt_switch_margin": True}, "hunt_switch_margin: True` is not a number"),
    ],
)
def test_the_policys_settings_refuse_the_start_out_of_bounds(
    settings: dict[str, Any], refused: str
) -> None:
    with pytest.raises(StartupRefused, match=refused):
        destination(WORLD, _here, **settings)


def test_the_policys_settings_default_to_1_s_and_a_quarter() -> None:
    provider = destination(WORLD, _here)
    tuned = destination(WORLD, _here, hunt_travel_offset=2, hunt_switch_margin=0.5)

    assert (provider.travel_offset, provider.switch_margin) == (1.0, 0.25)
    assert (tuned.travel_offset, tuned.switch_margin) == (2.0, 0.5)
