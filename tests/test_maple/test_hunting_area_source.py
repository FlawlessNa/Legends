"""
The `hunting_area` destination source, the targeting policy (#579, #571 spec
section 7, #708): the spot inside the Hunting Area whose attacks reach the most
mobs per second of travel, else the cell seen least recently, and away from
players who have settled.

Faked at the BotData level, with the mobs' detection stubbed: no game client.
The Provider is built as assembly builds it (`serving.destination`), with the
area's keys and `ATTACKS` as stand-ins. The client is drawn 1:1 with its play
area, so a client px is a virtual px; the clock is the Bot's, and only moves
when a test moves it. With no Path planned on the Bot, a travel time is the
straight line at `GUESSED_SPEED`, unless a test gives the times (`travel=`) or
a foothold graph (`graph=`). The offset is the default's, 1 s.
"""

import math
import random
import sys
from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Any

import numpy as np
import pytest

from botting.core import BotData, StartupRefused
from botting.screen import Frame, Reading
from game_data.catalogue import Rope
from maple.decision_makers.mob_detection import (
    mob_boxes_in_virtual_px,
    mobs_in_virtual_px,
)
from maple.decision_makers.perception import Observation, SeenMob
from maple.decision_makers.providers import (
    AREA_PRESENCE,
    AREA_STRETCHES,
    DESTINATION,
    OBSERVATION,
    POSITION,
    AreaPresence,
    Attack,
    DestinationProvider,
    Target,
)
from maple.decision_makers.providers.hunting_area import NEAR, NOBODY, free_share
from maple.decision_makers.providers.pathing import PathingProvider
from maple.decision_makers.providers.sources.hunting_area import (
    HuntingAreaSource,
    aimed,
    candidates,
    fires,
    reaches,
    score,
    spots,
)
from maple.model.characters.reach import Reach, armed
from maple.model.mechanics.physics import VRPhysics
from maple.model.navigation import FootholdGraph
from maple.model.world import HuntingArea, MinimapTransform, MobBody, Stretch, WorldMap
from maple.model.world.hunting_area import on_stretches
from maple.screen.position import Camera, PositionSource, VirtualPosition
from maple.telemetry_events import DESTINATION_TARGET, MOVEMENT_TARGET_REACHED
from tests.test_maple.serving import attack, destination, observed, override
from tests.test_maple.test_hunting_area import chain, fixture_map, platform
from tests.test_maple.test_reach import CATALOGUE, POWER_STRIKE, SLASH_BLAST, SWORD

type Point = tuple[float, float]

#: With a minimap, so that arrival is recorded.
WORLD = replace(fixture_map(), minimap=MinimapTransform((500, 1500), 4))
FLAT = platform(WORLD, 1)
HIGH = platform(WORLD, 20)
#: Holds the whole of the flat Platform at y 0, from x 0 to 1000, and of the one
#: at y -1000 above it: 7 cells each, their middles at x 71, 214, 357, 500, 643,
#: 786 and 929.
AREA = HuntingArea(0, -1100, 1000, 50, "both")
STRETCHES = AREA.stretches(WORLD)
CLIENT = (1000, 600)
#: Shows x 0 to 1000 and y -300 to 300: the flat Platform, not the high one.
LOW_VIEW = Camera(0, -300, 1.0, 2.0, CLIENT)
#: 100 virtual px each side of the feet, 100 above and 50 below; 2 mobs.
ATTACKS = (attack(2),)

