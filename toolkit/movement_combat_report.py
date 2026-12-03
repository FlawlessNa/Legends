"""
Movement-and-combat report: where a Session's real-time loop spends its time (#699).

Offline. It reads a recorded Session's ``telemetry.jsonl`` only: no recording
and no frame is opened, nothing is sent to the game, and no name is printed (an
Action's identifier is printed without the IGN in its parentheses).

    python -m toolkit.movement_combat_report logs/<session dir>

It prints, from the records the Session holds:

* **plans** (``movement.plan_started``): how many, the gap between two starts,
  and what came just before each one: the previous plan's Action completed, was
  cancelled (and by whom), was blocked, or raised; and whether the destination
  changed since the previous plan;
* **reversals**: two plans less than ``REVERSAL_WINDOW`` apart whose first walks
  go opposite ways;
* **standing walks**: plans that start within ``ARRIVAL`` of their target and
  still press a direction key;
* **direction keys** (``key.down``/``key.up`` of ``DIRECTION_KEYS``): each hold,
  and each gap with no direction key down;
* **per DecisionMaker** (``decision.cycle``): its decisions' time and how many
  sent an Action; the Engines' **loop lag** (``engine.loop_lag``); and the
  **detection passes** (``detection.pass``) per model;
* **reaction per cast**: the attack's ``key.down`` ``t`` minus the frame its
  decision decided on (``combat.mobs_hit``'s ``frame_at``): the least time a
  mob was in reach before the attack; and minus the frame of the last
  ``combat.looked`` before it, which found nothing to cast at: the most.

**An older Session** has only some of these records: a section whose records
are missing says so, and a record missing a field is left out of the numbers
that need it, never a crash. Before #699, ``movement.plan_started``'s start was
the position read when the plan was sent, not the one its Path was planned
from: the report says how many plans carry the Path's own (``read_at``).
"""

from __future__ import annotations

import argparse
import math
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import Any, Final

from botting.session.reading import (
    Record,
    Session,
    SessionError,
    load_session,
    telemetry_path,
)
from botting.telemetry_events import (
    ACTION_BLOCKED,
    ACTION_CANCELS_OTHER,
    ACTION_FINISHED,
    ACTION_SELF_CANCELLED,
    DECISION_CYCLE,
    DETECTION_PASS,
    ENGINE_LOOP_LAG,
    KEY_DOWN,
    KEY_UP,
)
from maple.decision_makers.providers.sources.hunting_area import HuntingAreaSource
from maple.telemetry_events import (
    COMBAT_LOOKED,
    COMBAT_MOBS_HIT,
    MOVEMENT_PLAN_STARTED,
)

#: The keys that walk or climb the character.
DIRECTION_KEYS: Final = frozenset({"left", "right", "up", "down"})
#: Virtual px within which a plan's start counts as standing at its target:
#: the Hunting Area's arrival.
ARRIVAL: Final = HuntingAreaSource.ARRIVAL
#: Seconds within which two plans whose first walks go opposite ways reverse.
REVERSAL_WINDOW: Final = 1.0

#: An IGN, in an identifier such as ``MobsHitting(<ign>)``.
_IGN = re.compile(r"\([^)]*\)")


# --- numbers -----------------------------------------------------------------------


def percentile(values: Sequence[float], q: float) -> float:
    """The `q`-th percentile (0 to 100) of `values`, interpolated between ranks."""
    ordered = sorted(values)
    if not ordered:
        raise ValueError("no values")
    rank = (len(ordered) - 1) * q / 100
    low, high = math.floor(rank), math.ceil(rank)
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def spread(values: Sequence[float], *qs: float, unit: str = "ms") -> str:
    """`values`' percentiles named as `p50` is the median: `median 12.0 ms, p90 …`."""
    if not values:
        return "none"
    parts = []
    for q in qs:
        name = "median" if q == 50 else ("max" if q == 100 else f"p{q:g}")
        parts.append(f"{name} {percentile(values, q):.1f}")
    return ", ".join(parts) + f" {unit}"


