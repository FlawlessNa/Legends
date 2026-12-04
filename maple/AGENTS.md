# `maple/` — the game layer

MapleStory-specific behaviour built on the `botting/` engine: movement,
decision-making, the minimap model, and interface reading.

## Speak the glossary

`CONTEXT.md` defines this layer's vocabulary, and the movement pipeline is the
part most often described in the wrong words. It runs
**Path → Movement Plan → Input Sequence → Step**, and "Action" is a fifth thing
— the request sent to Main Process, not the compiled keystrokes. Check the
glossary before naming something in a test, an issue, or a new attribute.

## Movement

Per ADR 0002, a movement Action carries the **Movement Plan** plus the inputs
needed to compile it. It never carries a compiled Input Sequence — compilation
happens at dispatch, inside the focus lock, in the engine layer. The compiled
`action` attribute remains only as the offline movement lab's artifact.

## Calibration

`maple/calibration/` is the closed-loop **Trial** framework (`CONTEXT.md` ->
Movement calibration). It knows nothing about DecisionMakers or clients, and is
checked offline: specs, records, and `TrialDriver`, which is fed a position and a
clock and answers. The bot around it is `CalibrationBot` + the `TrialRunner`
DecisionMaker, which holds the plumbing and no judgement — put new logic on the
driver's side of that seam.

Two boundaries hold:

- A **Trial record** (gitignored, `trial_records/`) is an experiment artifact.
  Session telemetry is the logging map's, and the two are joined on a cycle's
  Correlation ID, never merged.
- A Trial ships its Movement Plan through `controller.compile_and_send` like any
  other Action. A runner that compiled for itself would measure a copy of the
  system.

## Telemetry

Event Types are constants in `maple/telemetry_events.py`, and payloads are the
`TypedDict`s beside them:

- Pass a constant, never a literal.
- The taxonomy is **additive only** — new areas and events are added freely,
  existing ones are never removed or repurposed, because an offline analyzer is
  written against them.
- Payloads carry JSON primitives only, converted at the call site: `int()`
  around anything numpy produced, a `Box` decomposed into named fields.

## Maps and minimaps

