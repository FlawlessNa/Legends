"""
`FootholdGraph` on the real client's maps, from the latest extraction in the
store (`python -m game_data extract`). Marked `client_files`; run with
`pytest -m client_files`. The benchmark is also `lab`: run it with
`pytest -m lab`; it records its number as `graph_longest_ms` (`--junitxml`).
"""

import functools
import random
import time
from collections.abc import Callable, Iterator

import pytest

from game_data.catalogue import Rope
from maple.model.mechanics.physics import Calibration, VRPhysics
from maple.model.navigation import (
    OVERSHOOT_MARGIN,
    ROPE_GRAB_REACH,
    TAKEOFF_LEAD,
    Direction,
    FootholdGraph,
    MoveKind,
    Point,
    Surface,
)
from maple.model.world import Platform, WorldMap

pytestmark = pytest.mark.client_files

MAPS = ("Dungeon: Damp Forest", "Victoria Road: Ellinia")

#: Platform pairs with no path, by each platform's first foothold ID: from
#: the key, none of the values is reached. In Damp Forest the way up from the
#: floor (23, 79), the low ledge (61) and the rope-top ledge (49) to the
#: middle ledges (70, 76) and the top (36, 44 to 47) is jumping between the
#: hanging ropes, whose tops are no platform (`uf` 0); the graph, like
#: the retired minimap grid, starts a jump off a rope at the top of its arc
#: (`ROPE_JUMP_SPEED` 0), so a jump from rope to rope always loses height.
#: Down, the middle ledge 70 reached 76 only by a jump left onto the rope at
#: x 81, which took off from 70's x 242 to 243 alone, 5 px inside its open
#: end: at these physics' walk (125 px/s, no Calibration constant) that is
#: inside `TAKEOFF_LEAD` (12.3 px), so it is no move, and neither 70 nor the
#: top reaches 76 (#521). At the live run's walk (149 px/s) it stays a move.
NO_PATH = {
    "Victoria Road: Ellinia": {},
    "Dungeon: Damp Forest": {
        23: [36, 44, 45, 46, 47, 70, 76],
        36: [76],
        44: [76],
        45: [76],
        46: [76],
        47: [76],
        49: [36, 44, 45, 46, 47, 70, 76],
        61: [36, 44, 45, 46, 47, 70, 76],
        70: [36, 44, 45, 46, 47, 76],
        76: [36, 44, 45, 46, 47, 70],
        79: [36, 44, 45, 46, 47, 70, 76],
    },
}


@pytest.fixture(scope="module")
def physics() -> VRPhysics:
    return VRPhysics.load()


