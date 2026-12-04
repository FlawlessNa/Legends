# Legends

A MapleStory botting framework. `botting/` is the generic engine (process
orchestration, input control, logging); `maple/` is the game-specific layer
(movement, decision-making, screen reading) built on top of it. The map comes
from the client's files through `game_data/`, and navigation works in its
virtual coordinates (ADR 0004).

## Language

**Session**:
One run of the bot, from `SessionManager` creation (spawning the `Engine`,
`PeripheralsProcess`, and child task processes) through teardown. All logging
and telemetry for a run is scoped to its Session — one Session, one log
directory.
_Avoid_: Run, execution — "Session" is the existing term (`SessionManager`,
`botting/core/session_manager.py`); don't introduce a synonym for it.

**Probe**:
The CLI `python -m maple.probe`: it takes screenshots of the game window and
sends it key presses, short holds, chat text and clicks, with no Session
running. Each input command is one whole gesture that ends with every key
released. One command, `resolution`, is a short scripted sequence of them: it
sets the client's windowed size through the Options window. Using it while a Session runs is against the rules, though nothing
stops it.
_Avoid_: Debug tool, test harness — the probe is for looking at the client, not
for driving the bot.

**Test Session**:
A Session the maintainer starts with `--test` (`python -m maple.launchers.run
<profile> --test`) so that an agent can verify a change on it. It runs a
throwaway Bot holding only the DecisionMakers under test, and records its video
with the `[TEST]` section of `recordings.ini`. The agent reads its Telemetry
Records with `python -m botting.session` and ends it with `stop`, but never
sends keys or steers it. It lasts a few minutes.
_Avoid_: Test run, QA run — and not a `lab` test, which is a pytest marker; the
pytest suite never starts a Test Session.

**Telemetry Record**:
One JSONL line describing a single decision or action a `DecisionMaker`
made and why: `{timestamp, correlation_id, logger_name, event_type,
payload}`. Distinct from a text-log line — text logs carry narrative
(warnings, errors, lifecycle); Telemetry Records carry the diagnostic
"what did the bot decide and why," meant for machine analysis, not eyeballing.
_Avoid_: Log entry, event log — both blur the record/narrative-log
distinction this concept exists to make.

**Correlation ID**:
A `uuid.uuid4()` identifying one `DecisionMaker._decide()` call, and carried by
every Telemetry Record that call caused — including the ones emitted in Main
Process once the resulting action is dispatched. Ties a decision to what it
caused into one traceable chain. Its span is exactly that one call: a behaviour
pursued across several consecutive calls is several Correlation IDs, stitched
back together offline by the analyzer rather than at runtime. A record with no
originating decision (Session startup, listener lifecycle) carries no
Correlation ID at all.
_Avoid_: Action ID — collides with the existing `ActionRequest` type. Also
avoid calling a multi-call behaviour "one correlation" — that unit is an
Attempt, and it is the analyzer's to reconstruct.

**Producer**:
A subsystem that emits Telemetry Records via `emit_event()`. Movement is the
first Producer; any `DecisionMaker` subclass can become one.

**Event Type**:
The stable, semantic name of what a Telemetry Record describes — a dotted
`<area>.<event>` string, where the area is a behaviour domain an analyzer would
filter a Session on (movement, rotation, recovery, inventory, rebuff, combat,
session). Deliberately redundant with `logger_name`: that field is a Python
module path, ideal for routing to a Log Bucket but churning whenever a file
moves, whereas an Event Type is the grouping key the offline analyzer is
written against, so it must outlive refactors. Governed by convention rather
than validated at runtime — telemetry is never allowed to raise inside a
Producer. Additive only: new Event Types are added freely, existing ones are
never removed or repurposed.
_Avoid_: Event name, log type — both suggest a label chosen per call site,
whereas an Event Type is a shared vocabulary the analyzer is written against.

**Log Bucket**:
The text-log file a record is routed to, derived from its logger name — one of
movement, inputs, decisions, or other, alongside a combined file carrying all
four. A partition of the code by area, never by severity; every record belongs
to exactly one Bucket.
_Avoid_: Subsystem — used loosely across the codebase for any package, whereas
a Log Bucket is specifically a routing destination.

**Console Threshold**:
The minimum severity a record must carry to appear on the live console, looked
up per logger name. Independent of what the log files capture, which is always
everything. Separates "do I want to watch this right now" from "how bad is
this" — the two questions the retired per-module `LOG_LEVEL` constants
conflated.
_Avoid_: Log level — a record's severity and its console visibility are
distinct dials, and one word for both is the confusion this term exists to
prevent.

