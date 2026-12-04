"""
Movement-and-combat report: where a Session's real-time loop spends its time
(#699), and each of the epic's verification numbers next to its target (#711).

Offline. It reads a recorded Session's ``telemetry.jsonl`` only: no recording
and no frame is opened, nothing is sent to the game, and no name is printed (an
Action's identifier is printed without the IGN in its parentheses).

    python -m toolkit.movement_combat_report logs/<session dir>

**Verification** comes first: each number, then its target from `TARGETS` (spec
#705 § "Decisions") and whether the run meets it:

* **the reaction**: a cast's first attack ``key.down`` ``t`` minus the
  ``frame_at`` of the ``combat.in_reach`` its ``combat.mobs_hit`` names, paired
  by Correlation ID; **time from sight to cast**, the same from
  ``combat.in_sight``;
* **the Observation gap** p90, from ``perception.rate``'s ``gaps_ms`` lists
  (any other field of it is ignored);
* **replans by reason** (``pilot.replanned``);
* **the share of time** whose Target is for ``mobs`` or that a cast fills,
  versus ``look_around`` (``destination.target``'s ``why``, each until the
  next);
* **standing walks**: a ``pilot.keys`` asking for a direction key while within
  ``ARRIVAL`` of its spot;
* **reversals**: a horizontal key replaced by the opposite within
  ``REVERSAL_WINDOW`` of its ``key.up``, neither a cast's nor with a cast in
  between, per 100 replans;
* **dropped Pilot Actions**: ``action.blocked`` with a ``Pilot`` identifier;
* **loop lag**: the p90 of ``engine.loop_lag``'s per-second worst.

Then the detail, which older Sessions hold too:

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
* **per DecisionMaker**: its decisions' time and how many sent an Action, from
  ``decision.cycles`` (#711), or from every ``decision.cycle`` before it; the
  Engines' **loop lag** (``engine.loop_lag``); and the **detection passes**
  (``detection.pass``) per model;
* **reaction per cast**: the attack's ``key.down`` ``t`` minus the frame its
  decision decided on (``combat.mobs_hit``'s ``frame_at``): the least time a
  mob was in reach before the attack; and, before #711, minus the frame of the
  last ``combat.looked`` before it, which found nothing to cast at: the most.

**An older Session** has only some of these records: a number whose records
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
    ACTION_SCHEDULED,
    ACTION_SELF_CANCELLED,
    DECISION_CYCLE,
    DECISION_CYCLES,
    DETECTION_PASS,
    ENGINE_LOOP_LAG,
    KEY_DOWN,
    KEY_UP,
)
from maple.decision_makers.providers.sources.hunting_area import HuntingAreaSource
from maple.telemetry_events import (
    COMBAT_IN_REACH,
    COMBAT_IN_SIGHT,
    COMBAT_LOOKED,
    COMBAT_MOBS_HIT,
    DESTINATION_TARGET,
    MOVEMENT_PLAN_STARTED,
    PERCEPTION_RATE,
    PILOT_KEYS,
    PILOT_REPLANNED,
)

#: The keys that walk or climb the character.
DIRECTION_KEYS: Final = frozenset({"left", "right", "up", "down"})
#: The keys that walk it one way or the other.
HORIZONTAL_KEYS: Final = frozenset({"left", "right"})
#: Virtual px within which a plan's start counts as standing at its target:
#: the Hunting Area's arrival.
ARRIVAL: Final = HuntingAreaSource.ARRIVAL
#: Seconds within which two plans whose first walks go opposite ways reverse,
#: and within which a horizontal key replaced by the opposite one reverses.
REVERSAL_WINDOW: Final = 1.0


@dataclass(frozen=True)
class Bound:
    """A target: each named number at most its limit."""

    name: str
    limits: Mapping[str, float]

    def met(self, measured: Mapping[str, float]) -> bool:
        return all(
            stat in measured and measured[stat] <= limit
            for stat, limit in self.limits.items()
        )

    def __str__(self) -> str:
        limits = ", ".join(
            f"{stat} <= {limit:g}" for stat, limit in self.limits.items()
        )
        return f"{self.name} {limits}"


#: Each verification number's target (spec #705 § "Decisions"), its bounds in
#: order: the first one the run meets is its verdict. None for a number that
#: is only reported.
TARGETS: Final[Mapping[str, tuple[Bound, ...]]] = {
    "reaction": (
        Bound("stretch", {"median": 150, "p90": 250}),
        Bound("fallback", {"median": 200, "p90": 300}),
    ),
    "sight to cast": (),
    "observation gap": (Bound("target", {"p90": 150}),),
    "replans": (),
    "share of time": (),
    "standing walks": (Bound("target", {"count": 0}),),
    "reversals": (Bound("target", {"per 100 replans": 5}),),
    "dropped Pilot Actions": (Bound("target", {"count": 0}),),
    "loop lag": (Bound("target", {"p90": 50}),),
}

#: An IGN, in an identifier such as ``Pilot(<ign>) cast``.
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
    lines += _verification(index)
    lines += _plans(index)
    lines += _keys(index)
    lines += _cycles(index)
    lines += _reaction(index)
    return lines


# --- verification (#711) ------------------------------------------------------------


def verdict(measure: str, measured: Mapping[str, float] | None) -> str:
    """
    `measure`'s target, from `TARGETS`, and whether `measured` meets it: the
    first bound met, or none. None for a number the Session does not hold.
    """
    bounds = TARGETS[measure]
    if not bounds:
        return "target: reported"
    target = "; ".join(str(b) for b in bounds)
    if measured is None:
        return f"target: {target} -> not measured"
    met = next((b.name for b in bounds if b.met(measured)), None)
    if met is None:
        return f"target: {target} -> misses {'all' if len(bounds) > 1 else 'it'}"
    return f"target: {target} -> meets {met if len(bounds) > 1 else 'it'}"


def _verification(index: _Index) -> list[str]:
    lines = ["", "Verification (each number, then its target; spec #705):"]
    for section in (
        _reaction_to_cast,
        _observation_gap,
        _replans,
        _share,
        _standing_walks,
        _reversals,
        _dropped,
        _loop_lag,
    ):
        lines += [f"  {line}" for line in section(index)]
    return lines


def _cast_ids(index: _Index) -> set[str]:
    """The casts' own Correlation IDs: their key records carry them."""
    return {
        r.correlation_id
        for r in index.by_type[COMBAT_MOBS_HIT]
        if r.correlation_id is not None
    }