@pytest.fixture(scope="module", params=MAPS)
def name(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture(scope="module")
def world(name: str) -> WorldMap:
    return WorldMap.load(name)


@pytest.fixture(scope="module")
def graph(world: WorldMap, physics: VRPhysics) -> FootholdGraph:
    return FootholdGraph.build(world, physics)


def middle(platform: Platform) -> Point:
    x = (platform.left + platform.right) / 2
    y = platform.y_at(x)
    assert y is not None
    return (x, y)


def on(point: Point, surface: Surface) -> bool:
    """Whether `point` lies on one of the platform's footholds, or on the rope."""
    x, y = point
    if isinstance(surface, Rope):
        top, bottom = min(surface.y1, surface.y2), max(surface.y1, surface.y2)
        return x == surface.x and top - 1e-6 <= y <= bottom + 1e-6
    for f in surface.footholds:
        if min(f.x1, f.x2) - 1e-6 <= x <= max(f.x1, f.x2) + 1e-6:
            line = f.y1 + (f.y2 - f.y1) * (x - f.x1) / (f.x2 - f.x1)
            if abs(line - y) <= 1e-6:
                return True
    return False


def take_off(surface: Surface, coord: float) -> Point:
    if isinstance(surface, Rope):
        return (surface.x, coord)
    y = surface.y_at(coord)
    assert y is not None
    return (coord, y)


def test_every_stored_move_starts_and_ends_on_a_foothold_or_a_rope(
    graph: FootholdGraph,
) -> None:
    assert graph.moves
    for m in graph.moves:
        assert on(take_off(m.source, m.low), m.source), m
        assert on(take_off(m.source, m.high), m.source), m
        assert on(m.landing_low, m.target), m
        assert on(m.landing_high, m.target), m


def queries(world: WorldMap) -> Iterator[tuple[Point, Point]]:
    """Every platform to every seventh platform, both ways."""
    points = [middle(p) for p in world.platforms]
    for i, start in enumerate(points):
        for goal in points[i % 7 :: 7]:
            yield start, goal
            yield goal, start


def test_every_move_of_a_path_starts_and_ends_on_a_foothold_or_a_rope(
    world: WorldMap, graph: FootholdGraph
) -> None:
    found = 0
    for start, goal in queries(world):
        path = graph.path(start, goal)
        if path is None:
            continue
        found += 1
        if not path.moves:
            assert start == goal
            continue
        assert path.moves[0].start == pytest.approx(start)
        assert path.moves[-1].end == pytest.approx(goal)
        for before, after in zip(path.moves, path.moves[1:], strict=False):
            assert before.end == after.start
        for m in path.moves:
            assert on(m.start, m.start_on), m
            assert on(m.end, m.end_on), m
    assert found


def test_the_platform_pairs_with_no_path_are_the_known_ones(
    name: str, world: WorldMap, graph: FootholdGraph
) -> None:
    missing: dict[int, list[int]] = {}
    for p in world.platforms:
        reached = set(graph.reachable(middle(p)))
        lost = sorted(q.footholds[0].id for q in world.platforms if q not in reached)
        if lost:
            missing[p.footholds[0].id] = lost

    assert missing == NO_PATH[name]


def test_ellinia_bottom_to_top_takes_the_portal_and_ropes() -> None:
    world = WorldMap.load("Victoria Road: Ellinia")
    graph = FootholdGraph.build(world, VRPhysics.load())
    lowest = max(world.platforms, key=lambda p: middle(p)[1])
    highest = min(world.platforms, key=lambda p: middle(p)[1])

    path = graph.path(middle(lowest), middle(highest))

    assert path is not None
    kinds = {m.kind.value for m in path.moves}
    assert {"portal", "climb", "jump"} <= kinds


# --- the benchmark ---------------------------------------------------------------

#: #302's acceptance criterion 6: a path on Ellinia in under 20 ms. It replaced
#: the comparison with the minimap grid, which #399 retired with the map files.
LONGEST_QUERY_S = 0.020


def best_of(runs: int, query: object) -> float:
    assert callable(query)
    times = []
    for _ in range(runs):
        began = time.perf_counter()
        query()
        times.append(time.perf_counter() - began)
    return min(times)


@pytest.mark.lab
def test_the_graphs_longest_query_on_ellinia_takes_under_20_ms(
    physics: VRPhysics, record_property: Callable[[str, object], None]
) -> None:
    world = WorldMap.load("Victoria Road: Ellinia")
    graph = FootholdGraph.build(world, physics)
    lowest = max(world.platforms, key=lambda p: middle(p)[1])
    highest = min(world.platforms, key=lambda p: middle(p)[1])
    longest = 0.0
    for p in world.platforms:
        for start, goal in ((middle(lowest), middle(p)), (middle(p), middle(highest))):
            longest = max(longest, best_of(3, lambda s=start, g=goal: graph.path(s, g)))

    record_property("graph_longest_ms", round(1000 * longest, 1))
    assert longest < LONGEST_QUERY_S, (
        f"FootholdGraph's longest query {1000 * longest:.1f} ms"
    )


#: #708: the targeting policy's travel search on 10003061, the map of the
#: movement-combat epic's runs. Over this, the policy would time only the 5
#: best spots by straight line.
TRAVEL_TIMES_S = 0.030


@pytest.mark.lab
def test_travel_times_on_10003061_take_under_30_ms(
    physics: VRPhysics, record_property: Callable[[str, object], None]
) -> None:
    """
    The spots `hunting_area` tries for 20 Bubblings standing at random on the
    `test1` area's stretches, with the swordsman's two attacks of that run, from
    a random spot on them: the slowest of 30 such searches.
    """
    # Imported here: a test of the model, which this one borrows a policy for.
    from maple.decision_makers.providers.sources.hunting_area import candidates
    from maple.model.characters.reach import Reach
    from maple.model.world import HuntingArea
    from tests.test_maple.serving import attack

    world = WorldMap.load(10003061)
    graph = FootholdGraph.build(world, physics)
    stretches = HuntingArea(-214, -248, 474, 180).stretches(world)
    reach = Reach(-75, -30, -47, -16)
    attacks = (attack(3, reach, "Slash Blast"), attack(1, reach, "Power Strike"))
    rng = random.Random(708)

    def on_a_stretch() -> Point:
        stretch = rng.choice(stretches)
        x = rng.uniform(stretch.left, stretch.right)
        y = stretch.y_at(x)
        assert y is not None
        return (x, y)

    slowest, spots_tried = 0.0, 0
    for _ in range(30):
        mobs = [
            (x - 28, y - 66, x + 28, y) for x, y in (on_a_stretch() for _ in range(20))
        ]
        spots = [
            spot
            for spot, _, _ in candidates(stretches, mobs, attacks, scale=(1.4, 1.4))
        ]
        start = on_a_stretch()
        search = functools.partial(graph.travel_times, start, spots)
        slowest = max(slowest, best_of(1, search))
        spots_tried = max(spots_tried, len(spots))

    record_property("travel_times_slowest_ms", round(1000 * slowest, 1))
    record_property("travel_times_most_spots", spots_tried)
    assert slowest < TRAVEL_TIMES_S, (
        f"travel_times took {1000 * slowest:.1f} ms for up to {spots_tried} spots"
    )


def test_no_path_between_joined_platforms_holds_a_jump_that_saves_no_time(
    graph: FootholdGraph,
) -> None:
    """A trip of 120 px centred on each join, from one platform to the other."""
    trips = 0
    for join in (m for m in graph.moves if m.kind is MoveKind.WALK):
        x, y = join.landing_low
        sign = 1 if join.direction is Direction.RIGHT else -1
        start, goal = (x - 60 * sign, y), (x + 60 * sign, y)
        try:
            path = graph.path(start, goal)
        except ValueError:
            continue  # a point that lies on no surface
        if (
            path is None
            or path.moves[0].start_on != join.source
            or path.moves[-1].end_on != join.target
        ):
            continue
        trips += 1
        assert MoveKind.JUMP not in {m.kind for m in path.moves}, (join, path)
    # Damp Forest has no joins; Ellinia's are flat and plentiful.
    assert trips or not any(m.kind is MoveKind.WALK for m in graph.moves)


# --- the jumps the physics Trials could not land (#509) ---------------------------

#: The physics of the `physics-jump-only` run of 2026-11-13: speed 100%, the
#: walk Calibration constant 1.19.
JUMP_RUN = Calibration(walk=1.19)

#: What that run saw land: the highest rise onto a platform, and the landing
#: nearest an open end that landed (`JUMP_RISE_SHARE`, `LANDING_MARGIN`).
HIGHEST_RISE_SEEN = 73.6
NARROWEST_MARGIN_SEEN = 15.5


@pytest.mark.parametrize(
    ("start", "goal"),
    [
        # From the bottom up the rope at x -316 to the `gap-` Trials' start: the
        # Path jumped off the rope-top ledge at x -413 to land 1.1 px inside the
        # left end of the platform above, and fell (1 landing in 6).
        ((-420.0, 237.0), (-620.0, -52.0)),
        # The `branch-` Trials' start, from the slope they fell back to: the
        # Path jumped left at x 663 to land 77.0 px up, at the top of a 77.006
        # px arc (no landing in 40).
        ((565.0, 153.0), (180.0, -40.0)),
    ],
)
def test_ellinias_paths_jump_only_where_a_landing_was_seen_live(
    start: Point, goal: Point
) -> None:
    world = WorldMap.load("Victoria Road: Ellinia")
    physics = VRPhysics.load(calibration=JUMP_RUN)
    graph = FootholdGraph.build(world, physics)

    path = graph.path(start, goal)

    assert path is not None
    for move in path.moves:
        if move.kind is not MoveKind.JUMP or not isinstance(move.end_on, Platform):
            continue
        assert move.start[1] - move.end[1] <= HIGHEST_RISE_SEEN, move
        if move.direction in (Direction.LEFT, Direction.RIGHT):
            inside = min(
                move.end[0] - move.end_on.left, move.end_on.right - move.end[0]
            )
            assert inside >= NARROWEST_MARGIN_SEEN, move


def test_ellinia_down_from_the_ladders_top_drops_nowhere_within_its_reach(
    physics: VRPhysics,
) -> None:
    # #516: from the coarse read the live record planned from, 9 px off the
    # ladder at x 627, the Path down it was a drop the down key turned into a
    # grab of the ladder. No drop now takes off within reach of its top.
    graph = FootholdGraph.build(WorldMap.load("Victoria Road: Ellinia"), physics)

    path = graph.path((618.0, -763.0), (627.0, -500.0))

    assert path is not None
    for move in path.moves:
        if move.kind is MoveKind.DROP:
            assert abs(move.start[0] - 627) > ROPE_GRAB_REACH


# --- the chained jump that never took off (#515) ----------------------------------


@pytest.mark.parametrize(
    "start",
    [
        # `gap-right-1`'s cycle 9, on the rope-top ledge: the Path jumped onto
        # the slope above, walked 16.5 px to its open left end at x -484, and
        # jumped from that end exactly, the one point that jump lands from. The
        # jump key went down after the character had walked off it.
        (-379.4, -1.5),
        # The same chain from the top of the rope at x -316.
        (-316.0, -1.7),
    ],
)
def test_ellinias_chain_to_the_gap_trials_takes_off_inside_every_open_end(
    start: Point,
) -> None:
    world = WorldMap.load("Victoria Road: Ellinia")
    physics = VRPhysics.load(calibration=JUMP_RUN)
    graph = FootholdGraph.build(world, physics)

    path = graph.path(start, (-620.0, -52.0))

    assert path is not None
    margin = physics.walk_speed * TAKEOFF_LEAD
    jumps = [m for m in path.moves if m.kind is MoveKind.JUMP]
    assert jumps
    for move in jumps:
        if not isinstance(move.start_on, Platform):
            continue
        if move.direction is Direction.LEFT:
            assert move.start[0] - move.start_on.left >= margin - 1e-6, move
        elif move.direction is Direction.RIGHT:
            assert move.start_on.right - move.start[0] >= margin - 1e-6, move


# --- the retry hotspots of the climb (#542) ----------------------------------------

#: The physics of runs 28 to 30 (2026-11-15): speed 100%, their Calibration
#: constants.
CLIMB_RUNS = Calibration(walk=1.19, jump=0.96, climb=0.95)

#: Virtual px inside the slope's open end that hotspot 1's landing was
#: planned at, and went past every time (14 of 14).
PASSED_EVERY_TIME = 16.4


def test_ellinias_hop_onto_the_portal_slope_lands_clear_of_its_end() -> None:
    """
    Hotspot 1: from the floor, the jump onto the slope below the portal
    landed 16.4 px inside its open right end, which it heads for, and went
    past it 14 times in 14 (runs 28 to 30). It now lands at least
    `OVERSHOOT_MARGIN` inside.
    """
    world = WorldMap.load("Victoria Road: Ellinia")
    graph = FootholdGraph.build(world, VRPhysics.load(calibration=CLIMB_RUNS))

    path = graph.path((246.0, 294.0), (478.0, 180.0))

    assert path is not None
    onto = [
        m
        for m in path.moves
        if m.kind is MoveKind.JUMP
        and isinstance(m.end_on, Platform)
        and m.end_on.right == 359
    ]
    assert onto
    for move in onto:
        assert isinstance(move.end_on, Platform)
        inside = move.end_on.right - move.end[0]
        assert inside > PASSED_EVERY_TIME, move
        assert inside >= OVERSHOOT_MARGIN - 1e-6, move


@pytest.mark.parametrize(
    "start",
    [
        # Hotspot 2: from the portal's exit side, and from the far side after
        # a jump that passed the rope.
        (-843.0, -2480.0),
        (-700.0, -2484.0),
    ],
)
def test_ellinias_hop_onto_the_rope_after_the_portal_grabs_it_past_the_top(
    start: Point,
) -> None:
    """
    Hotspot 2: the Path took off 7 px from the rope at x -772 and passed it
    (24 of 24 jumps keyed within 21.8 px of a rope did, runs 28 to 30). It now
    takes off where a jump up to `TAKEOFF_LEAD` late still meets the rope
    within reach past the top of its arc.
    """
    world = WorldMap.load("Victoria Road: Ellinia")
    physics = VRPhysics.load(calibration=CLIMB_RUNS)
    graph = FootholdGraph.build(world, physics)

    path = graph.path(start, (-248.0, -2943.0))

    assert path is not None
    grab = next(m for m in path.moves if isinstance(m.end_on, Rope))
    assert isinstance(grab.end_on, Rope)
    walk = physics.walk_speed
    apex = physics.jump_speed / physics.gravity
    nearest = walk * apex + walk * TAKEOFF_LEAD - ROPE_GRAB_REACH
    assert grab.end_on.x == -772
    assert abs(grab.end[0] - grab.start[0]) >= nearest - 1e-6, grab
