# Engine architecture

Orientation for working inside `botting/`. Read this before exploring the
package — it answers "what runs where" without the tool calls.

Diagrams of everything below live in [docs/ARCHITECTURE.md](../ARCHITECTURE.md);
they add nothing this file doesn't state, so don't open them to answer a
question. The rules that a change can *violate* are in
[botting/AGENTS.md](../../botting/AGENTS.md) and the two ADRs.

## Four kinds of process

- **Main Process** — one asyncio loop. Owns the `asyncio.PriorityQueue`, the
  `AsyncTaskManager`, one listener task per Engine, the Discord listener, the
  proxy listener, the stop-file watch (`botting/stop_file.py`), a
  `QueueListener` thread for logs, the Held-Keys Ledger, and every keystroke
  that reaches a client.
- **Engine Process** — one per bot group, spawned by `SessionManager.launch()`.
  Runs `asyncio.run()` over its Bots. Each Bot owns a `BotData`, the
  Providers of the Data Keys its DecisionMakers read, a set of
  `DecisionMaker`s and a `Supervisor`, which runs every DecisionMaker's
  decision loops as asyncio tasks in the Engine's event loop, beside the
  Providers' own tasks (perception's, below). No thread is involved in
  pausing (ADR 0004).
- **Peripherals Process** — one. Screen recorder, Discord I/O (user → main),
  Discord relay (main → user), as three tasks in one loop.
- **Manager Process** — `multiprocessing.Manager()`. Holds the `metadata`
  DictProxy, the logging queue, and every cross-process Condition, Lock and
  Barrier.

Transport facts that constrain code:

- Each Engine has **one** duplex `Pipe`, shared by every Bot in it. A
  `DecisionMaker` writes to it through `self.pipe`, never directly — use
  `send()`.
- Pipe reads block. Both ends poll via `asyncio.to_thread(pipe.poll)`. Don't
  add a blocking read to an event loop.
- Engines **read** the game clients: one Desktop Duplication capture per
  process (`botting.screen`), which each Bot's perception takes its frames
  from. Main Process **writes** to them. An Engine that tries to send input
  raises.

## Perception