def _from_start(index: _Index, start_type: str, field: str) -> tuple[list[float], int]:
    """
    For each cast whose ``combat.mobs_hit`` names a `start_type` record (its
    `field`): its attack key's ``t`` minus that record's ``frame_at``, in ms;
    with how many `start_type` records there are.
    """
    starts = {
        r.correlation_id: f
        for r in index.by_type[start_type]
        if r.correlation_id is not None
        and (f := _number(r.payload, "frame_at")) is not None
    }
    found: list[float] = []
    for hit in index.by_type[COMBAT_MOBS_HIT]:
        start = starts.get(hit.payload.get(field))
        key = _attack_key(index, hit)
        if start is not None and key is not None:
            found.append((float(key.payload["t"]) - start) * 1000)
    return found, len(index.by_type[start_type])


def _reaction_to_cast(index: _Index) -> list[str]:
    lines: list[str] = []
    for measure, start_type, field, title in (
        ("reaction", COMBAT_IN_REACH, "in_reach", "Reaction (combat.in_reach"),
        (
            "sight to cast",
            COMBAT_IN_SIGHT,
            "in_sight",
            "Sight to cast (combat.in_sight",
        ),
    ):
        found, starts = _from_start(index, start_type, field)
        head = f"{title} -> the cast's attack key.down):"
        if not starts:
            lines += [f"{head} no {start_type} records", f"  {verdict(measure, None)}"]
            continue
        measured = (
            {"median": percentile(found, 50), "p90": percentile(found, 90)}
            if found
            else None
        )
        lines.append(
            f"{head} {len(found)} of {starts} runs led to a cast; "
            f"{spread(found, 50, 90, 100)}"
        )
        lines.append(f"  {verdict(measure, measured)}")
    return lines


def _observation_gap(index: _Index) -> list[str]:
    head = "Observation gap (perception.rate gaps_ms):"
    found: list[float] = []
    for record in index.by_type[PERCEPTION_RATE]:
        each = record.payload.get("gaps_ms")
        if isinstance(each, list):
            found += [
                float(g)
                for g in each
                if isinstance(g, int | float) and not isinstance(g, bool)
            ]
    if not found:
        return [f"{head} no gaps recorded", f"  {verdict('observation gap', None)}"]
    seconds = len(index.by_type[PERCEPTION_RATE])
    return [
        f"{head} {len(found)} gaps over {seconds} s; {spread(found, 50, 90, 100)}",
        f"  {verdict('observation gap', {'p90': percentile(found, 90)})}",
    ]