## Decision-making

The framework DecisionMakers are built on (ADR 0004).
Every DecisionMaker runs on the Supervisor, Pauses, Data Keys, Providers, Claims and Signals (epic #432); the mixins they replace are gone.

**Supervisor**:
The one owner of a Bot's decision loops (`botting/core/supervisor.py`).
It starts every DecisionMaker's loops once the Bot is assembled, calls its `on_start()` before every start and restart and its `on_stop()` once they have stopped, holds what it holds for a run (`holds_for_run()`) in between, and is the only thing that cancels or restarts a loop.
It runs in the Engine's event loop, with no thread and no Manager object.
_Avoid_: Scheduler, task manager - `AsyncTaskManager` is Main Process's arbiter of Actions, a different thing.

**Pause**:
A hold on one DecisionMaker class in one Bot, taken by a holder (a DecisionMaker, or the user) for a reason.
A DecisionMaker holding at least one Pause has its loops cancelled and keeps its state; once the last is released, `on_start()` runs and its loops start again.
Pauses stack, and cover their exact class only, never a subclass.
A DecisionMaker's own are scoped to its `async with self.pause(...)` block, so they are released however the block exits, the holder itself being paused included.
A user-held Pause (Discord `PAUSE`, `pause_for_user`) lasts until Discord `RESUME`.
_Avoid_: Disable, suspend - the legacy shim that disabled a DecisionMaker, unscoped, went with the mixins (#444).

**Data Key**:
The name and type of one piece of data a Bot shares between its DecisionMakers (`Key[T]`), naming the one Provider that produces it.
A DecisionMaker declares the keys it reads, and reads no others.
_Avoid_: Attribute, managed attribute - a `ManagedAttribute` is where a key's value is stored, not what names it.

**Provider**:
What produces the values of one or more Data Keys.
It belongs to the Bot, not to a DecisionMaker: it is built once per Bot however many DecisionMakers read its keys, and configured from the Bot's profile settings.
A **Bot-level** Provider serves what its Bot found and checked at start (the game window's handle, the map, the screen readers): the Bot builds it in `child_init`, and assembly never does.
_Avoid_: Mixin - Providers replace the mixins' data role.

**Assembly**:
What `Bot.start` does before the start barrier (`Bot.assemble`): it resolves the DecisionMakers' declarations, builds and sets up the Providers they read, each after those it needs, then builds and sets up the DecisionMakers and hands them to the Supervisor.
A Bot wired wrong is refused here, with `StartupRefused` naming the missing or conflicting piece, before any bot starts.

**Claim**:
A scoped, exclusive right to steer a steerable Data Key: while it is held, the key serves the claimant's value source instead of its Provider's own.
A second Claim on a held key is refused at once, naming the holder.
What is claimed is a value source, not a value, so the key keeps refreshing on its own threshold while claimed.
Like a Pause, it is released when its block exits, by any route, and the key then serves its Provider's own value again.
`DESTINATION`, where the rotation heads, is the first steerable key.
Whatever idles the character claims `DESTINATION` at its spot and never pauses the Pilot, so the character still hits what comes into reach: the mob-spawn failsafe's wander, and `AreaWatch`'s stand-by, which holds its Claim until the user's `RESUME`.
_Avoid_: Override, lock, reconfigure - `reconfigure_attribute` was the unscoped legacy a Claim replaced (#444).

**Signal**:
A typed announcement, within one Bot, that something happened.
A DecisionMaker or a Provider announces it, and the DecisionMakers that await it wake on it instead of polling.
A Bot whose DecisionMaker awaits a Signal that nothing in it announces is refused at assembly.
_Avoid_: Event - a Telemetry Record has an Event Type; a Signal is not recorded.

**Observation**:
One look at the client, made from one frame (`maple/decision_makers/perception.py`): the frame and when it was captured, the Camera, the play area above the chat, the minimap read on it, the character's fused virtual position and its box on screen, whether it is on a rope or airborne, and the mobs on it, on screen and in virtual px.
It is immutable, and made off the event loop by one function (`perceive`), which runs each detection model once per frame; the Bot's perception makes the next one as soon as the last is published, and announces it (`OBSERVATION_READY`).
`OBSERVATION` serves the latest one, and `FRAME`, `POSITION` and `ON_SCREEN_POSITION` are served from it, so every DecisionMaker sees the same moment and nothing else runs a model.
A position read that failed is carried in it, not acted on: reading `POSITION` hands it to the minimap's recovery.
_Avoid_: Snapshot - the codebase already uses "snapshot" for a copy of bot data (see **Golden**); frame - the Observation's frame is the pixels it was made from.

**Turn Gate**:
One decision at a time on the client, for one DecisionMaker (`TurnGate`): a decision enters it before it sends an Action, and the Action's callback leaves it from Main Process once the Action is done.
It wraps a Manager Lock, because that release runs in another process.
The Pilot's Atomic moves and casts take the same one, so a cast never starts while an Atomic move is in flight, nor one move while a cast is; its hold does not, since a newer request supersedes the hold rather than waiting on it.
_Avoid_: Lock - the lock is what it is built on; Delivery Gate - movement recovery's precondition, unrelated.

**Pilot**:
The one DecisionMaker that moves the character and hits mobs (`maple/decision_makers/pilot.py`): it makes one decision per Observation, from the Target its Destination source decides.
An Atomic move or a cast in flight is waited on; a held client gets nothing; an Attack this Observation offers, off a rope and on the ground, is cast at once, cutting its own hold; at the spot, no key is wanted; otherwise it follows the last plan, and plans again, in a worker thread, only for a Replan reason.
A walk is sent as Desired Keys (`Pilot(<ign>) hold`), renewed by every decision under a lease; an Atomic move is sent as an Input Sequence (`Pilot(<ign>)`); a cast is `Pilot(<ign>) cast`, whose facing tap presses nothing when the character already faces its side.
A profile with no `attacks` gives a Pilot that moves and never casts.
It feeds Movement recovery once per Observation, and the Reaction Ladder's rungs reach it.
_Avoid_: Rotation - the DecisionMaker it replaced, which sent each Path as one script and re-planned on every cycle; the profile's `rotation` names a Destination source. MobsHitting - the DecisionMaker that cast beside it, folded into it (#710).

**Atomic move**:
A move the Pilot cannot steer once it has started (a jump, drop, fall, climb, teleport or portal), sent at its take-off as one Input Sequence compiled at dispatch and never cut by the Pilot, a cast included: an Attack waits for its callback.
A walk is not one: it is Desired Keys, renewed each Observation.
_Avoid_: Script, macro - an Input Sequence is what carries it.

**Replan reason**:
Why the Pilot planned a new Path: `target` (its Destination source decided another Target), `off_path` (more than 32 px off the walk it is on, or on another Platform), `move_ended` (an Atomic move's Action is done), `cast_ended` (its cast's Action is done), `resumed` (its client was held by another Action, or it was paused), or `recovery` (a Reflex or Abandon rung).
Recorded in `pilot.replanned`; nothing else re-plans, so a re-scored Target that is the same one is no replan.
_Avoid_: Refresh - `PATH` no longer refreshes on a threshold.

## Movement compilation

**Path**:
The moves leading from the character's Virtual position to its target, as the
Foothold graph plans them on the map's own Platforms and ropes: each a walk,
climb, jump, drop, fall, teleport or portal, with an exact take-off and landing
in virtual coordinates. No longer a chain of minimap grid cells: the grid and
the hand-made map files it was built from are retired (#399).
_Avoid_: Route — "route cycle" already means the repeating decide-and-move loop,
not the moves themselves.

**Movement Plan**:
The Path expressed as game-level intent — a sequence of typed movements with
lengths in virtual px, and a duration where the move sets its own (a jump's
flight), e.g. walk right 80, jump left 69 for 0.555 s. The last layer that still speaks in
terms of what the character does rather than which keys are sent.
_Avoid_: Movements, movement list.

**Input Sequence**:
A Movement Plan compiled down to a keystroke script: the ordered keys, events
and delays that will be handed to `SendInput`, plus the keys declared for forced
release. Deterministic given a map, a start, an end, and the keys held
going in.
_Avoid_: Action, structure, input structure — "Action" is a different thing
(below), and `structure` is the local variable name, not the concept.

**Action**:
The request a DecisionMaker sends to Main Process asking it to execute something
in a game client, carrying the priority and cancellation rules Main Process
arbitrates by. A movement Action carries the Movement Plan plus the inputs
needed to compile it, never a compiled Input Sequence — compilation happens at
dispatch, inside the focus lock (ADR 0002).
_Avoid_: Using "action" for the Input Sequence itself — the two were conflated
by a `data.action` attribute that held an Input Sequence, now gone from the live
path.

**Step**:
One position in an Input Sequence: the key or keys sent simultaneously at that
position, their events, and the delay waited afterwards. Keys sent together in
one Step reach the game as a single batch. The batch may be empty, in which case
the Step sends nothing and only its delay elapses — how an Input Sequence
expresses time passing while a key stays held.
_Avoid_: Keystroke, frame — a Step may carry several keys, may carry none, may be
a release, and has no fixed duration.

**Hold**:
The span during which one key stays down — from the Step that presses it to the
Step that releases it, measured in elapsed seconds. Not readable from any single
Step; it is derived by walking the Input Sequence.
_Avoid_: Press, interval, hold window.

**Delivered Prefix**:
The portion of an Input Sequence the game actually received, plus whatever the
forced releases fired afterwards. Diverges from the Input Sequence whenever
compilation truncated it at a duration limit or a higher-priority Action
cancelled it mid-flight.
_Avoid_: Sent inputs, partial sequence.

**Held-Keys Ledger**:
The authoritative per-client record of the keys the bot has pressed and not
yet released — owned by the sole process that sends input, updated as each
Step is delivered, and reconciled against the physical keyboard state at
session start and at every client focus switch. It is the "keys held going
in" that live compilation reads. At most one client's entry is non-empty:
the currently focused one.
_Avoid_: held-keys state, keys sent — the historical set of every key ever
sent answers a different question than what is down right now.

**Desired Keys**:
The set of keys that should be down now at a client, as a DecisionMaker asks for
them: a walk as keys held, rather than a script that presses them. Main Process
keeps them down with a **hold** (`hold_keys`), an Action that reads the
Held-Keys Ledger and sends only the differences, repeats the key owning
typematic, and takes the focus lock per Step. A newer request with the same
identifier supersedes the running hold instead of cancelling it; a lease
releases the keys when no request renews it. Direction keys only, one per axis.
_Avoid_: Held keys — that is what the ledger records, which Desired Keys are
compared against; "hold" alone for the set — a hold is the Action, and a
**Hold** (above) is one key's span down.

**Typematic ownership**:
The entitlement, held by at most one key at a time, to be the one Windows repeats
while it stays down. A keydown claims it, a later keydown takes it away, and any
keyup ends repetition outright rather than handing it back to a key still held.
Carried across route-cycle boundaries beside the Held-Keys Ledger, because a set
of held keys does not say which of them may legally repeat.
_Avoid_: Auto-repeat, key repeat — those name the repeating itself, not which key
is entitled to it.

## Movement checking

**Invariant**:
A property of an Input Sequence, or of a pair of them, that must always hold —
decidable offline with no measured constant. A violation is a defect, and it
gates the movement lab suite.
_Avoid_: Rule, assertion, constraint.

**Expectation**:
A property that holds only within a tolerance, or only against constants that
must be measured from the live game. A violation is reported for review rather
than failing the suite.
_Avoid_: Soft invariant, warning, heuristic.

**Continuation**:
The handoff where one Input Sequence reached its end and the next was compiled
afterwards from the resulting position, inheriting whatever keys were left down.
The normal route-cycle boundary; carrying a direction key across it is
deliberate, and avoids a stop-start stutter. A hold superseded by a newer
request is one too, with no boundary at all: the keys in both Desired Keys stay
down, and nothing is sent for them.
_Avoid_: Chaining, follow-on.

**Preemption**:
The handoff where a higher-priority Action cancelled an Input Sequence or a
hold mid-flight, ending its Delivered Prefix at an arbitrary Step; every
direction key is then released (D2). Usually from a different DecisionMaker,
though not always: the Pilot's own Atomic move or cast cutting its own hold is
one.
A route cycle never preempts itself with another walk: a newer walk supersedes
the hold instead.
_Avoid_: Interrupt, cancellation — "cancellation" is the mechanism, Preemption
is the handoff it produces.

**Movement lab**:
The offline suite that compiles a fixed corpus of Movement Plans and checks the
Invariants and Expectations against them, with no game client involved. Green
means the Invariants hold, not that the bot works.
_Avoid_: Movement tests, movement framework — "framework" is the whole effort,
the lab is only its offline half.

**Fixture map**:
A small synthetic map (game data's `MapData`, written in code, never a
hand-written map file) for the lab, built to force one movement type rather than
to describe a real place. Distinguished
from the real maps of the game data store the bot actually runs on, which the
lab also uses but which cover only whatever movements they happen to contain.
_Avoid_: Test map, fake map — the real maps in the corpus are test maps too.

**Corpus**:
The maps the lab compiles against (each a `WorldMap`), plus the frozen sample of
start-and-end pairs per map. Fixed and checked in, so a failure is reproducible from a test id alone.
_Avoid_: Test data, dataset.

**Golden**:
The recorded compilation of one curated Movement Plan, checked in and compared
against on every run: the Holds it produces, then its Steps run-length collapsed.
Times are quantized, so a Golden pins structure and cadence and says nothing
about the per-Step jitter.
_Avoid_: Snapshot — the codebase already uses "snapshot" for a copy of bot data.

**Provenance**:
The record, carried alongside an Input Sequence, of which Movement Plan component
produced each Step. Not derivable from the Steps themselves; the compiler is the
only layer that knows the boundaries.
_Avoid_: Origin, source, mapping.

## Movement calibration

**Trial**:
One closed-loop movement run under the real Session machinery — a start, a
target, a tolerance, and a time budget — recorded cycle-by-cycle for offline
analysis. The unit of movement calibration: judged on arrival reliability
first and time-to-arrival second, with oscillation and stuck events counted
as defects rather than averaged away.
_Avoid_: Run, experiment, test — a Session run, a measured experiment, and a
lab test are each different things here.

**Calibration constant**:
A value the movement system consumes that only the live game can settle: walk,
jump, climb or teleport, set in the profile's `calibration:` mapping and applied
on top of the character's speed and jump multipliers. Starts at 1.0 on the
game-file physics derivations and is adjusted only when Trials demonstrate a
systematic bias — and then as a multiplier on the derivation, never as an
absolute distance. Good enough for the loop to converge is the bar; exact is
not a goal.
_Avoid_: Physics constant — those are the fixed game-file source values a
calibration constant starts from.

**Knob**:
A controller parameter a Trial batch may override to sweep its effect — the
decision-loop interval, the Action duration cap, the narrow-platform and
edge-departure thresholds (in virtual px). Choosing new defaults from the measured curves is
calibration; redesigning the controller is a different effort.
_Avoid_: Setting, parameter — too generic to name the swept things.

**Trial schedule**:
The checked-in definition of one calibration experiment: a map (by its game name
or id), and the batches of Trials to walk in order, with positions and tolerances
in virtual px. Nested Schedule -> Batch -> Trial because a **Knob**
override is per batch, so a sweep is several batches over the same Trial list in
one reviewable file. Lives under `configs/trials/`; it is shared project data,
not per-user config.
_Avoid_: Campaign, suite, plan — a campaign is a sitting at the client, and
Movement Plan is already taken.

**Trial record**:
What a run of a Trial schedule leaves behind: per-machine JSONL, one line per
decision cycle, one per position sample read while an Action is in flight, and
one per Trial outcome, under the gitignored `trial_records/`.
An experiment artifact, **not** Session telemetry — `telemetry.jsonl` describes a
Session and the logging map owns it. The two are joined on the Correlation ID a
cycle carries, never merged.
_Avoid_: Log, trace, telemetry — each names something the engine already owns.

## Movement attempts

**Precision movement**:
A Movement Plan transition whose success depends on the character being inside
a tight positional window when the gesture fires — jumping onto a rope, landing
on a narrow platform, jumping or teleporting from a platform's edge, entering a
portal, grabbing a ladder from a walk. A property of the transition (the
component, its upcoming component, and landing/departure flags), never of a
movement type alone: the same jump is precision onto a narrow perch and not
across open ground. The closed list of rows, with tiers and budgets, is the
precision-movement taxonomy (`docs/planning/`), cited by row id.
_Avoid_: Precise movement, tricky movement — the taxonomy's rows are the closed
list, not an impression.

**Attempt**:
One delivered gesture aimed at a single precision movement — one jump toward
the rope, one up-press at the portal — however many route cycles and
Correlation IDs it spanned. Reconstructed offline by the analyzer from position
history and telemetry, never delimited live. Consecutive Attempts at one
transition may be separated by unrelated recovery movement (the climb back
after a fall), so delimitation is "next gesture at the same transition", never
"next cycle".
_Avoid_: Try, retry — an Attempt includes the first try. Also avoid equating an
Attempt with a Correlation ID, whose span is one `_decide()` call.

**Attempt budget**:
The per-tier bound on how many Attempts one instance of a precision movement
may consume before that instance is judged failed — pass within the budget,
fail beyond it. An efficiency target and a humanization target at once:
repeated misses look bot-like, so a budget overrun is itself the signature
worth flagging. An Expectation reported by the offline analyzer, never a live
trigger — live reaction to the same symptoms belongs to Movement recovery.
_Avoid_: Retry limit, max attempts — the budget judges an instance offline; it
does not stop the bot mid-route.

## Movement recovery

**Stuck**:
The umbrella for the live symptoms of a Pilot that has stopped
converging on its target — the failure family re-planning cannot fix, detected
symptom by symptom rather than diagnosed by cause. The symptoms are Stall,
Stagnation, Plan Churn, Target Timeout, and Starvation; each has its own
detector, and all feed one Reaction Ladder.
_Avoid_: Failsafe — that names the retired catch-all sentinel mechanism this
vocabulary replaces.

**Delivery Gate**:
The precondition behind which every Stuck detector accumulates: the Pilot was
in control of the character during the window being judged. Time spent casting
(the Pilot's own casts report no delivery),
preempted, held, or waiting on arbitration counts toward no Stuck threshold — a
character that is not trying to move cannot be stuck. Control is read off
delivery — a hold's reports with a key held, and an Atomic move's Steps
actually sent to the game — with two exceptions: standing at the Target is
handed over, never judged; and a Pilot that could produce no Movement Plan at
all delivers nothing and is
nonetheless entirely on its own time, so the gate opens for it. That is the case
Starvation does not cover and the retired sentinels did.
_Avoid_: Attempt gate — an Attempt is the analyzer's offline unit, and this
gate is live.

**Stall**:
The Stuck symptom where movement was delivered yet displacement stayed within
detection jitter over the window. The fast special case of Stagnation: walls,
latched keys, a missed rope grab landing back on the same spot.
_Avoid_: Static position, not moving — raw coordinate equality is exactly the
detection this term replaces, defeated by knockback jitter.

**Stagnation**:
The Stuck symptom where the character moves but the remaining Path time stops
shrinking over the window (time on the Foothold graph's moves; a Path has no
nodes to count). Measured on the freshly recomputed Path, never on
distance-to-target, so a legitimate detour away from the target is not
Stagnation by construction.
_Avoid_: No-progress — two words, and "progress" invites the distance-to-target
reading this term exists to rule out.

**Plan Churn**:
The Stuck symptom where the same quantized start and Movement Plan keep being
re-planned for one target (the ring holds the last 12 replans, never the
decisions that followed a plan) without the remaining Path shrinking — the live
signature of oscillation and of feasibility errors that re-planning amplifies
instead of fixing.
_Avoid_: Oscillation — that is the Trial record's offline defect counter; Plan
Churn is the live detector whose firings the counter should corroborate.

**Target Timeout**:
The Stuck symptom where one target has not been reached within a budget derived
from its initial Path's time, regardless of apparent motion. The backstop that
holds even when every finer detector is blind.
_Avoid_: Unreachable — reachability is the Foothold graph's property; this is
a live budget expiring.

**Starvation**:
The Stuck symptom where the Pilot keeps asking for movement but no hold key or
movement Step is delivered at all over the window — the loop starved by arbitration, not
blocked by terrain. Observed and reported only; it triggers no in-game
reaction, because nothing about the map is wrong.
_Avoid_: Deadlock, lock contention — those are causes; Starvation names the
observable symptom whatever the cause.

**Unsure position**:
A Pilot that has held for a whole window because it can't place the
character: its position read `UNSURE` (the minimap gives no position) or not
read at all. Not a Stuck symptom: holding is the loop doing its job, and every
Stuck clock is frozen while it holds. Reported once per episode, with an alert, and never
reacted to in-game, since moving a character nobody placed would be a guess.
_Avoid_: Blind — the bot can see; it can't tell where it is.

**Reaction Ladder**:
The single per-target escalation every Stuck symptom advances: Reflex (release
held keys, random jump), then Abandon (drop the target and alert), then
Escalate (pause the bot and alert, awaiting human resume). One ladder per
target — cascading symptoms of one incident advance it once — and real progress
resets it entirely.
_Avoid_: Failsafe response, escalation policy — the ladder is the mechanism's
name, its rungs are Reflex, Abandon, Escalate.

## Game data

**Build**:
One version of the installed client's files, identified by its build id: a
short SHA-256 over every archive and pack's path, size and contents. The same
bytes are the same Build wherever they are installed. A patch makes a new one.
_Avoid_: Version, client version: the archives carry a version number, which
says nothing about their contents.

**Extraction**:
One Build's extracted data in the store: its manifest, its raw layer (every
image's tree, losslessly) and its Catalogue, plus the images they name. The
store keeps the two latest, and re-extracting a kept Build makes it the latest
again rather than creating another.
_Avoid_: Snapshot: the codebase already uses "snapshot" for a copy of bot data
(see **Golden**). Dump, export.

**Catalogue**:
The typed layer built from one Extraction's raw layer: tables of maps, mobs,
skills and actions, and the query API over them. It's rebuilt from the raw
layer, never from the client, so changing it needs no client.
_Avoid_: Database, game DB: the raw layer is a database too.

**Minimap coordinates**:
Pixels on the map's own minimap canvas (`miniMap/canvas` in its map image),
from the canvas's top-left. On MSCW the minimap's map area is only a window on
that canvas: centred when the canvas is narrower, scrolling with the character
when it is taller. So a position is read by locating the canvas in the map
area, which needs the map's id (the profile's `map`, or the map `auto`
identified); without one no position is read. The character's minimap position
is where the origin of its marker, `Map/MapHelper.img/minimap/user`, is drawn.
It is converted to virtual coordinates (`canvas × 16 − centre`, plus the feet
correction) for the coarse Virtual position; nothing plans in this unit.
_Avoid_: Minimap pixels from the map area's corner (they move as it scrolls),
from the frame's corner, or from the screen.

**Virtual coordinates**:
The map's own coordinate system, the one its footholds, ropes, portals, spawns
and layers are stored in, and in which a map is rendered with its VR bounds'
top-left at pixel (0, 0). Distinct from screen coordinates, which move with the
camera, and from minimap coordinates, which are scaled. The unit of
navigation: positions, footholds, Paths and Movement Plan lengths are in
virtual px (ADR 0004).
_Avoid_: Map coordinates, world coordinates. `WorldMap` names the map model,
not a unit.

## Navigation

**Virtual position**:
Where our character's feet are, in virtual coordinates, read every cycle as a
`Reading[VirtualPosition]` (`POSITION`). Fused from two reads: the
play area for precision (the Camera plus the feet found on screen) and the
minimap as the check and the fallback. A position from the minimap alone is
flagged coarse: that is the position whenever the play area doesn't place our
character, its reads disagreeing with the minimap's included, with why in the
reading's detail (#529). One the minimap can't place is `UNSURE`, never a
plausible number.
_Avoid_: Minimap position (that is one of its two reads), world position.

**Camera**:
The virtual coordinate of the play area's top-left: where on the map the client
is looking. Read by matching the play area against the map's static render;
adding it to the feet found on screen gives their Virtual position.
_Avoid_: Viewport, scroll — the client scrolls the minimap too.

**Front art**:
The tiles and objects a map draws over a character: those of every layer above
the layer it is drawn on (its foothold's, or its rope's `page`). They hide its
name tag too, as the ladder's top does at the top of Ellinia; the Virtual
position then matches what of the tag they leave seen (`FrontArt`, #517).
_Avoid_: Foreground — a background marked `front` is something else, drawn over
everything.

**Platform**:
A maximal chain of non-vertical footholds joined by their `prev`/`next`, from
the map's game files, in virtual px. What the character stands and walks on;
rotation picks its targets on Platforms. A vertical foothold is a wall, never
part of one.
_Avoid_: Feature, floor — a feature was a hand-drawn region of the retired map
files.

**Foothold graph**:
The map's Platforms, ropes, ladders and portals as a graph: nodes are platform
ends, rope ends and attachments, and portals; edges are moves with a time cost
(walk, climb, drop, fall, jump, teleport, portal), a drop or jump that works
from a stretch of platform stored as an x-range. A query inserts the start and
the goal and runs A*; its answer is a Path. Built per map and per speed and
jump stats, off the decision loop.
_Avoid_: Grid, minimap grid — the grid it replaced, one node per minimap
pixel, is retired.

**Hunting Area**:
A rectangle of a map, in whole virtual px with its edges inside it, that the
`hunting_area` rotation keeps every destination in. What it holds is
stretches: the parts of the map's Platforms inside it, the part inside for a
Platform that crosses its side, and each part whose height is inside for a
sloped one. Drawn by the maintainer at Session launch, or saved by name in its
map's file, `configs/hunting_areas/<map id>.json`. Only destinations are kept
inside it: Paths are planned on the whole map, so an area is drawn with its
stretches joining inside.
_Avoid_: Zone, spot, region, feature — a feature was a hand-drawn region of the
retired map files.

**Destination source**:
What a rotation is: the targeting policy, the one class that says where the
character goes, named by the profile's `rotation` (`random`, `smart`,
`hunting_area`) and served by the Destination Provider. From each Observation
it decides a Target, and a different one on Movement recovery's Abandon; it
says which points are inside its fence. A new rotation (a higher-level
character, other skills) is a new source with its own settings, never a new
DecisionMaker. Every source is travelled by the same Pilot: rotations
differ in where to go, never in how. It captures and detects nothing.
_Avoid_: Rotation, rotation mode — the Pilot is the one DecisionMaker that
moves the character to a source's Targets.

**Target**:
What a Destination source decides from an Observation: the point the character
goes to; why (`mobs`, `look_around`, `abandon`, `crowded_out`, or `claimed`
while a Claim holds `DESTINATION` and serves its point); the mobs it aims at;
and the facing to arrive with. `DESTINATION` serves its point. The
`hunting_area` source scores standing spots by the mobs this character's
Attacks reach from them per second of travel, re-scores them on every
Observation, and switches to another only past a margin.
_Avoid_: Destination, for the decision — `DESTINATION` is the Data Key that
serves a Target's point; Target Timeout's target is a Movement Plan's, not
this.

**Settled**:
Another player has stayed in the Hunting Area. It starts when the samples that
saw at least one other player's minimap marker inside the rectangle add up to
`SETTLE_PRESENCE` seconds of the last `SETTLE_WINDOW`, and ends when no sample
has seen one inside for `LEAVE_AFTER` seconds; an `UNSURE` read is no sample.
Counted per area, not per player: a marker has no identity, so two players
passing one after the other read as one who stayed. Once settled, the
maintainer is alerted on Discord and the character keeps away from the other
players' mobs, never withholding a cast.
_Avoid_: Camping, occupied, taken — a player passing through is not settled.

## Attacks

How the character hits mobs (ADR 0005). A skill's numbers come from the client's
files, and which skills attack is the profile's.

**Attack**:
A skill in the profile's `attacks`, with its `min_mobs`: how many mobs must be in
its Reach for it to be cast. The list is ordered, and the first Attack that would
fire is cast; the Hunting Area rotation scores a spot by the mobs the earliest
one that would fire there reaches. A one-sided Attack faces the closest mob or the larger group,
as the profile's `facing` says.
_Avoid_: Training skill, main skill (both were the one skill the retired
`training_skill` named), mob threshold (the retired `mob_count_threshold`).

**Reach**:
The box an Attack hits, around the character's feet, in virtual px, as the
client stores it: facing left, `x` to the right and `y` down, mirrored when the
character faces right. A mob is in Reach when its detection box overlaps the box
by at least one client pixel on each axis, whether the boxes are in client or
virtual px. A Reach is two-sided when it is symmetric about the character, and
one-sided otherwise.
_Avoid_: Range, attack range - `range` is a client field of some skills that is
not the Reach, and nobody measures a Reach on screen.

**Weapon-based attack**:
An Attack that has no box and no action of its own (Power Strike, Slash Blast),
so it plays one of the held weapon's swings, drawn at random per cast. Its Reach
is what every one of those swings reaches, the overlap of their boxes, and its
cast time is the longest of them, at the weapon's speed. The weapon is read in
game at Session launch.
_Avoid_: Normal attack, basic attack - those name the swing itself, which no
profile lists.

## Chat replies

**Conversation**:
The session's chat, every line read in order as an **Entry**, with which lines
are the character's own and which are left to answer. Lines it doesn't answer
stay in it as context. Megaphone, system, notice and `unknown` lines are not
in it.
_Avoid_: History, transcript: the transcript is what a request to the model is
given, the last part of the Conversation rendered as text.

**Address**:
What a chat line asks of the character: `MUST` be answered, `GM` (a GM's line,
answered carefully), `JUDGE` (the model judges whether it was meant for us),
or `IGNORE`.
_Avoid_: Mention: a whisper names no one, and is addressed all the same.

**Notice**:
A line the client writes to the character in light red, such as `Could not find
<name>.` under a whisper to someone offline, or a game event. No one's words:
never `general`, never in the **Conversation**, never answered.
_Avoid_: System line: `system` is the yellow and light-blue kind.

**Burst**:
Everything one player said on one channel that is left to answer. One reply
answers a Burst, and its Address is the strongest of its Entries'.
_Avoid_: Thread, message group.

**Read delay**:
The human moment before a reply is sent: 2 s plus 60 ms per character, jittered
by 30 %, capped at 8 s, counted from when the line appeared. The model's
latency is spent inside it; training goes on until it ends.
_Avoid_: Typing delay: typing comes after it, at a human pace (`TypingPace`).

**Takeover**:
The maintainer answering for the character: `REPLIES OFF`, or a Discord
`WRITE`, which implies it. Lines keep being read and posted to Discord, and
are never answered, not even once `REPLIES ON` hands the replies back.
_Avoid_: Pause: `PAUSE` stops every DecisionMaker, replies or not.