The map comes from the client's files: the profile's `map` (a game name, an
id, or `auto`) is resolved through `game_data`'s Catalogue, and `MapleBot`
serves `WORLD_MAP`, the map's `WorldMap`
(platforms, walls, ropes, portals, NPCs, the minimap transform and the static
render), through its Bot-level `MapProvider` (`maple/decision_makers/providers/`). Navigation is in
virtual px (ADR 0004). The hand-made map files (deleted, #546), `MapleMinimap`, `MinimapGrid`,
`MinimapPhysics` and the GUI map editor are retired (#399): don't bring them
back. A profile that sets `game_map` refuses to start. `data.current_map`,
`current_minimap` and `current_grid` are gone. `MOBS`, the mobs
detection looks for, stays: it is built from the map's mob spawns in the game
data, by detection class name (`maple/bots/map_mobs.py`, #548). The profile has
no `mobs`: one that sets it refuses to start, and so does a bot that detects
mobs on a map with a mob no model in `models_path` detects.

`POSITION` is the character's position in virtual px,
`Reading[VirtualPosition]`: the minimap, the camera and the characters on
screen, fused by `maple/screen/position/fusion.py` on `WORLD_MAP`. It is
read only when asked, and it is the only position in `BotData`
(`current_minimap_position` is gone, #398). Every DecisionMaker works in
virtual px on `WORLD_MAP`:

- It is `fused` when a character on screen is ours and agrees with the
  minimap, `coarse` (the minimap alone) otherwise, and `UNSURE` only when the
  minimap gives no position (C-NOGUESS, as amended by #529). A consumer that
  must not act on a coarse read branches on `VirtualPosition.source`.
- Movement Plans are planned from it on the map's `FootholdGraph`
  (`PathingProvider`, which serves `MOVEMENTS`, #396, #442): an `UNSURE` read
  plans nothing.
- The rotation's targets come from a destination source, the targeting policy
  (`random`, `smart` or `hunting_area`, named by the profile's `rotation`):
  a `Target` decided from each Observation, whose point `DestinationProvider`
  serves as `DESTINATION`, always on the platforms a Path reaches, and arrival
  is judged in virtual px. A `hunting_area` source keeps them inside a Hunting
  Area, saved in `configs/hunting_areas/<map id>.json`, and scores spots by the
  mobs reached per second of travel (`FootholdGraph.travel_times`). A `game_data` map has no
  feature cycle; custom rotation patterns are a later epic.
- The `Pilot` (`maple/decision_makers/pilot.py`) is the one DecisionMaker that
  moves the character and hits mobs: one decision per Observation, a walk held
  as Desired Keys (`Pilot(<ign>) hold`), an Atomic move sent as an Input
  Sequence (`Pilot(<ign>)`), and the Attack an Observation offers cast at once
  (`Pilot(<ign>) cast`, `hitting.py`), never cutting an Atomic move. To hold
  the character still or send it elsewhere, claim `DESTINATION`: a Pause on the
  Pilot stops its hitting too. It plans in a worker thread through
  `PathingProvider.plan`, only for a Replan reason, and serves the plan as
  `PATH` and `MOVEMENTS`. Cancel its Actions with `action_names(Pilot, ign)`,
  never `action_name`, or the hold survives the cancel.
- Movement recovery judges virtual positions and the graph Path's remaining
  time (`maple/movement_recovery.py`), fed by the Pilot once per Observation,
  and reports a long `UNSURE` streak.
- `CheckStillInMap` checks the minimap against `world_map`'s canvas.
- Mobs found on screen are placed through the camera of the frame they were
  found on (`PositionFusion.camera`, `mob_detection.mobs_in_virtual_px`).
- Our character is told apart by its name tag (`NameTagFinder`, learned where
  the minimap puts us), and, when the map's model has a `MyCharacter` class,
  by that class first, from the first frame, the tag finder behind it
  (`OwnFirstFinder`, `Character.character_finder`, #680). A `MyCharacter` box
  is cross-checked with the minimap like our tag.
- Every DecisionMaker takes the client through one Observation per frame
  (`perception.py`, #706): `PerceptionProvider`'s worker thread captures,
  reads the minimap and the position, and runs each detection model once;
  `OBSERVATION`, `FRAME`, `POSITION` and `ON_SCREEN_POSITION` are served from
  the latest one. Don't run a model or read the fusion anywhere else: take
  the Observation's mobs, Camera and position. `refresh(FRAME)` waits for an
  Observation of a frame captured after the call and blocks the loop for it;
  a decision loop awaits `fresh_observation` instead (#721).
- `ON_SCREEN_POSITION`, the box the Pilot's hitting and the `smart` source act on,
  is the Observation's: the box of the character a `fused` read chose (`Fusion.box`: the
  model's box, or our tag's text just under the feet). Otherwise it is the
  detection model's (`Character.get_onscreen_position`: a `MyCharacter` box
  outright, else `OwnCharacterPicker`'s guess), with no minimap check.
  `position.on_screen` records which answered.
- `TrialRunner` judges Trials on `POSITION`, to the driver's target in
  virtual px (#397), which it claims `DESTINATION` with for its run (#441).

Game files are read by `game_data/` (top level, importing neither `maple` nor
`botting`), not by this package. See `docs/agents/game-data.md`.

## Parked code

Two files are parked, both for the same reason: they predate the MapleStory
Classic World (MSCW) client and have not been updated for it.

- `maple/model/interface/dynamic_components/inventory.py` reads the inventory
  with private-server pixel boxes and OCR. It needs an MSCW update before use,
  and says so in its module docstring. Its code is unchanged.
- `maple/decision_makers/inventory_manager.py`, below.

`maple/decision_makers/inventory_manager.py` is **parked**: it predates the JSON
minimap rewrite, still imports `maple._old.maps` and
`maple.model.mechanics.MinimapConnection` — both gone — and therefore raises on
import. It also still reads `current_map`, `current_minimap` and their grid,
which went with the map files (#399). It is disconnected at the import boundary (commented-out lines in
`decision_makers/__init__.py`), so nothing executes it and it never reaches test
collection.

Leave it parked. Don't delete it, don't comment out its body, and don't
re-enable the import as a drive-by — reconnecting it means porting its map
handling to the current model first. When lint and type gates land, exclude this
file explicitly rather than editing it into compliance.