def _replan_count(index: _Index) -> tuple[int, str]:
    """How many replans, and from what: ``pilot.replanned``, or before #709 the
    plans."""
    if index.by_type[PILOT_REPLANNED]:
        return len(index.by_type[PILOT_REPLANNED]), PILOT_REPLANNED
    return len(index.by_type[MOVEMENT_PLAN_STARTED]), MOVEMENT_PLAN_STARTED


def _replans(index: _Index) -> list[str]:
    reasons = Counter(
        str(r.payload.get("reason")) for r in index.by_type[PILOT_REPLANNED]
    )
    head = f"Replans by reason ({PILOT_REPLANNED}):"
    if not reasons:
        return [f"{head} no {PILOT_REPLANNED} records", f"  {verdict('replans', None)}"]
    each = ", ".join(f"{reason} {n}" for reason, n in reasons.most_common())
    return [f"{head} {reasons.total()}: {each}", f"  {verdict('replans', None)}"]


def _cast_spans(index: _Index, clock: str) -> list[tuple[float, float]]:
    """Each cast's keys, from its first down to its last up, merged: on the
    records' ``t`` (Session seconds) for `clock` ``"session"``, else on the
    keys' own ``t``."""
    by_cast: dict[str, list[float]] = defaultdict(list)
    casts = _cast_ids(index)
    for record in (*index.by_type[KEY_DOWN], *index.by_type[KEY_UP]):
        if record.correlation_id not in casts:
            continue
        at = record.t if clock == "session" else _number(record.payload, "t")
        if at is not None:
            by_cast[record.correlation_id or ""].append(at)
    spans = sorted((min(ts), max(ts)) for ts in by_cast.values())
    merged: list[tuple[float, float]] = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _overlap(start: float, end: float, spans: Sequence[tuple[float, float]]) -> float:
    return sum(max(0.0, min(end, b) - max(start, a)) for a, b in spans)


def _share(index: _Index) -> list[str]:
    head = (
        "Share of time going to mobs or casting, vs look_around (destination.target):"
    )
    targets = index.by_type[DESTINATION_TARGET]
    if not targets:
        return [
            f"{head} no {DESTINATION_TARGET} records",
            f"  {verdict('share of time', None)}",
        ]
    end = index.records[-1].t
    casts = _cast_spans(index, "session")
    mobs = look_around = 0.0
    for target, after in zip(targets, [*targets[1:], None], strict=True):
        until = end if after is None else after.t
        span = max(0.0, until - target.t)
        casting = _overlap(target.t, until, casts)
        why = target.payload.get("why")
        if why == "mobs":
            mobs += span
        else:
            mobs += casting
            if why == "look_around":
                look_around += span - casting
    total = end - targets[0].t
    if total <= 0:
        return [
            f"{head} no time after the first Target",
            f"  {verdict('share of time', None)}",
        ]
    other = total - mobs - look_around
    return [
        (
            f"{head} over {total:.0f} s: mobs or casting {mobs / total:.0%}, "
            f"look_around {look_around / total:.0%}, other {other / total:.0%}"
        ),
        f"  {verdict('share of time', None)}",
    ]


def _standing_walks(index: _Index) -> list[str]:
    head = f"Standing walks (a direction key asked within {ARRIVAL:g} px of the spot, {PILOT_KEYS}):"
    asked = [
        r.payload
        for r in index.by_type[PILOT_KEYS]
        if isinstance(keys := r.payload.get("keys"), list)
        and DIRECTION_KEYS.intersection(k for k in keys if isinstance(k, str))
    ]
    if not index.by_type[PILOT_KEYS]:
        return [
            f"{head} no {PILOT_KEYS} records (the plans' count is below)",
            f"  {verdict('standing walks', None)}",
        ]
    standing = sum(
        1
        for payload in asked
        if (here := _pair(payload.get("position"))) is not None
        and (spot := _pair(payload.get("spot"))) is not None
        and math.dist(here, spot) <= ARRIVAL
    )
    return [
        f"{head} {standing} of {len(asked)} asking for one",
        f"  {verdict('standing walks', {'count': standing})}",
    ]