def _number(payload: Mapping[str, Any], key: str) -> float | None:
    value = payload.get(key)
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _point(payload: Mapping[str, Any], x: str, y: str) -> tuple[float, float] | None:
    px, py = _number(payload, x), _number(payload, y)
    return None if px is None or py is None else (px, py)


def nameless(identifier: str) -> str:
    """An identifier without the IGN in its parentheses."""
    return _IGN.sub("", identifier)


# --- what the records say -------------------------------------------------------


@dataclass(frozen=True)
class Plan:
    """One ``movement.plan_started``."""

    t: float
    correlation_id: str | None
    #: Virtual px; None in a Session before they were recorded (#398).
    start: tuple[float, float] | None
    target: tuple[float, float] | None
    #: The first walk's way, ``LEFT`` or ``RIGHT``; None with no walk.
    first_walk: str | None
    #: Whether the start is the Path's own read (#699).
    planned_from: bool

    @classmethod
    def of(cls, record: Record) -> Plan:
        payload = record.payload
        first_walk = None
        for component in payload.get("components") or ():
            name = component[0] if isinstance(component, list) and component else None
            if isinstance(name, str) and name.startswith("WALK_"):
                first_walk = name.removeprefix("WALK_")
                break
        return cls(
            record.t,
            record.correlation_id,
            _point(payload, "from_vx", "from_vy"),
            _point(payload, "target_vx", "target_vy"),
            first_walk,
            _number(payload, "read_at") is not None,
        )


@dataclass(frozen=True)
class Hold:
    """A key held down: from its ``key.down`` to its ``key.up``, on their ``t``."""

    handle: object
    key: str
    down: float
    up: float


def holds(records: Iterable[Record], keys: frozenset[str]) -> list[Hold]:
    """Every hold of `keys`, paired per client and key in ``t`` order."""
    transitions: list[tuple[float, int, object, str]] = []
    for record in records:
        if record.event_type not in (KEY_DOWN, KEY_UP):
            continue
        t, key = _number(record.payload, "t"), record.payload.get("key")
        if t is None or key not in keys:
            continue
        transitions.append(
            (t, record.event_type == KEY_DOWN, record.payload.get("handle"), key)
        )
    transitions.sort(key=lambda x: (x[0], x[1]))
    down_at: dict[tuple[object, str], float] = {}
    found: list[Hold] = []
    for t, is_down, handle, key in transitions:
        if is_down:
            down_at.setdefault((handle, key), t)
        elif (handle, key) in down_at:
            found.append(Hold(handle, key, down_at.pop((handle, key)), t))
    return found


def gaps(found: Sequence[Hold]) -> list[float]:
    """Seconds between holds with no key of them down, per client."""
    by_handle: dict[object, list[Hold]] = defaultdict(list)
    for hold in found:
        by_handle[hold.handle].append(hold)
    result: list[float] = []
    for each in by_handle.values():
        each.sort(key=lambda h: h.down)
        end = each[0].up
        for hold in each[1:]:
            if hold.down > end:
                result.append(hold.down - end)
            end = max(end, hold.up)
    return result


class _Index:
    """The records a report needs, by Correlation ID and by type."""

    def __init__(self, records: Sequence[Record]) -> None:
        self.records = records
        self.by_type: dict[str, list[Record]] = defaultdict(list)
        self.by_id: dict[str, list[Record]] = defaultdict(list)
        for record in records:
            self.by_type[record.event_type].append(record)
            if record.correlation_id is not None:
                self.by_id[record.correlation_id].append(record)

    def fate(self, plan: Plan) -> str:
        """What became of `plan`'s Action: how it ended, and who cancelled it."""
        own = self.by_id.get(plan.correlation_id or "", [])
        finished = next((r for r in own if r.event_type == ACTION_FINISHED), None)
        if finished is None:
            if any(r.event_type == ACTION_BLOCKED for r in own):
                return "blocked"
            return "no outcome recorded"
        outcome = finished.payload.get("outcome")
        if outcome != "cancelled":
            return str(outcome)
        return f"cancelled by {self._canceller(plan, finished)}"

    def _canceller(self, plan: Plan, finished: Record) -> str:
        identifier = finished.payload.get("identifier")
        who = None
        for record in self.by_type[ACTION_CANCELS_OTHER]:
            if (
                plan.t <= record.t <= finished.t
                and record.payload.get("cancelled") == identifier
            ):
                who = nameless(str(record.payload.get("identifier")))
        if who is not None:
            return who
        for record in self.by_type[ACTION_SELF_CANCELLED]:
            if (
                plan.t <= record.t <= finished.t
                and record.payload.get("identifier") == identifier
            ):
                return "its own next request"
        return "unknown"