#: Three Platforms as `test1` holds them on map 10003061 in the run of #701: y
#: -167 from x 90 to 474, -47 from -180 to 245, and 73 from -90 to 425.
SUBWAY = replace(
    fixture_map(
        footholds=chain(1, (90, -167), (474, -167))
        + chain(10, (-180, -47), (245, -47))
        + chain(20, (-90, 73), (425, 73))
    ),
    minimap=MinimapTransform((500, 1500), 4),
)
TEST1 = HuntingArea(-214, -248, 474, 180, "test1")
#: Shows x -400 to 600 and y -400 to 200: all of `TEST1`.
TEST1_VIEW = Camera(-400, -400, 1.0, 2.0, CLIENT)
#: Power Strike's and Slash Blast's reach in that run: 47 to 75 px in front of
#: the feet, 16 to 30 px above them, one-sided.
RUN_REACH = Reach(-75, -30, -47, -16)
RUN_ATTACKS = (
    attack(3, RUN_REACH, "Slash Blast"),
    attack(1, RUN_REACH, "Power Strike"),
)
#: A Bubbling's body (`MobBody(-31, -66, 26, 0)`): about 28 px each side, 66 tall.
BUBBLING = (28, 66)


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class Scene:
    """
    The character, the Camera, the mobs on screen and who is near, as the
    source's Provider reads them. Change them through its methods.
    """

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        here: Point | None = (500.0, 0.0),
        camera: Camera | None = LOW_VIEW,
        mobs: Sequence[Point] = (),
        attacks: tuple[Attack, ...] = ATTACKS,
        world: WorldMap = WORLD,
        area: HuntingArea = AREA,
        body: tuple[int, int] = (5, 20),
        travel: Callable[[Point], float | None] | None = None,
        graph: FootholdGraph | None = None,
        hunt_travel_offset: float = 1.0,
        hunt_switch_margin: float = 0.25,
    ) -> None:
        """
        :param body: Each mob's box on the client: how far each side of its
            feet, and how tall.
        :param travel: The seconds to each spot, whatever the start, in place
            of the straight line.
        :param graph: The foothold graph the travel is searched on, as
            `PathingProvider` would serve it.
        :param hunt_travel_offset: The profile's, for the Provider.
        :param hunt_switch_margin: The profile's, for the Provider.
        """
        self.here = here
        self._camera = camera
        self._mobs = list(mobs)
        #: The mobs' boxes on the client, when a test gives them outright.
        self._boxes: list[tuple[int, int, int, int]] | None = None
        self.body = body
        self.clock = Clock()
        self.looks = 0
        self.emitted: list[tuple[str, Any]] = []
        monkeypatch.setattr(
            DestinationProvider,
            "emit",
            lambda _, event_type, payload=None: self.emitted.append(
                (event_type, payload)
            ),
        )
        if graph is not None:
            # The module, which the package's `pathing` function shadows.
            pathing_module = sys.modules[PathingProvider.__module__]
            monkeypatch.setattr(pathing_module, "ready_graph", lambda _: graph)
        self.image = Frame(np.zeros((600, 1000, 3), np.uint8), CLIENT, 0.0, True, True)
        self.provider = destination(
            world,
            self._position,
            data=BotData("T", clock=self.clock),
            frame=lambda: self.image,
            observe=lambda _: self._observation(),
            handle=1,
            rotation="hunting_area",
            area=area,
            stretches=area.stretches(world),
            presence=NOBODY,
            attacks=attacks,
            hunt_travel_offset=hunt_travel_offset,
            hunt_switch_margin=hunt_switch_margin,
        )
        if travel is not None:
            monkeypatch.setattr(
                self.provider,
                "travel_times",
                lambda _start, spots: [travel(spot) for spot in spots],
            )
        source = self.provider.source
        assert isinstance(source, HuntingAreaSource)
        self.source = source

    # --- what the Provider reads ---

    def _position(self) -> Reading[VirtualPosition]:
        if self.here is None:
            return Reading.unsure(0.0, "not placed")
        return Reading.read(VirtualPosition(*self.here, PositionSource.FUSED), 0.0)

    def _observation(self) -> Observation:
        """The latest Observation: the Camera, and the mobs on screen through it."""
        camera = self._camera
        boxes = self._boxes if self._boxes is not None else self._detect()
        mobs = ()
        if camera is not None:
            mobs = tuple(
                SeenMob(box, virtual, feet)
                for box, virtual, feet in zip(
                    boxes,
                    mob_boxes_in_virtual_px(list(boxes), CLIENT, camera),
                    mobs_in_virtual_px(list(boxes), CLIENT, camera),
                    strict=True,
                )
            )
        return observed(self.image, camera=camera, mobs=mobs)

    def _detect(self) -> list[tuple[int, int, int, int]]:
        """The mobs on screen, as boxes on the client, through the Camera."""
        camera = self._camera
        if camera is None:
            return []
        half, height = self.body
        return [
            (
                round(x - camera.x) - half,
                round(y - camera.y) - height,
                round(x - camera.x) + half,
                round(y - camera.y),
            )
            for x, y in self._mobs
        ]

    def _observe_again(self) -> None:
        if hasattr(self, "provider"):
            override(self.provider.data, OBSERVATION, value=self._observation())

    @property
    def camera(self) -> Camera | None:
        return self._camera

    @camera.setter
    def camera(self, camera: Camera | None) -> None:
        self._camera = camera
        self._observe_again()

    @property
    def mobs(self) -> list[Point]:
        return self._mobs

    @mobs.setter
    def mobs(self, mobs: Sequence[Point]) -> None:
        self._mobs = list(mobs)
        self._observe_again()

    @property
    def boxes(self) -> list[tuple[int, int, int, int]] | None:
        return self._boxes

    @boxes.setter
    def boxes(self, boxes: list[tuple[int, int, int, int]]) -> None:
        self._boxes = boxes
        self._observe_again()

    # --- changing it ---

    def move(self, here: Point | None) -> None:
        self.here = here
        override(self.provider.data, POSITION, value=self._position())

    def settle(self, *others: Point, settled: bool = True) -> None:
        stretches = self.provider.data.read(AREA_STRETCHES)
        assert stretches is not None
        presence = AreaPresence(
            settled=settled,
            others=others,
            free_share=free_share(stretches, others) if settled else 1.0,
            inside=len(others),
        )
        override(self.provider.data, AREA_PRESENCE, value=presence)

    def presence(self, presence: AreaPresence) -> None:
        override(self.provider.data, AREA_PRESENCE, value=presence)

    def keep_to(self, stretches: tuple[Stretch, ...]) -> None:
        override(self.provider.data, AREA_STRETCHES, value=stretches)

    # --- asking it ---

    def next(self) -> Point:
        """`DESTINATION` refreshed, as `Rotation` refreshes it."""
        return self.provider.data.refresh(DESTINATION)

    def target(self) -> Target:
        """The Target, `DESTINATION` refreshed for it."""
        return self.provider.target()

    def picked(self) -> list[dict[str, Any]]:
        """Each `destination.target`: where, why, and how many mobs aimed at."""
        return [
            {"x": p["x"], "y": p["y"], "why": p["why"], "mobs": len(p["mobs"])}
            for t, p in self.emitted
            if t == DESTINATION_TARGET
        ]

    def said(self) -> list[dict[str, Any]]:
        """Each `destination.target` payload, whole."""
        return [p for t, p in self.emitted if t == DESTINATION_TARGET]

    def arrivals(self) -> int:
        return sum(1 for t, _ in self.emitted if t == MOVEMENT_TARGET_REACHED)


