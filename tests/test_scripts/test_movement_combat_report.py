"""
`toolkit.movement_combat_report` (#699) on a small `telemetry.jsonl` written
here: each number it prints, and an older Session's records, which it reads
without crashing.
"""

import datetime
import json
from pathlib import Path
from typing import Any

import pytest

from botting.session.reading import load_session
from toolkit import movement_combat_report as mcr

T0 = datetime.datetime(2026, 12, 3, 12, 0, 0, tzinfo=datetime.UTC)
#: `time.monotonic()` at T0, the clock of `key.down`'s `t` and `frame_at`.
MONO = 1000.0
IGN = "Bob"


class _Session:
    """A `telemetry.jsonl`, written record by record at Session times."""

    def __init__(self) -> None:
        self.lines: list[str] = []
        self.add(0.0, "session.started", {"bots": [], "debug": False})

    def add(
        self,
        t: float,
        event_type: str,
        payload: dict[str, Any],
        cid: str | None = None,
    ) -> None:
        self.lines.append(
            json.dumps(
                {
                    "timestamp": (T0 + datetime.timedelta(seconds=t)).isoformat(),
                    "correlation_id": cid,
                    "logger_name": "test",
                    "event_type": event_type,
                    "payload": payload,
                }
            )
        )

    def plan(
        self,
        t: float,
        cid: str,
        start: tuple[float, float],
        target: tuple[float, float],
        walk: str | None,
        *,
        read_at: bool = True,
    ) -> None:
        payload: dict[str, Any] = {
            "components": ([[walk, 3]] if walk else []) + [["END_OF_MOVEMENT", 1]],
            "from_vx": start[0],
            "from_vy": start[1],
            "target_vx": target[0],
            "target_vy": target[1],
        }
        if read_at:
            payload["read_at"] = MONO + t - 0.05
        self.add(t, "movement.plan_started", payload, cid)

    def key(self, key: str, down: float, up: float | None, cid: str | None) -> None:
        """`down` and `up` in Session seconds; recorded on the monotonic clock."""
        for kind, at in (("key.down", down), ("key.up", up)):
            if at is not None:
                self.add(
                    at,
                    kind,
                    {
                        "key": key,
                        "handle": 7,
                        "t": MONO + at,
                        "wall": (T0 + datetime.timedelta(seconds=at)).timestamp(),
                        "cause": "step",
                        "origin": None,
                    },
                    cid,
                )

    def write(self, directory: Path) -> Path:
        directory.mkdir()
        (directory / "telemetry.jsonl").write_text(
            "\n".join(self.lines) + "\n", encoding="utf-8"
        )
        return directory


def _session(tmp_path: Path) -> Path:
    s = _Session()
    rotation, hitting = f"Rotation({IGN})", f"MobsHitting({IGN})"
    # Four plans: starts 0.3, 1.2 and 0.5 s apart.
    s.plan(0.0, "a", (0.0, 0.0), (100.0, 0.0), "WALK_RIGHT")
    s.key("right", 0.0, 0.2, "a")
    s.add(0.2, "action.finished", {"identifier": rotation, "outcome": "completed"}, "a")
    # Within 0.3 s and the other way: a reversal; 60 px from its target, and walks.
    s.plan(0.3, "b", (40.0, 0.0), (100.0, 0.0), "WALK_LEFT")
    s.key("left", 0.35, 0.45, "b")
    s.add(
        0.4, "action.cancels_other", {"identifier": hitting, "cancelled": rotation}, "h"
    )
    s.add(
        0.41, "action.finished", {"identifier": rotation, "outcome": "cancelled"}, "b"
    )
    # A new destination, from a Session's older record: no `read_at`.
    s.plan(1.5, "c", (100.0, 0.0), (200.0, 0.0), None, read_at=False)
    s.add(1.5, "action.blocked", {"identifier": rotation, "priority": 1}, "c")
    # At its target, and walks nowhere.
    s.plan(2.0, "d", (200.0, 0.0), (200.0, 0.0), None)
    s.key("right", 2.5, 2.9, None)

    # A cast: two looks, then the hit on the frame at 0.42; its key at 0.5.
    s.add(0.3, "combat.looked", {"frame_at": MONO + 0.30, "mobs": 0}, "l1")
    s.add(0.4, "combat.looked", {"frame_at": MONO + 0.40, "mobs": 1}, "l2")
    s.add(0.45, "combat.mobs_hit", {"mob_count": 1, "frame_at": MONO + 0.42}, "h")
    s.key("ctrl", 0.5, 0.9, "h")

    for elapsed, sent in ((10.0, False), (20.0, True), (30.0, False)):
        cycle = {"decision_maker": "MobsHitting", "started": MONO, "sent": sent}
        s.add(1.0, "decision.cycle", {**cycle, "elapsed_ms": elapsed})
    s.add(
        1.0,
        "decision.cycle",
        {
            "decision_maker": "Rotation",
            "started": MONO,
            "elapsed_ms": 5.0,
            "sent": True,
        },
    )
    for median, worst in ((1.0, 10.0), (3.0, 20.0)):
        lag = {"engine": f"Engine({IGN})", "samples": 20}
        s.add(1.0, "engine.loop_lag", {**lag, "median_ms": median, "max_ms": worst})
    for cached, elapsed in ((False, 8.0), (False, 12.0), (True, None)):
        detection = {"model": "MyCharacter", "width": 800, "height": 600}
        s.add(
            1.0,
            "detection.pass",
            {**detection, "cached": cached, "elapsed_ms": elapsed},
        )
    return s.write(tmp_path / "session")