How a frame becomes what every DecisionMaker reads (#706). The engine side is
generic; the Observation and `perceive` are `maple`'s
(`maple/decision_makers/perception.py`, `providers/perception.py`).

- **A Provider can run a task.** A Provider that defines `run()` has it run by
  `Bot.start`, in one `TaskGroup` with the Supervisor, from the start barrier
  until the Bot stops. Perception's is the only one.
- **A Data Key can be derived from another.** `register(KEY, update,
  follows=OTHER)`: each new value of `OTHER` makes `KEY` stale, so its next
  read updates it, and `refresh(KEY)` refreshes `OTHER` first. `FRAME`,
  `ON_SCREEN_POSITION`, `POSITION` and the minimap's keys follow
  `OBSERVATION`.
- **One worker thread makes every Observation.** `PerceptionProvider` owns a
  one-thread executor. In it, a pass captures a frame and calls `perceive`,
  which reads the minimap and the position, runs each detection model once
  (at the lowest threshold its callers use), and returns an immutable
  Observation. The position fusion, the on-screen continuity and
  `PositionReader`'s timers are touched only there. The worker writes nothing
  to `BotData` and sends nothing.
- **The task publishes on the loop.** It awaits the worker's pass, stores the
  Observation in `OBSERVATION`, announces `OBSERVATION_READY`, and asks for the
  next pass at once. A frame that repeats the last one (an unchanged screen)
  is looked at again only after 0.25 s. Reading any perception key runs no
  model and captures nothing.
- **Our box is kept for its fallback.** Each Observation's box is stored in
  `ON_SCREEN_POSITION` as it is published, so `peek(ON_SCREEN_POSITION)` is
  the last box found, which the Pilot's hitting and the smart source fall back on.
- **A Pause does not stop it.** The task runs beside the Supervisor, so a
  paused Bot keeps capturing and running the models.
- **A refresh waits for a new frame.** `refresh(OBSERVATION)`, or of a key
  that follows it (`refresh(FRAME)` after a DecisionMaker's own keypress),
  queues a pass on the same worker and blocks the loop until it is done, as
  a refresh of the frame always has. A pass the task finishes after it, with
  an older frame, is dropped. A decision loop doesn't refresh: it reads the
  latest Observation, or awaits `fresh_observation` for one captured after
  the call, without blocking the loop (#721).
- **A failed position read is only carried.** `perceive` puts why it failed in
  the Observation (`position_failure`). Reading `POSITION` raises it on the
  loop, into `MinimapRecovery`, as a failed read always has.
- **One inference at a time.** `run_detection_model` holds a class-wide lock
  over its cache, the model call and its `detection.pass` emit; `FrameSource`
  holds one over its capture.
- **Its rate is recorded.** `perception.rate`, once a second: how many
  Observations, the gaps between them, the pass time, the age at publish and
  how many had a mob.

## The action path

The hot loop, in order. Steps 1–2 run in an Engine, 3–8 in Main Process.

1. `DecisionMaker._decide()` runs one cycle, in a decision loop the Bot's
   Supervisor runs, after `pace()` (the Pilot's waits for the next
   Observation). The base class mints a fresh Correlation ID per cycle;
   subclasses never assign it.
2. `DecisionMaker.send(request)` stamps that id onto the `ActionRequest` and
   writes it to the pipe. Stamping happens at send, not at construction,
   because some requests are built once and re-sent many times.
3. `Engine.listener` (a task in Main) receives it and `await queue.put(...)`.
4. `asyncio.PriorityQueue` — one for the whole Session, highest priority first.
5. `AsyncTaskManager` disposes of it: on a duplicate identifier, update a
   running hold in place (a superseding request, below; nothing more happens
   to it), else cancel-or-raise; then the priority gate (schedule / requeue
   after 1s / drop and fire callbacks), then cancel the tasks the request
   names, then `asyncio.create_task(request.procedure(...))`.
6. The procedure runs in Main. For movement that is `compile_and_send`, or
   `hold_keys` for a walk held as Desired Keys.
7. Inside the focus lock: read the Held-Keys Ledger for this handle → compile
   the Movement Plan into an Input Sequence → stream the Steps, recording each
   one to the ledger as it lands.
8. `SendInput` reaches the foreground window.

Consequences worth knowing before you touch any of it:

- An `ActionRequest` carries a Movement Plan plus compile inputs, **never** a
  compiled Input Sequence. Compiling before the focus lock reopens the race
  ADR 0002 closes.
- Because Steps are recorded after they land, the ledger describes the
  Delivered Prefix, not the Input Sequence, whenever a cancel truncates one.
- Cancellation inside `focused_inputs` releases held direction keys. Don't
  reintroduce per-Action cancel callbacks for this.

**Holds.** A walk can also be the **Desired Keys**: a set of direction keys
that should be down now, kept down by a hold (`hold_keys`, ADR 0002's
amendment) instead of a compiled script.

- Each reconcile reads the ledger and sends only the differences, in one Step;
  a set that agrees with the ledger sends nothing. Between reconciles the
  hold repeats the key owning typematic, at a compiled walk's cadence.
- The focus lock is taken **per Step**, not for the hold's life, so another
  Action runs between two Steps. A focus switch releases the hold's keys, and
  its next Step brings its window back and presses them again.
- A request sent with `supersedes_itself` and the hold's identifier reaches
  the running hold through `Updates` (its desired keys and lease) instead of
  cancelling it: no Step for keys in both sets, no `action.*` record.
- When the lease runs out, the keys go up (key cause `lease`) and the hold
  ends. A cancellation releases every direction key (D2); `release_all` and
  Discord `PAUSE` end the client's holds first (`end_holds`).
- On every reconcile it calls its request's `result_callbacks` with a
  `HoldReport`: the direction keys held since the last one, and for how long.

**Who moves and hits.** The Pilot (`maple/decision_makers/pilot.py`) is the
one DecisionMaker that moves the character and hits mobs, with one decision
per Observation.
A walk is a hold, `Pilot(<ign>) hold`, renewed by each decision with a lease
of 3 times the p90 of the last 20 Observation gaps (0.3–1.5 s). An Atomic
move is `compile_and_send` at its take-off, `Pilot(<ign>)` through its Turn
Gate, and it cancels the Pilot's own hold first. A cast is `Pilot(<ign>) cast`
(`hitting.send_cast`, priority `HITTING`), sent on the first Observation that
offers an Attack, before any planning, through the same Turn Gate, so it waits
for an Atomic move in flight and cuts only the hold; its facing tap reads the
ledger's facing at dispatch and presses nothing when it already matches.
It plans in a worker thread, never on the loop, and only for a Replan reason
(`CONTEXT.md`). It waits on its own move or cast in flight first; then, while
the client state shows a higher priority than its moves', it sends nothing, so
a rival's Action is never superseded by its hold; whatever cancels the Pilot
names all its Actions (`action_names`). `TrialRunner` and the movement
playground still send whole Movement Plans as scripts.

**The client state** is the way back, Main → Engine
(`botting/core/client_state.py`): per client, a `metadata` entry
`client_state/<ign>` with the highest priority among the Actions running for
it and its facing (the last `left`/`right` keydown delivered, kept by the
ledger). Main writes it only when it changes; an Engine reads it with
`read_client_state`.

## The control plane

A Discord message is parsed once, in Main, by `BaseParser.parse_message()`, and
then goes one of two ways:

- **An `ActionRequest`** → the priority queue, joining the action path.
- **A command string** (`PAUSE --ign X`) → broadcast to every Engine pipe →
  `_poll_for_updates` matches on ign → `getattr(bot, action)()`.

`PAUSE` reaches `Bot.pause()`, which takes a Pause held by the user on every
DecisionMaker (the Supervisor cancels their loops) and sends a high-priority
`ActionRequest` back to Main to end the client's holds and release the
movement keys. `RESUME` reaches
`Bot.resume()`, which releases every user-held Pause, those a DecisionMaker
took with `pause_for_user` included
(`ChatReplies` stops training on a GM's line until RESUME); a DecisionMaker
whose last Pause goes runs `on_start()` and restarts. Nothing finds a task by
its name.

That is the shape to copy when an Engine needs something done to a client:
change what runs locally, then send a high-priority `ActionRequest` back to
Main to do the part that requires input.

## Pauses

A DecisionMaker pauses another of its own Bot with
`async with self.pause(Other, reason=...)`, naming `Other` in its `pauses`
declaration. The Supervisor cancels a DecisionMaker's loops when it goes from
no Pause to one, and restarts them when the last is released; Pauses stack,
cover their exact class only, and are released however the block exits. By
default a Pause sends nothing to Main Process; `cancel_actions=True` sends one
request cancelling the paused DecisionMakers' Actions by `action_name`. A
Pause never reaches another Bot or another Engine. ADR 0004 has the rules.

## Logging and telemetry

- Child processes log through a `QueueHandler` into the Manager's queue; a
  `QueueListener` thread in Main drains it into the parent logger's handlers.
  Main's own loggers reach those handlers directly.
- Handlers fan out three ways: the console (gated per logger by its Console
  Threshold), four Log Bucket files plus a combined `session.log` (gated by
  `not_telemetry`), and `telemetry.jsonl` (gated by `is_telemetry`).
- One Session, one directory. It is built in `SessionManager.__init__` before
  the `QueueListener` snapshots the handler list — attach a sink after that
  point and records from child processes reach nothing.

## Shared state

Synchronisation primitives can't be pickled to a child process. To get one, an
Engine writes `metadata[key] = (type_name, args, kwargs)`, notifies the
`proxy_request` Condition and waits; Main's `_monitor_proxy` finds the one key
not in `ignored_keys`, replaces it with a real proxy, and notifies back.

Use `ProxyFactory` rather than the raw protocol:

- `instance(owner, type)` — popped after creation. Per-bot locks and conditions.
- `shared(group, name, type)` — persists, auto-registered in `ignored_keys`.
  For cross-bot synchronisation; pausing does not use it.

Anything written into `metadata` that is *not* a pending proxy request must be
registered in `ignored_keys`, or `_monitor_proxy` will try to service it as one.
`MetadataNamespace` does this for shared dicts.

## File map

| Concern | File |
| --- | --- |
| Session setup, teardown, proxy monitor | `botting/core/session_manager.py` |
| Engine child loop + Main-side listener | `botting/core/engine.py` |
| `engine.loop_lag` probe | `botting/core/loop_lag.py` |
| Bot lifecycle, Discord pause/resume | `botting/core/bot.py` |
| Decision loops, Pauses, restarts | `botting/core/supervisor.py` |
| Data Keys, Providers, assembly order, Provider tasks | `botting/core/data_keys.py` |
| Perception: the Observation, `perceive`, its Provider | `maple/decision_makers/perception.py`, `providers/perception.py` |
| Assembly, before the start barrier | `botting/core/bot.py` (`start`) |
| Decide cycle, Correlation IDs, `pause`, `pause_for_user` | `botting/core/decision_maker.py` |
| Priority, cancellation, `action.*` telemetry | `botting/core/async_task_manager.py` |
| `ActionRequest`, `Updates` (superseding), `ActionWithValidation` | `botting/core/action_data.py` |
| The client state (priority holding a client, facing) | `botting/core/client_state.py` |
| Managed attributes, update thresholds, derived keys | `botting/core/bot_data.py` |
| Proxy protocol / namespaced metadata | `botting/core/proxy_factory.py`, `metadata.py` |
| Focus lock, ledger, `SendInput`, the guard, `hold_keys` | `botting/controller/inputs/` |
| Key binds, mouse, high-level input | `botting/controller/high_level.py` |
| Recorder + both Discord directions | `botting/core/peripherals_process.py`, `botting/communications/` |
| Buckets, thresholds, dictConfig | `botting/logging_config.py` |
| `emit_event`, the JSONL sink | `botting/telemetry.py`, `telemetry_events.py` |
| `key.down`/`key.up` records, buffered off the send loop | `botting/controller/inputs/key_times.py` |
| Reading a Session's `telemetry.jsonl` back (`python -m botting.session`) | `botting/session/` |

## Traps

- **Don't add a module-level `LOG_LEVEL`.** Per-subsystem verbosity is
  `dictConfig` data (ADR 0001).
- **Don't validate inside `emit_event()`.** Telemetry may never raise inside a
  Producer.
- **Don't import `maple` from `botting`.** There are no exceptions left; the
  last violation (`visuals/object_detection.py`) was removed by #85.
- **Correlation IDs are passed explicitly.** No `contextvars`, no ambient
  propagation.