@pytest.fixture
def scene(monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401 - a factory
    return lambda **given: Scene(monkeypatch, **given)


# --- the registry, and what it refuses ----------------------------------------------


def test_it_is_built_for_the_hunting_area_rotation(scene: Any) -> None:  # noqa: ANN401
    assert isinstance(scene().provider.source, HuntingAreaSource)


def test_with_no_attacks_it_refuses_the_start() -> None:
    with pytest.raises(StartupRefused, match="attacks"):
        destination(
            WORLD,
            lambda: Reading.unsure(0.0, ""),
            rotation="hunting_area",
            area=AREA,
            stretches=STRETCHES,
            presence=NOBODY,
        )


def test_its_constants_and_settings_start_where_the_spec_says(scene: Any) -> None:  # noqa: ANN401
    provider = scene().provider

    assert HuntingAreaSource.ARRIVAL == 64
    assert (provider.travel_offset, provider.switch_margin) == (1.0, 0.25)


# --- which spot ----------------------------------------------------------------------


def test_it_picks_the_spot_whose_attack_reaches_the_most_mobs(scene: Any) -> None:  # noqa: ANN401
    three = [(200.0, 0.0), (220.0, 0.0), (240.0, 0.0)]
    two = [(800.0, 0.0), (820.0, 0.0)]

    found = scene(mobs=three + two)

    # From 200, 220 or 240 a cast reaches the three: 240 is the nearest to 500.
    assert found.next() == (240.0, 0.0)
    assert found.picked() == [{"x": 240.0, "y": 0.0, "why": "mobs", "mobs": 3}]


def test_of_two_spots_reaching_as_many_it_picks_the_nearest(scene: Any) -> None:  # noqa: ANN401
    found = scene(
        here=(600.0, 0.0), mobs=[(200.0, 0.0), (210.0, 0.0), (750.0, 0.0), (760.0, 0.0)]
    )

    assert found.next() == (750.0, 0.0)


def test_mobs_outside_the_rectangle_are_not_counted(scene: Any) -> None:  # noqa: ANN401
    # Beside the area, on no stretch: the nearest spot to them is its edge, and
    # they are not counted from there.
    found = scene(here=(900.0, 0.0), mobs=[(1050.0, 0.0), (1060.0, 0.0)])

    assert found.next()[0] != 1000.0
    assert found.picked()[0]["why"] == "look_around"


def test_a_lone_mob_on_another_stretch_is_headed_for_where_the_reach_covers_it(
    scene: Any,  # noqa: ANN401
) -> None:
    """
    #701: the reach starts 47 px in front of the feet, and a Bubbling is 28 px
    each side of its own: from right under it, no attack reached it, and no
    pick was `mobs` in the whole run.
    """
    found = scene(
        world=SUBWAY,
        area=TEST1,
        here=(218.0, 73.0),
        camera=TEST1_VIEW,
        mobs=[(300.0, -167.0)],
        attacks=RUN_ATTACKS,
        body=BUBBLING,
    )

    spot = found.next()

    # Facing right, 61 px to its left, the reach is centred on it: the nearer
    # of its two such spots, on its stretch.
    assert spot == (239.0, -167.0)
    assert found.picked() == [{"x": 239.0, "y": -167.0, "why": "mobs", "mobs": 1}]
    mob = (272.0, -233.0, 328.0, -167.0)
    assert fires(spot, [mob], RUN_ATTACKS, scale=(1.0, 1.0)) == (1, 1)
    # Arrived a few px off, Power Strike still fires: it stands there, and no
    # walk is planned (#689).
    found.move((245.0, -167.0))
    assert found.next() == (245.0, -167.0)
    assert len(found.picked()) == 1


def test_looking_around_an_area_all_on_screen_goes_to_every_stretch(
    scene: Any,  # noqa: ANN401
) -> None:
    """
    #701: every cell seen on every refresh, so every cell ties; the nearest
    other cell was always on the character's own stretch, and it walked back
    and forth on it for the whole run.
    """
    found = scene(world=SUBWAY, area=TEST1, here=(218.0, 73.0), camera=TEST1_VIEW)
    stretches = found.provider.data.read(AREA_STRETCHES)
    assert stretches is not None
    assert len(stretches) == 3

    heights = []
    for _ in range(len(stretches) + 1):
        found.clock.now += 1.0
        picked = found.next()
        heights.append(picked[1])
        found.move(picked)

    assert set(heights) == {-167.0, -47.0, 73.0}
    assert {p["why"] for p in found.picked()} == {"look_around"}


def test_with_no_attack_firing_anywhere_it_looks_around(scene: Any) -> None:  # noqa: ANN401
    # One mob on each side: no spot reaches two.
    found = scene(mobs=[(200.0, 0.0), (800.0, 0.0)])

    # The flat Platform is on screen, so its cells are seen; the high one's
    # are not, and its middle cell is the nearest to the character.
    assert found.next() == (500.0, -1000.0)
    assert found.picked() == [
        {"x": 500.0, "y": -1000.0, "why": "look_around", "mobs": 0}
    ]


def test_looking_around_takes_the_cell_seen_least_recently_then_on_another_stretch(
    scene: Any,  # noqa: ANN401
) -> None:
    def view(x: float, y: float, width: int = 1000) -> Camera:
        return Camera(round(x), round(y), 1.0, 2.0, (width, 600))

    # Nothing seen: the nearest cell, on the flat Platform.
    found = scene(here=(0.0, -400.0), camera=None)
    assert found.next() == pytest.approx((71.4, 0.0), abs=0.1)
    # On its way there, it sees the flat cells from x 500 at 1 s, and the high
    # ones up to x 500 at 2 s.
    for now, camera in ((1.0, view(500, -300)), (2.0, view(-500, -1300))):
        found.clock.now = now
        found.camera = camera
        assert found.next() == pytest.approx((71.4, 0.0), abs=0.1)

    # At 3 s it arrives, and sees the cell it is in. Never seen: the flat cells
    # at 214 and 357, and the high ones from 643. It has never been on the high
    # Platform: the nearest of those, though the flat ones are nearer (#701).
    found.clock.now = 3.0
    found.camera = view(-100, -300, width=300)
    found.move((71.4, 0.0))
    assert found.next() == pytest.approx((642.9, -1000.0), abs=0.1)
    # At 4 s, there, it sees the high cells from 500: the flat ones at 214 and
    # 357 are left, and 357 is the nearer.
    found.clock.now = 4.0
    found.camera = view(500, -1300)
    found.move((642.9, -1000.0))
    assert found.next() == pytest.approx((357.1, 0.0), abs=0.1)
    # At 5 s, there, it sees up to x 400: every cell is seen, and the flat ones
    # from 500, at 1 s, were the least recently, though the high ones up to
    # 357, at 2 s, are as near.
    found.clock.now = 5.0
    found.camera = view(100, -300, width=300)
    found.move((357.1, 0.0))
    assert found.next() == pytest.approx((500.0, 0.0), abs=0.1)
    assert {p["why"] for p in found.picked()} == {"look_around"}


def test_a_cell_is_seen_when_its_middle_is_in_the_play_area_with_a_camera(
    scene: Any,  # noqa: ANN401
) -> None:
    # The flat Platform's cells up to x 500 on screen; only it is kept to.
    found = scene(here=(100.0, 0.0), camera=replace(LOW_VIEW, x=-500))
    found.keep_to(STRETCHES[:1])

    # Unseen: the flat cells from 643.
    assert found.next() == pytest.approx((643, 0.0), abs=1)


def test_the_first_destination_before_anything_is_seen_is_the_nearest_other_cell(
    scene: Any,  # noqa: ANN401
) -> None:
    # In the cell from 286 to 429: the nearest other one is at 500 (#689). Kept
    # to the flat Platform, which it is on: with the high one, that would be
    # the one picked (#701).
    found = scene(here=(360.0, 0.0), camera=None)
    found.keep_to(STRETCHES[:1])

    assert found.next() == pytest.approx((500.0, 0.0), abs=0.01)


def test_looking_around_an_area_all_on_screen_moves_on_from_the_cell_it_is_in(
    scene: Any,  # noqa: ANN401
) -> None:
    """
    #689: every cell seen on every refresh, so every cell ties; the nearest
    was the character's own, and it never moved on.
    """
    found = scene(here=(500.0, 0.0), camera=None)
    found.camera = Camera(-1000, -1500, 1.0, 2.0, (3000, 2000))  # all of it
    first = found.next()
    found.move(first)

    second = found.next()

    assert second != first
    assert [p["why"] for p in found.picked()] == ["look_around", "look_around"]


# --- when it picks ------------------------------------------------------------------


def test_it_rescores_on_every_observation_stands_at_its_spot_and_drops_it_when_nothing_fires(
    scene: Any,  # noqa: ANN401
) -> None:
    found = scene(mobs=[(200.0, 0.0), (220.0, 0.0), (240.0, 0.0)])
    assert found.next() == (240.0, 0.0)

    # On its way, 80 px off: kept.
    found.move((320.0, 0.0))
    assert found.next() == (240.0, 0.0)
    assert found.arrivals() == 0

    # Within 64 px: arrived, recorded once; the spot still reaches its three
    # mobs, so the character stands there: where it is, so no walk is planned
    # for the last 10 px (#689). Pushed a few px, it stands there.
    found.move((250.0, 0.0))
    assert found.next() == (250.0, 0.0)
    assert found.target() == Target(
        (240.0, 0.0),
        "mobs",
        found.target().mobs,
        None,
        pytest.approx(3 / (10 / 125 + 1.0)),  # pyright: ignore[reportArgumentType]
        stand=(250.0, 0.0),
    )
    found.move((255.0, 0.0))
    assert found.next() == (255.0, 0.0)
    assert found.arrivals() == 1
    assert len(found.picked()) == 1  # no refresh that kept it said anything

    # The mobs are gone on the next Observation: it looks around at once.
    found.mobs = []
    after = found.next()
    assert after != (240.0, 0.0)
    assert [p["why"] for p in found.picked()] == ["mobs", "look_around"]


def test_a_character_read_a_px_or_two_off_its_platform_still_stands_where_it_is(
    scene: Any,  # noqa: ANN401
) -> None:
    """
    #689, the second live run: fused reads sat 1 to 2 px below the platform's
    line, outside `ON_STRETCH`, so the destination itself was served and the
    character kept walking the last 0.3 to 18 px to it.
    """
    found = scene(mobs=[(200.0, 0.0), (220.0, 0.0), (240.0, 0.0)])
    assert found.next() == (240.0, 0.0)

    found.move((246.0, 1.8))

    assert found.next() == (246.0, 1.8)


def test_on_arrival_where_too_few_mobs_are_left_it_picks_again(scene: Any) -> None:  # noqa: ANN401
    found = scene(mobs=[(200.0, 0.0), (220.0, 0.0)])
    assert found.next() == (220.0, 0.0)

    found.mobs = [(220.0, 0.0)]
    found.move((220.0, 0.0))

    assert found.next() != (220.0, 0.0)
    assert found.arrivals() == 1


def test_a_mob_is_reached_by_one_client_px_at_the_frames_scale(
    scene: Any,  # noqa: ANN401
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def pick(right_mob_left: int) -> str:
        """
        Why the first pick is made, on a play area half the client's: 2 client
        px per virtual px, so one client px of overlap is half a virtual px.
        Client x 0 is virtual 0, and client y 300 is virtual 0.

        One mob stands at virtual 200 (195 to 205), and one's box starts at
        client `right_mob_left`. The fixture attack, 2 mobs, reaches 100
        virtual px from the feet: from 200, to virtual 300, client 600.
        """
        found = scene(camera=Camera(0, -150, 1.0, 2.0, (500, 300)))
        boxes = [(390, 260, 410, 300), (right_mob_left, 260, right_mob_left + 40, 300)]
        found.boxes = boxes
        found.next()
        return found.picked()[-1]["why"]

    # Client 599: one client px, half a virtual px, of overlap. Both are
    # reached from 200, and the attack fires there.
    assert pick(599) == "mobs"
    # Client 600: touching, no overlap. Nothing fires.
    assert pick(600) == "look_around"


# --- the score (#708) ---------------------------------------------------------------

#: Two Platforms joined by a rope, with a minimap: the floor at y 0 from x 0 to
#: 1000, and a ledge at y -250 from 0 to 300, the rope at x 150 from -248 to
#: -40. At `ROPE_PHYSICS` the ledge's middle is 6.1 s from (150, 0), up the
#: rope, and (453, 0) on the floor 3.0 s.
ROPED = replace(
    fixture_map(
        footholds=chain(1, (0, 0), (1000, 0)) + chain(20, (0, -250), (300, -250)),
        ropes=(Rope("map", 1, 150, -248, -40, False, True, 0),),
    ),
    minimap=MinimapTransform((500, 1500), 4),
)
#: Walks 101 px/s and climbs 32 px/s: slow up a rope.
ROPE_PHYSICS = VRPhysics(
    walk_speed=101.0,
    jump_speed=400.0,
    gravity=1000.0,
    fall_speed=1e6,
    climb_speed=32.0,
    teleport_reach=150.0,
)
#: Holds both of `ROPED`'s Platforms.
ROPED_AREA = HuntingArea(0, -300, 1000, 50, "roped")
#: Shows x -200 to 800 and y -400 to 200: both Platforms.
ROPED_VIEW = Camera(-200, -400, 1.0, 2.0, CLIENT)


def test_one_mob_is_gone_for_from_the_spot_nearest_by_travel(scene: Any) -> None:  # noqa: ANN401
    # Power Strike reaches 22 to 73 px in front: from 552.5 facing right, or
    # 647.5 facing left. 552.5 is the nearer in a straight line.
    straight = scene(mobs=[(600.0, 0.0)], attacks=(POWER_STRIKE_1,))
    by_travel = scene(
        mobs=[(600.0, 0.0)],
        attacks=(POWER_STRIKE_1,),
        travel=lambda spot: 3.0 if spot[0] < 600 else 1.0,
    )

    assert straight.target().point == (552.5, 0.0)
    assert straight.target().facing == "right"
    found = by_travel.target()
    assert (found.point, found.why, found.facing) == ((647.5, 0.0), "mobs", "left")
    assert found.score == pytest.approx(1 / (1.0 + 1.0))
    assert len(found.mobs) == 1


def test_a_mob_further_on_the_same_platform_beats_one_up_a_rope(scene: Any) -> None:  # noqa: ANN401
    graph = FootholdGraph.build(ROPED, ROPE_PHYSICS)
    up, along = (150.0, -250.0), (453.0, 0.0)
    times = graph.travel_times((150.0, 0.0), [up, along])
    assert times == [pytest.approx(6.09, abs=0.01), pytest.approx(3.0)]
    assert math.dist((150.0, 0.0), up) < math.dist((150.0, 0.0), along)

    found = scene(
        world=ROPED,
        area=ROPED_AREA,
        camera=ROPED_VIEW,
        here=(150.0, 0.0),
        mobs=[up, along],
        attacks=(attack(1),),
        graph=graph,
    )

    target = found.target()
    assert (target.point, target.why) == (along, "mobs")
    assert target.score == pytest.approx(1 / (3.0 + 1.0))


@pytest.mark.parametrize(
    ("group_seconds", "winner"),
    [(4.0, (220.0, 0.0)), (10.0, (600.0, 0.0))],
    ids=["group-at-4-s", "group-at-10-s"],
)
def test_a_group_beats_a_nearer_lone_mob_unless_it_is_much_further(
    scene: Any,  # noqa: ANN401
    group_seconds: float,
    winner: Point,
) -> None:
    """
    A lone mob 2 s away scores 1 / 3 = 0.33. Three mobs 4 s away score
    3 / 5 = 0.6 and win; 10 s away, 3 / 11 = 0.27, and the lone mob wins.
    """
    found = scene(
        mobs=[(200.0, 0.0), (210.0, 0.0), (220.0, 0.0), (600.0, 0.0)],
        attacks=(attack(3), attack(1)),
        travel=lambda spot: 2.0 if spot[0] > 500 else group_seconds,
    )

    target = found.target()

    assert target.point == winner
    assert len(target.mobs) == (3 if winner[0] < 500 else 1)
    assert target.score == pytest.approx(
        3 / (group_seconds + 1) if winner[0] < 500 else 1 / 3
    )


def test_a_mob_moving_10_px_keeps_the_target_and_one_walking_off_is_followed(
    scene: Any,  # noqa: ANN401
) -> None:
    found = scene(mobs=[(600.0, 0.0)], attacks=(attack(1),))
    assert found.next() == (600.0, 0.0)

    for x in (610.0, 590.0, 600.0):
        found.mobs = [(x, 0.0)]
        assert found.next() == (600.0, 0.0)
    assert len(found.picked()) == 1

    # Out of reach from 600: followed.
    found.mobs = [(760.0, 0.0)]
    assert found.next() == (760.0, 0.0)
    assert [p["x"] for p in found.picked()] == [600.0, 760.0]


@pytest.mark.parametrize(
    ("seconds", "margin", "switched"),
    [(2 / 3, 0.25, False), (1 / 3, 0.25, True), (1 / 3, 0.6, False)],
    ids=["20%-better-kept", "50%-better-switches", "50%-under-a-60%-margin"],
)
def test_another_spot_takes_over_only_by_the_switch_margin(
    scene: Any,  # noqa: ANN401
    seconds: float,
    margin: float,
    switched: bool,
) -> None:
    """The target, 1 s away, scores 1 / 2; a spot `seconds` away, 1 / (1 + `seconds`)."""
    times = {600.0: 1.0, 300.0: 99.0}
    found = scene(
        mobs=[(600.0, 0.0)],
        attacks=(attack(1),),
        travel=lambda spot: times[spot[0]],
        hunt_switch_margin=margin,
    )
    assert found.next() == (600.0, 0.0)

    times[300.0] = seconds
    found.mobs = [(600.0, 0.0), (300.0, 0.0)]

    assert found.next() == ((300.0, 0.0) if switched else (600.0, 0.0))


def test_the_offset_sets_how_much_a_group_outweighs_a_nearer_lone_mob(
    scene: Any,  # noqa: ANN401
) -> None:
    """Lone at 2 s, three at 10 s: 1 / 3 beats 3 / 11 at 1 s; 1 / 7 loses to 3 / 15 at 5 s."""

    def target(offset: float) -> Point:
        found = scene(
            mobs=[(200.0, 0.0), (210.0, 0.0), (220.0, 0.0), (600.0, 0.0)],
            attacks=(attack(3), attack(1)),
            travel=lambda spot: 2.0 if spot[0] > 500 else 10.0,
            hunt_travel_offset=offset,
        )
        return found.target().point

    assert target(1.0) == (600.0, 0.0)
    assert target(5.0) == (220.0, 0.0)


def test_a_spot_no_path_reaches_is_not_gone_for(scene: Any) -> None:  # noqa: ANN401
    found = scene(
        mobs=[(200.0, 0.0), (210.0, 0.0), (220.0, 0.0), (600.0, 0.0)],
        attacks=(attack(3), attack(1)),
        travel=lambda spot: 2.0 if spot[0] > 500 else None,
    )

    assert found.target().point == (600.0, 0.0)


def test_with_no_mob_in_sight_it_looks_around(scene: Any) -> None:  # noqa: ANN401
    found = scene(mobs=[])

    target = found.target()

    assert (target.why, target.mobs, target.facing, target.score) == (
        "look_around",
        (),
        None,
        None,
    )


def test_a_look_around_gives_way_to_a_mob_as_soon_as_one_is_in_sight(
    scene: Any,  # noqa: ANN401
) -> None:
    found = scene(mobs=[], attacks=(attack(1),))
    assert found.target().why == "look_around"

    found.mobs = [(700.0, 0.0)]

    assert found.target().point == (700.0, 0.0)
    assert [p["why"] for p in found.picked()] == ["look_around", "mobs"]


def test_abandons_point_is_kept_until_arrival_whatever_is_in_sight(
    scene: Any,  # noqa: ANN401
) -> None:
    found = scene(mobs=[], attacks=(attack(1),))
    found.source.rng = random.Random(3)
    found.next()
    abandoned = found.provider.abandon()
    while abandoned is None or math.dist(abandoned, (500.0, 0.0)) < 200:
        abandoned = found.provider.abandon()

    found.mobs = [(700.0, 0.0)]
    assert found.next() == abandoned
    found.move(abandoned)
    found.next()
    assert found.target().why == "mobs"


def test_the_target_is_said_with_its_mobs_facing_score_and_frame(
    scene: Any,  # noqa: ANN401
) -> None:
    found = scene(mobs=[(600.0, 0.0)], attacks=(POWER_STRIKE_1,))

    found.next()

    (said,) = found.said()
    assert said == {
        "why": "mobs",
        "x": 552.5,
        "y": 0.0,
        "mobs": [[600.0, 0.0]],
        "facing": "right",
        "score": round(1 / (52.5 / 125 + 1.0), 4),
        "frame_at": 0.0,
    }


def test_the_fence_is_the_stretches_outside_near_of_a_settled_player(
    scene: Any,  # noqa: ANN401
) -> None:
    found = scene()

    assert found.source.allows((500.0, 0.0))
    assert not found.source.allows((500.0, -500.0))  # on no stretch
    assert not found.source.allows((1100.0, 0.0))  # outside the rectangle
    found.settle((450.0, 0.0))
    assert not found.source.allows((500.0, 0.0))
    assert found.source.allows((900.0, 0.0))


def test_near_a_settled_player_the_settled_rules_decide(scene: Any) -> None:  # noqa: ANN401
    """
    A group within `NEAR` of a settled player is not counted, however well it
    scores; with no cell free of them, the character stays (crowded out).
    """
    found = scene(
        mobs=[(200.0, 0.0), (210.0, 0.0), (220.0, 0.0), (900.0, 0.0)],
        attacks=(attack(3), attack(1)),
        travel=lambda spot: 0.0 if spot[0] < 500 else 5.0,
    )
    assert found.target().point == (220.0, 0.0)

    found.settle((150.0, 0.0))
    assert found.target().point == (900.0, 0.0)

    found.presence(
        AreaPresence(settled=True, others=((150.0, 0.0),), free_share=0.0, inside=1)
    )
    assert found.target().why == "crowded_out"


# --- with no Camera ------------------------------------------------------------------


def test_with_no_camera_the_target_is_kept_and_stood_at(
    scene: Any,  # noqa: ANN401
) -> None:
    """Nothing is scored on an Observation whose Camera is not read (#708)."""
    found = scene(mobs=[(200.0, 0.0), (220.0, 0.0), (240.0, 0.0)])
    assert found.next() == (240.0, 0.0)

    found.camera = None
    found.move((400.0, 0.0))
    assert found.next() == (240.0, 0.0)
    found.move((240.0, 0.0))
    assert found.next() == (240.0, 0.0)

    assert [p["why"] for p in found.picked()] == ["mobs"]


def test_with_no_camera_a_look_around_moves_on_once_reached(
    scene: Any,  # noqa: ANN401
) -> None:
    found = scene(here=(360.0, 0.0), camera=None)
    found.keep_to(STRETCHES[:1])
    first = found.next()
    found.move(first)

    assert found.next() != first
    assert [p["why"] for p in found.picked()] == ["look_around", "look_around"]


# --- other players ---------------------------------------------------------------------


def test_once_settled_mobs_near_a_settled_player_are_not_counted(
    scene: Any,  # noqa: ANN401
) -> None:
    near = [(200.0, 0.0), (220.0, 0.0), (240.0, 0.0)]
    far = [(800.0, 0.0), (820.0, 0.0)]
    before = scene(mobs=near + far)
    before.settle((150.0, 0.0), settled=False)
    after = scene(mobs=near + far)
    after.settle((150.0, 0.0))

    # Before settled, the three near them are counted; after, only the two.
    assert before.next() == (240.0, 0.0)
    assert after.next() == (800.0, 0.0)
    assert after.picked()[-1]["mobs"] == 2


def test_a_destination_within_near_of_a_settled_player_is_replaced_at_once(
    scene: Any,  # noqa: ANN401
) -> None:
    found = scene(mobs=[(200.0, 0.0), (220.0, 0.0), (240.0, 0.0)])
    assert found.next() == (240.0, 0.0)

    found.settle((150.0, 0.0))

    replaced = found.next()
    assert math.dist(replaced, (150.0, 0.0)) > NEAR
    assert on_stretches(replaced, STRETCHES)


def test_once_settled_no_cell_to_look_at_lies_near_a_settled_player(
    scene: Any,  # noqa: ANN401
) -> None:
    # Nothing on screen, the high Platform's cells far from the player.
    found = scene(here=(100.0, 0.0), camera=None)
    found.keep_to(STRETCHES[:1])
    found.settle((150.0, 0.0))

    # Within 350 of 150, the cells up to 500 are not looked at.
    assert found.next() == pytest.approx((643, 0.0), abs=1)


# --- crowded out ------------------------------------------------------------------------


def test_crowded_out_it_stays_at_the_last_sure_position_and_says_so_once(
    scene: Any,  # noqa: ANN401
) -> None:
    found = scene(mobs=[(800.0, 0.0), (820.0, 0.0)])
    found.next()
    found.move((520.0, 0.0))
    found.next()

    found.presence(
        AreaPresence(settled=True, others=((900.0, 0.0),), free_share=0.0, inside=1)
    )
    assert found.next() == (520.0, 0.0)
    found.move(None)
    assert found.next() == (520.0, 0.0)
    observation = found.provider.data.read(OBSERVATION)
    assert found.source.abandon(observation).point == (520.0, 0.0)
    assert found.next() == (520.0, 0.0)

    whys = [p["why"] for p in found.picked()]
    assert whys == ["mobs", "crowded_out"]
    assert found.picked()[-1] == {"x": 520.0, "y": 0.0, "why": "crowded_out", "mobs": 0}

    # Room again: it picks at once.
    found.move((520.0, 0.0))
    found.presence(NOBODY)
    assert found.next() == (800.0, 0.0)


# --- Abandon ------------------------------------------------------------------------------


def test_abandon_gives_random_points_on_the_stretches_away_from_settled_players(
    scene: Any,  # noqa: ANN401
) -> None:
    found = scene()
    found.source.rng = random.Random(7)
    found.next()
    before = [found.provider.abandon() for _ in range(100)]
    found.settle((150.0, 0.0), (300.0, -1000.0))
    after = [found.provider.abandon() for _ in range(300)]

    assert all(p is not None and on_stretches(p, STRETCHES) for p in before + after)
    assert any(p is not None and math.dist(p, (150.0, 0.0)) <= NEAR for p in before)
    others = ((150.0, 0.0), (300.0, -1000.0))
    assert all(
        p is not None and all(math.dist(p, o) > NEAR for o in others) for p in after
    )
    assert found.picked()[-1]["why"] == "abandon"


# --- a long run --------------------------------------------------------------------------


def test_over_a_long_run_every_destination_is_on_a_stretch_unless_crowded_out(
    scene: Any,  # noqa: ANN401
) -> None:
    """
    Random mobs, in the area and beside it, random positions and Cameras, players
    settling and leaving, reachability changing and Abandons: every destination
    is on a stretch of `AREA_STRETCHES`, and once settled none is within `NEAR`
    of another player, except while crowded out.
    """
    rng = random.Random(579)
    found = scene()
    found.source.rng = random.Random(5790)
    crowded = 0
    for step in range(1500):
        found.clock.now = step * 0.3
        if rng.random() < 0.1:
            found.keep_to(rng.choice([STRETCHES, STRETCHES[:1], STRETCHES[1:]]))
        if rng.random() < 0.1:
            others = tuple(
                (rng.uniform(-300, 1300), rng.choice([0.0, -1000.0]))
                for _ in range(rng.randint(0, 4))
            )
            found.settle(*others, settled=rng.random() < 0.6)
        found.camera = (
            None
            if rng.random() < 0.2
            else Camera(
                rng.randint(-600, 600), rng.randint(-1400, -200), 1.0, 2.0, CLIENT
            )
        )
        found.mobs = [
            (rng.uniform(-200, 1200), rng.choice([0.0, -1000.0, -500.0]))
            for _ in range(rng.randint(0, 8))
        ]
        if rng.random() < 0.05:
            found.provider.abandon()
            got = found.provider.data.read(DESTINATION)
        else:
            got = found.next()
        # Wherever it heads, the character goes most of the way, or is lost.
        roll = rng.random()
        if roll < 0.1:
            found.move(None)
        elif roll < 0.7:
            found.move((got[0] + rng.uniform(-60, 60), got[1]))
        else:
            found.move((rng.uniform(0, 1000), rng.choice([0.0, -1000.0])))

        stretches = found.provider.data.read(AREA_STRETCHES)
        presence = found.provider.data.read(AREA_PRESENCE)
        assert stretches is not None
        assert presence is not None
        if found.source._crowded:  # pyright: ignore[reportPrivateUsage] - the exception
            crowded += 1
            continue
        assert on_stretches(got, stretches), (step, got)
        if presence.settled:
            assert all(math.dist(got, o) > NEAR for o in presence.others), (step, got)
    picked = {p["why"] for p in found.picked()}
    assert picked == {"mobs", "look_around", "abandon", "crowded_out"}
    assert 0 < crowded < 1500


# --- the plain functions -------------------------------------------------------------------


#: Virtual px are client px: one client px of overlap is one virtual px.
ONE = (1.0, 1.0)
#: The fixture attack's reach: two-sided, 100 px each side of the feet.
WIDE = attack(1).reach


def box(x: float, y: float = 0.0, half: float = 30.0, height: float = 40.0) -> Any:  # noqa: ANN401
    """A mob's box in virtual px, standing at `x`, `y`: `half` each side, `height` tall."""
    return (x - half, y - height, x + half, y)


#: Power Strike's and Slash Blast's reach with a one-handed sword: 22 to 73 px in
#: front of the feet, a 14 px band at chest height, one-sided.
POWER_STRIKE_1 = replace(attack(1), armed=armed(POWER_STRIKE, SWORD, CATALOGUE))
SLASH_BLAST_3 = replace(attack(3), armed=armed(SLASH_BLAST, SWORD, CATALOGUE))
SWORDSMAN = (SLASH_BLAST_3, POWER_STRIKE_1)


def test_a_cast_reaches_the_mobs_whose_box_overlaps_its_box_from_the_feet() -> None:
    reach = Reach(-100, -100, 100, 50)
    inside = [box(100.0, half=5.0), box(-100.0, half=5.0), box(0.0, -100.0 + 20.0)]
    outside = [box(106.0, half=5.0), box(-106.0, half=5.0), box(0.0, 50.0 + 100.0)]

    assert reaches((0.0, 0.0), inside + outside, reach, scale=ONE) == 3


def test_with_every_mobs_feet_at_the_spots_height_a_box_spanning_the_chest_band_is_reached() -> (
    None
):
    reach = armed(POWER_STRIKE, SWORD, CATALOGUE).reach
    # Its feet at the spot's y, 0; the band is 16 to 30 px above them. A point at
    # the feet reaches nothing, and the box does.
    assert reach.lt_y < 0
    assert reach.rb_y < 0
    assert reaches((0.0, 0.0), [box(-50.0)], reach, scale=ONE) == 1
    assert reaches((0.0, 0.0), [box(-50.0, height=5.0)], reach, scale=ONE) == 0


def test_a_one_sided_reach_counts_the_mobs_of_the_larger_side() -> None:
    reach = armed(POWER_STRIKE, SWORD, CATALOGUE).reach

    left = [box(-50.0)]
    right = [box(50.0), box(60.0)]

    assert reaches((0.0, 0.0), left, reach, scale=ONE) == 1
    assert reaches((0.0, 0.0), right, reach, scale=ONE) == 2
    # One on one side and two on the other: not summed.
    assert reaches((0.0, 0.0), left + right, reach, scale=ONE) == 2


def test_an_attack_fires_where_it_reaches_its_min_mobs() -> None:
    mobs = [box(300.0), box(330.0), box(360.0)]

    assert fires((300.0, 0.0), mobs, SWORDSMAN, scale=ONE) == (0, 3)
    assert fires((300.0, 0.0), mobs[:2], SWORDSMAN, scale=ONE) == (1, 2)
    assert fires((0.0, 0.0), mobs, SWORDSMAN, scale=ONE) is None


def test_a_candidate_is_a_spot_on_a_stretch_nearest_a_mob() -> None:
    flat = STRETCHES[0]
    assert flat.platform is FLAT

    # A mob beside the stretch's end: the spot is the end.
    found = candidates((flat,), [box(1050.0)], (attack(1),), scale=ONE)

    assert found == [((1000.0, 0.0), 0, 1)]
    assert candidates((flat,), [], (attack(1),), scale=ONE) == []
    assert HIGH in {s.platform for s in STRETCHES}


def test_a_candidate_names_the_earliest_attack_firing_there_and_its_mobs() -> None:
    flat = STRETCHES[0]
    group = [box(300.0), box(330.0), box(360.0)]
    lone = [box(600.0)]

    found = {
        spot: (index, count)
        for spot, index, count in candidates(
            (flat,), group + lone, SWORDSMAN, scale=ONE
        )
    }

    # From 377.5, the reach facing left is centred on the middle mob, and
    # Slash Blast reaches all three; from 552.5, Power Strike reaches the lone
    # one.
    assert found[(377.5, 0.0)] == (0, 3)
    assert found[(552.5, 0.0)] == (1, 1)


def test_a_one_sided_cast_is_aimed_at_the_side_reaching_more() -> None:
    reach = armed(POWER_STRIKE, SWORD, CATALOGUE).reach
    left = [box(-50.0)]
    right = [box(50.0), box(60.0)]

    assert aimed((0.0, 0.0), left + right, reach, scale=ONE) == ("right", tuple(right))
    assert aimed((0.0, 0.0), left, reach, scale=ONE) == ("left", tuple(left))
    # A two-sided reach faces nothing.
    assert aimed((0.0, 0.0), left, WIDE, scale=ONE) == (None, tuple(left))


def test_the_score_is_the_mobs_per_second_of_travel_and_offset() -> None:
    assert score(1, 2.0, 1.0) == pytest.approx(1 / 3)
    assert score(3, 4.0, 1.0) == pytest.approx(0.6)
    assert score(3, 10.0, 1.0) == pytest.approx(3 / 11)
    assert score(2, 0.0, 1.0) == 2.0


def test_a_bubbling_standing_anywhere_on_a_stretch_of_test1_is_reached_from_a_spot_tried() -> (
    None
):
    """
    #703: in the run's frames, placed through the Camera read on each, a
    standing Bubbling's detected feet sit on its platform's line (median 0.4
    virtual px), as our character's do (0.3): the detection compares like with
    like, and a mob standing on a stretch, from its end to its end, is reached
    from one of the spots tried, at the run's scale.
    """
    bubbling = MobBody(-31, -66, 26, 0)
    run_scale = (1920 / 1366, 1080 / 768)
    for stretch in TEST1.stretches(SUBWAY):
        steps = math.floor((stretch.right - stretch.left) / 8)
        for x in [stretch.left + 8 * i for i in range(steps + 1)] + [stretch.right]:
            y = stretch.y_at(x)
            assert y is not None
            mob = bubbling.at((x, y, x, y), (1.0, 1.0))

            found = candidates((stretch,), [mob], RUN_ATTACKS, scale=run_scale)

            assert found, (x, y)
            assert all(spot[1] == y for spot, _, _ in found)


def test_the_spots_tried_are_under_the_mob_and_where_each_reach_is_centred_on_it() -> (
    None
):
    flat = STRETCHES[0]
    # A two-sided reach is centred on the feet; Power Strike's, 22 to 73 px in
    # front of them, 47.5 px to either side.
    attacks = (attack(1), POWER_STRIKE_1)

    assert spots(flat, box(600.0), attacks) == [
        (600.0, 0.0),
        (647.5, 0.0),
        (552.5, 0.0),
    ]
    # Cut at the stretch's ends, each once.
    assert spots(flat, box(990.0), attacks) == [
        (990.0, 0.0),
        (1000.0, 0.0),
        (942.5, 0.0),
    ]


def test_a_spot_no_attack_fires_at_is_no_candidate() -> None:
    flat = STRETCHES[0]

    assert candidates((flat,), [box(600.0)], (attack(2),), scale=ONE) == []


def test_a_candidate_counts_what_its_attack_reaches_from_there() -> None:
    flat = STRETCHES[0]
    # Power Strike only: 2 mobs reached at 300, 1 at 600.
    mobs = [box(300.0), box(330.0), box(600.0)]

    found = candidates((flat,), mobs, (POWER_STRIKE_1,), scale=ONE)

    assert max(count for _, _, count in found) == 2
    assert {count for spot, _, count in found if spot[0] > 500} == {1}