# --- the report ------------------------------------------------------------------


def report(session: Session) -> list[str]:
    """The report's lines, for `session`."""
    index = _Index(session.records)
    lines = [f"Session {session.path.parent.name}: {len(session.records)} records"]
    lines += _plans(index)
    lines += _keys(index)
    lines += _cycles(index)
    lines += _reaction(index)
    return lines


def _plans(index: _Index) -> list[str]:
    plans = [Plan.of(r) for r in index.by_type[MOVEMENT_PLAN_STARTED]]
    lines = ["", f"Plans: {len(plans)}"]
    if not plans:
        return [*lines, "  no movement.plan_started records"]
    starts = [p.t for p in plans]
    between = [(b - a) * 1000 for a, b in pairwise(starts)]
    lines.append(f"  gap between starts: {spread(between, 50, 10, 90)}")
    own = sum(p.planned_from for p in plans)
    lines.append(
        f"  {own} of {len(plans)} start from the read their Path was planned "
        "from (read_at); the rest log the position read when sent"
    )

    before: Counter[str] = Counter()
    changed = 0
    for previous, plan in pairwise(plans):
        before[index.fate(previous)] += 1
        if (
            previous.target is not None
            and plan.target is not None
            and previous.target != plan.target
        ):
            changed += 1
    lines.append("  just before each plan, the previous plan's Action:")
    for fate, count in before.most_common():
        lines.append(f"    {fate}: {count}")
    lines.append(f"  destination changed since the previous plan: {changed}")

    reversals = sum(
        1
        for a, b in pairwise(plans)
        if b.t - a.t < REVERSAL_WINDOW
        and a.first_walk is not None
        and b.first_walk is not None
        and a.first_walk != b.first_walk
    )
    lines.append(
        f"Reversals (two plans < {REVERSAL_WINDOW:g} s apart, first walks "
        f"opposite): {reversals}"
    )

    standing = [
        p
        for p in plans
        if p.start is not None
        and p.target is not None
        and math.dist(p.start, p.target) <= ARRIVAL
    ]
    walking = [
        p
        for p in standing
        if any(
            r.event_type == KEY_DOWN and r.payload.get("key") in DIRECTION_KEYS
            for r in index.by_id.get(p.correlation_id or "", [])
        )
    ]
    lines.append(
        f"Standing walks (start within {ARRIVAL:g} px of the target, a direction "
        f"key pressed): {len(walking)} of {len(standing)} plans that start there"
    )
    return lines


def _keys(index: _Index) -> list[str]:
    found = holds(index.records, DIRECTION_KEYS)
    lines = ["", f"Direction-key holds: {len(found)}"]
    if not found:
        return [*lines, "  no direction key.down/key.up pairs"]
    durations = [(h.up - h.down) * 1000 for h in found]
    lines.append(f"  hold: {spread(durations, 50, 90)}")
    idle = [g * 1000 for g in gaps(found)]
    lines.append(f"  gap with no direction key down: {spread(idle, 50, 90)}")
    return lines


