# Legends — agent instructions

Read this, then read **only** the doc your work needs. Guidance stays
tool-neutral: `AGENTS.md` here and in each package is read by every agent,
and there are no `CLAUDE.md` files (see `docs/SETUP.md`).

**Three rules, everywhere:**

- **You never merge into `dev`.** The maintainer does.
- **Say what you could not verify.** Green tests prove Invariants, not that the
  bot works. If your change could alter which keys reach the game, or when, say
  so.
- **Take the cleaner design when the choice is obvious.** One abstraction over
  two near-copies, one rule over two that drift apart, even when that changes
  behaviour slightly: name the change in the PR. Bring the maintainer only a
  real trade-off.

When you open a Lavish page, paste its full session URL
(`http://127.0.0.1:4387/session/<id>`) in your reply. The maintainer may be
on another machine, reaching this one through an SSH tunnel
(`docs/REMOTE_ACCESS.md`), and needs the exact URL. Do not change
`LAVISH_AXI_PORT`.

## What are you doing?

| You are…                                  | Read                                                   |
| ----------------------------------------- | ------------------------------------------------------ |
| Discussing a topic, intent or spec        | `docs/agents/topics.md` (start with `/intent`)         |
| Working a ticket, or any code change      | `docs/agents/tickets.md`                               |
| Running an epic's tickets with agents     | `docs/agents/orchestrating.md` (`/orchestrate`)        |
| Writing or porting a DecisionMaker        | `docs/agents/decision-makers.md`                       |
| Writing or changing tests                 | `docs/agents/testing.md`                               |
| Hitting a Ruff or Pyright error           | `docs/agents/typing.md`                                |
| Reviewing a PR                            | `docs/agents/code-review.md`                           |
| Filing, labelling or reading issues       | `docs/agents/issue-tracker.md`, `triage-labels.md`     |
| Checking work against the game client     | `docs/agents/game-client.md`                           |
| Tracing how a decision becomes a keypress | `docs/agents/engine-architecture.md`                   |
| Extracting or reading the client's data   | `docs/agents/game-data.md`                             |
| Training a map's detection model          | `docs/agents/map-models.md` (`/map-model`)             |

## The repo

- `botting/`: the generic engine (processes, input, logging, telemetry). It
  knows nothing about MapleStory.
- `maple/`: the game layer built on it (movement, decisions, minimap,
  interface reading).
- `game_data/`: reads the MapleStory Classic client's files into game data. It
  imports neither `maple` nor `botting`.
- `tests/`: the pytest suite. Opt-in markers `live`, `system`, `lab`,
  `client_files` and `frames` are deselected by default
  (`docs/agents/testing.md`).
  `configs/`: `.ini` settings, the Trial schedules under `configs/trials/`, and
  the saved Hunting Areas, one `configs/hunting_areas/<map id>.json` per map.
  Maps come from the client's files through `game_data/`, not from a
  hand-made file (ADR 0004).
- `toolkit/`: standalone scripts that no production code imports (only
  `tests/` may, to test them). `ml_training/`: model
  training.
- `docs/adr/`: architecture decisions. Contradicting one is allowed; doing it
  silently is not.

`maple` imports `botting`, never the reverse. These import rules, with the ones
for `game_data/` and `toolkit/` above, are a gate: `tests/test_layering.py`
fails on a new violation, and `pytest` runs it. `botting/`, `maple/` and `tests/`
each have an `AGENTS.md` with rules for that package.

**Vocabulary:** `CONTEXT.md` is the domain glossary. Use its terms, and avoid
the synonyms it rejects (`docs/agents/domain.md`).