def _pair(value: object) -> tuple[float, float] | None:
    if not isinstance(value, list) or len(value) != 2:
        return None
    x, y = value
    if any(isinstance(v, bool) or not isinstance(v, int | float) for v in (x, y)):
        return None
    return float(x), float(y)


def reversals(index: _Index) -> int:
    """
    Horizontal keys replaced by the opposite one within `REVERSAL_WINDOW` of
    their ``key.up``, per client, on the keys' ``t``: neither a cast's own key,
    nor with a cast in between.
    """
    casts = _cast_ids(index)
    walks = holds(
        (r for r in index.records if r.correlation_id not in casts), HORIZONTAL_KEYS
    )
    spans = _cast_spans(index, "keys")
    by_handle: dict[object, list[Hold]] = defaultdict(list)
    for hold in walks:
        by_handle[hold.handle].append(hold)
    found = 0
    for each in by_handle.values():
        each.sort(key=lambda h: h.down)
        for before, after in pairwise(each):
            if (
                after.key != before.key
                and after.down - before.up < REVERSAL_WINDOW
                and not any(
                    before.up <= a
                    and b <= after.down
                    or a <= after.down
                    and before.up <= b
                    for a, b in spans
                )
            ):
                found += 1
    return found


def _reversals(index: _Index) -> list[str]:
    replans, source = _replan_count(index)
    head = (
        f"Reversals (a horizontal key replaced by the opposite within "
        f"{REVERSAL_WINDOW:g} s, outside casts):"
    )
    count = reversals(index)
    if not replans:
        return [f"{head} {count}, no replans", f"  {verdict('reversals', None)}"]
    rate = count * 100 / replans
    return [
        f"{head} {count} over {replans} replans ({source}): {rate:.1f} per 100",
        f"  {verdict('reversals', {'per 100 replans': rate})}",
    ]


def _dropped(index: _Index) -> list[str]:
    head = "Dropped Pilot Actions (action.blocked):"
    blocked = Counter(
        nameless(str(r.payload.get("identifier")))
        for r in index.by_type[ACTION_BLOCKED]
    )
    pilot = {k: n for k, n in blocked.items() if k.startswith("Pilot")}
    scheduled = sum(
        1
        for r in index.by_type[ACTION_SCHEDULED]
        if str(r.payload.get("identifier")).startswith("Pilot")
    )
    if not pilot and not scheduled:
        each = ", ".join(f"{k} {n}" for k, n in blocked.most_common()) or "none"
        return [
            f"{head} no Pilot Action recorded; every Action blocked: {each}",
            f"  {verdict('dropped Pilot Actions', None)}",
        ]
    count = sum(pilot.values())
    each = ", ".join(f"{k} {n}" for k, n in sorted(pilot.items()))
    return [
        f"{head} {count} of {scheduled + count} sent" + (f" ({each})" if each else ""),
        f"  {verdict('dropped Pilot Actions', {'count': count})}",
    ]


def _loop_lag(index: _Index) -> list[str]:
    head = "Loop lag (engine.loop_lag, each second's worst wait):"
    worst = [
        m
        for r in index.by_type[ENGINE_LOOP_LAG]
        if (m := _number(r.payload, "max_ms")) is not None
    ]
    if not worst:
        return [f"{head} no engine.loop_lag records", f"  {verdict('loop lag', None)}"]
    return [
        f"{head} {len(worst)} s; {spread(worst, 50, 90, 100)}",
        f"  {verdict('loop lag', {'p90': percentile(worst, 90)})}",
    ]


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
    lines = _windows(index) if index.by_type[DECISION_CYCLES] else []
    lines += ["", "Per DecisionMaker (decision.cycle):"]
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


def _windows(index: _Index) -> list[str]:
    """Since #711: each second's ``decision.cycles``."""
    lines = ["", "Per DecisionMaker (decision.cycles):"]
    windows: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for record in index.by_type[DECISION_CYCLES]:
        windows[str(record.payload.get("decision_maker"))].append(record.payload)
    for name, payloads in sorted(windows.items()):
        cycles = sum(
            int(n) for p in payloads if (n := _number(p, "cycles")) is not None
        )
        sent = sum(int(n) for p in payloads if (n := _number(p, "sent")) is not None)
        maxes = [m for p in payloads if (m := _number(p, "max_ms")) is not None]
        lines.append(
            f"  {name}: {len(payloads)} s, {cycles} cycles, {sent} sent an Action; "
            f"maxes {spread(maxes, 90, 100)}"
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