@pytest.fixture
def printed(tmp_path: Path) -> str:
    session = load_session(_session(tmp_path) / "telemetry.jsonl")
    return "\n".join(mcr.report(session))


def test_plans_their_gaps_and_what_came_before_each(printed: str) -> None:
    assert "Plans: 4" in printed
    assert "gap between starts: median 500.0, p10 340.0, p90 1060.0 ms" in printed
    assert "3 of 4 start from the read their Path was planned from" in printed
    assert "    completed: 1" in printed
    assert "    cancelled by MobsHitting: 1" in printed
    assert "    blocked: 1" in printed
    assert "destination changed since the previous plan: 1" in printed


def test_reversals_and_standing_walks(printed: str) -> None:
    assert "first walks opposite): 1" in printed
    assert "a direction key pressed): 1 of 2 plans that start there" in printed


def test_direction_key_holds_and_the_gaps_between(printed: str) -> None:
    assert "Direction-key holds: 3" in printed
    assert "hold: median 200.0, p90 360.0 ms" in printed
    assert "gap with no direction key down: median 1100.0, p90 1860.0 ms" in printed


def test_cycles_loop_lag_and_detection_passes(printed: str) -> None:
    assert (
        "MobsHitting: 3 cycles, 1 sent an Action; median 20.0, p90 28.0, max 30.0 ms"
        in printed
    )
    assert "Rotation: 1 cycles, 1 sent an Action; median 5.0" in printed
    assert (
        "Engine: 2 s; median of medians median 2.0 ms; maxes p99 19.9, max 20.0 ms"
        in (printed)
    )
    assert "MyCharacter: 3 passes, 1 cache hits; run median 10.0, p90 11.6 ms" in (
        printed
    )


def test_reaction_per_cast_is_bounded_by_its_frame_and_the_last_look(
    printed: str,
) -> None:
    assert "Reaction per cast (combat.mobs_hit): 1 casts" in printed
    assert "frame to attack key (at least): median 80.0, p90 80.0 ms" in printed
    assert "attack key (at most): median 100.0, p90 100.0 ms" in printed
    assert "combat.mobs_hit record to attack key: median 50.0, p90 50.0 ms" in printed


def test_no_name_is_printed(printed: str) -> None:
    assert IGN not in printed


def test_an_older_session_prints_what_it_holds(tmp_path: Path) -> None:
    """A Session before #699 (and before #398): fields and records missing."""
    s = _Session()
    s.add(0.0, "movement.plan_started", {"components": [["WALK_LEFT", 2]]}, "a")
    s.add(0.5, "movement.plan_started", {"from_x": 1, "target_x": 2}, "b")
    s.add(0.6, "combat.mobs_hit", {"mob_count": 1}, "h")
    s.add(0.7, "key.down", {"key": "ctrl"}, "h")  # no `t`
    s.add(0.8, "key.up", {"key": "left", "t": "late"})
    session = load_session(s.write(tmp_path / "old") / "telemetry.jsonl")

    printed = "\n".join(mcr.report(session))

    assert "Plans: 2" in printed
    assert "0 of 2 start from the read their Path was planned from" in printed
    assert "    no outcome recorded: 1" in printed
    assert "no decision.cycle records" in printed
    assert "no engine.loop_lag records" in printed
    assert "no detection.pass records" in printed
    assert "1 casts with no attack key.down recorded" in printed
    assert "frame to attack key (at least): none" in printed


def test_a_holds_keys_are_held_like_any_others(tmp_path: Path) -> None:
    """
    #707: a hold's Steps carry the causes ``hold`` and ``lease``. The report pairs
    direction keys by ``t``, whatever sent them, so a hold is counted as one.
    """
    s = _Session()
    for kind, at, cause in (
        ("key.down", 1.0, "hold"),
        ("key.up", 1.7, "lease"),
        ("key.down", 2.0, "hold"),
        ("key.up", 2.1, "hold"),
    ):
        payload: dict[str, Any] = {
            "key": "right",
            "handle": 7,
            "t": MONO + at,
            "wall": (T0 + datetime.timedelta(seconds=at)).timestamp(),
            "cause": cause,
            "origin": None,
        }
        if kind == "key.up":
            payload["held"] = True
        s.add(at, kind, payload, "p")
    session = load_session(s.write(tmp_path / "held") / "telemetry.jsonl")

    found = mcr.holds(session.records, mcr.DIRECTION_KEYS)

    assert [(h.key, round(h.up - h.down, 3)) for h in found] == [
        ("right", 0.7),
        ("right", 0.1),
    ]


def test_the_command_line_reads_a_session_and_refuses_a_missing_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert mcr.main([str(_session(tmp_path))]) == 0
    assert "Plans: 4" in capsys.readouterr().out
    assert mcr.main([str(tmp_path / "nowhere")]) == 2


def test_percentiles_interpolate_between_ranks() -> None:
    assert mcr.percentile([1.0, 2.0, 3.0, 4.0], 50) == 2.5
    assert mcr.percentile([10.0], 90) == 10.0