def _cycles(index: _Index) -> list[str]:
    lines = ["", "Per DecisionMaker (decision.cycle):"]
    cycles: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for record in index.by_type[DECISION_CYCLE]:
        cycles[str(record.payload.get("decision_maker"))].append(record.payload)
    if not cycles:
        lines.append("  no decision.cycle records")
    for name, payloads in sorted(cycles.items()):
        times = [t for p in payloads if (t := _number(p, "elapsed_ms")) is not None]
        sent = sum(1 for p in payloads if p.get("sent") is True)
        lines.append(
            f"  {name}: {len(payloads)} cycles, {sent} sent an Action; "
            f"{spread(times, 50, 90, 100)}"
        )

    lines.append("Loop lag (engine.loop_lag, per-second median and max):")
    lag: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for record in index.by_type[ENGINE_LOOP_LAG]:
        lag[nameless(str(record.payload.get("engine")))].append(record.payload)
    if not lag:
        lines.append("  no engine.loop_lag records")
    for engine, payloads in sorted(lag.items()):
        medians = [m for p in payloads if (m := _number(p, "median_ms")) is not None]
        maxes = [m for p in payloads if (m := _number(p, "max_ms")) is not None]
        lines.append(
            f"  {engine}: {len(payloads)} s; median of medians "
            f"{spread(medians, 50)}; maxes {spread(maxes, 99, 100)}"
        )

    lines.append("Detection passes (detection.pass):")
    passes: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for record in index.by_type[DETECTION_PASS]:
        passes[str(record.payload.get("model"))].append(record.payload)
    if not passes:
        lines.append("  no detection.pass records")
    for model, payloads in sorted(passes.items()):
        hits = sum(1 for p in payloads if p.get("cached") is True)
        runs = [
            t
            for p in payloads
            if p.get("cached") is not True
            and (t := _number(p, "elapsed_ms")) is not None
        ]
        lines.append(
            f"  {model}: {len(payloads)} passes, {hits} cache hits; "
            f"run {spread(runs, 50, 90)}"
        )
    return lines


def _attack_key(index: _Index, hit: Record) -> Record | None:
    """The first ``key.down`` of the cast `hit` decided that isn't a direction."""
    downs = [
        r
        for r in index.by_id.get(hit.correlation_id or "", [])
        if r.event_type == KEY_DOWN
        and r.payload.get("key") not in DIRECTION_KEYS
        and _number(r.payload, "t") is not None
    ]
    return min(downs, key=lambda r: r.payload["t"], default=None)


def _reaction(index: _Index) -> list[str]:
    hits = index.by_type[COMBAT_MOBS_HIT]
    looked = sorted(
        f
        for r in index.by_type[COMBAT_LOOKED]
        if (f := _number(r.payload, "frame_at")) is not None
    )
    lines = ["", f"Reaction per cast (combat.mobs_hit): {len(hits)} casts"]
    least: list[float] = []
    most: list[float] = []
    emitted: list[float] = []
    keyless = 0
    for hit in hits:
        key = _attack_key(index, hit)
        if key is None:
            keyless += 1
            continue
        key_t = float(key.payload["t"])
        wall = _number(key.payload, "wall")
        if wall is not None:
            emitted.append((wall - hit.timestamp.timestamp()) * 1000)
        frame_at = _number(hit.payload, "frame_at")
        if frame_at is None:
            continue
        least.append((key_t - frame_at) * 1000)
        earlier = [f for f in looked if f < frame_at]
        if earlier:
            most.append((key_t - earlier[-1]) * 1000)
    if keyless:
        lines.append(f"  {keyless} casts with no attack key.down recorded")
    lines.append(f"  frame to attack key (at least): {spread(least, 50, 90)}")
    lines.append(
        f"  last frame looked at to attack key (at most): {spread(most, 50, 90)}"
    )
    lines.append(f"  combat.mobs_hit record to attack key: {spread(emitted, 50, 90)}")
    return lines


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m toolkit.movement_combat_report",
        description=__doc__.split("\n\n")[0] if __doc__ else None,
    )
    parser.add_argument(
        "session", type=Path, help="A Session directory, or its telemetry.jsonl."
    )
    args = parser.parse_args(argv)
    try:
        session = load_session(telemetry_path(args.session))
    except SessionError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    print("\n".join(report(session)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
