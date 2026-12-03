---
status: accepted
---

# Live movement compilation moves to dispatch time, fed by a Main-Process Held-Keys Ledger

## Context

Live movement compilation (`MovementHandler.movements_into_action`) runs in
each DecisionMaker's own process at decide time, sampling held keys once via
`GetAsyncKeyState`; the compiled Input Sequence is then pickled to Main
Process, queued, and dispatched later. Two defects compound:

- **Timing gap**: the held-keys snapshot can be stale by dispatch — chiefly
  when another client acts in between, because `SendInput` only reaches the
  foreground window and `activate()` releases every sent key before switching
  focus, wiping this client's held state.
- **Scope bug**: `GetAsyncKeyState` is system-wide; with multiple clients the
  query reads whichever window is foreground, so a DecisionMaker can compile
  against another client's keys.

Held keys shape the *structure* of an Input Sequence — skipped keydowns for
keys assumed held, the `FIRST_DELAY` vs. repeat-delay choice, opposite-key
releases — so a wrong snapshot cannot be patched with a corrective prefix
after the fact. And only Main Process ever knows the
[Delivered Prefix](../../CONTEXT.md): cancellation truncates a sequence at an
arbitrary Step inside its send loop.

## Decision

1. **[Held-Keys Ledger](../../CONTEXT.md)** in Main Process: a per-handle
   record of every key sent and not yet released — all keys, not just
   directions, subsuming the global `SharedResources.keys_sent`. Written at
   Step granularity by the `focused_inputs` send loop, by the forced-release
   block, and by `release_all` on focus switches (clearing the old
   foreground's entry). Reconciled to physical key state at session start and
   at every focus switch — the only places `GetAsyncKeyState` remains; every
   other live query (`get_held_movement_keys(handle)`,
   `Rotation._release_left_right`, forced-release checks) reads the ledger.
2. **Compile at dispatch**: DecisionMakers stop sending compiled Input
   Sequences; an ActionRequest's procedure carries the Movement Plan plus
   compile inputs, and compiles *inside the focus-lock critical section* —
   acquire focus, read the ledger, feed it through the existing
   `initial_state` seam, stream the Steps. Compiling before the lock
   would re-open the same race one layer down. The DecisionMaker decides
   whether to act from its `movements` attribute; the compiled `action`
   attribute leaves the live path (it remains the offline lab's artifact),
   and `_always_release_keys_on_actions`'s transform becomes a flag consumed
   by the dispatch-side compile.
3. **Main-Process-only input guard**: the input-sending functions raise if
   called outside Main Process, converting the architectural rule "all
   keyboard input goes through Main Process" from convention into a crash.

## Consequences

- Both defects die in one data flow, with no reconciliation heuristics. The
  `initial_state` seam built for offline determinism is now also the live
  injection point — fed dispatch-time authoritative state, the opposite of
  the stale-snapshot misuse it was warned against.
- Rejected: *dispatch-time corrective prefix* (approximates what builders
  would have compiled, second code path to keep honest) and *pushing ledger
  state to DecisionMakers* (Main→Engine pushes are awkward here, and a
  residual compile→dispatch race survives).
- Load-bearing assumption: **no key is left down across a focus switch**
  (`activate()` releases before deactivating). This makes the game's
  latching/polling behavior for background windows unreachable, so it never
  had to be empirically characterized.
- Known blind spot: keys pressed by a human on the physical keyboard
  mid-session are invisible to the ledger and only caught at reconciliation
  points.
- Per-instance compile caches stop mattering on the live path; compilation
  (pure list-building) now runs inside the focus-lock critical section,
  which costs microseconds.
- Delivered by #30: `controller.compile_and_send` is the live path's
  ActionRequest procedure. The compile is a picklable callable over plain data
  (`compile_movements`; `cast_skill_compiler` for skill casts) invoked *inside*
  `focused_inputs`, after focus is acquired, so it shares the send loop's
  critical section and its cancellation handling rather than opening a second
  one. `data.action` and `_always_release_keys_on_actions` left the live path,
  the latter surviving as an `always_release` compile flag.
- Central preemption cleanup (releasing directions on cancel from the
  ledger, replacing per-Action `cancel_callback` wiring) becomes possible —
  the mechanism issue #27 anticipated. Delivered by #27: the release sits on
  the `focused_inputs` cancellation path, inside the same critical section,
  and `ActionRequest.cancel_callback` is gone.

## Amendment: holds and the client state (#707, 2026-12-03)

Part of the movement-and-combat epic (#705). A walk is no longer only a script
compiled at dispatch: it can be a set of keys that should be down now, the
**Desired Keys**, which Main Process keeps down.

- **The unit reconciled at dispatch may be a desired key set.** `hold_keys(hwnd,
  desired, lease)` is an Action procedure that reads the Held-Keys Ledger and
  sends only the differences: held direction keys not desired go up, desired
  ones not held go down, in one Step. A desired set that agrees with the ledger
  sends nothing. Between reconciles it repeats the key that owns typematic, if
  that key is desired, at the cadence a compiled walk fills with
  (`TYPEMATIC_DELAY`, then `typematic_delay`); a desired key that does not own
  typematic stays down silently (A7). A hold manages direction keys only, never
  both keys of an axis, so it never touches a key another Action holds.
  Atomic moves and casts keep the path above: compiled at dispatch through
  `compile_and_send`, which is unchanged.
- **A hold takes the focus lock for each Step only**, not for its life, so
  another Action (a potion, another client) runs between two of its Steps. The
  Step reads the ledger again inside the lock. Unlike `activate`, the Step always
  waits for the lock, so it never lands inside another Action's critical
  section. The load-bearing assumption stands: a focus switch releases every key
  of the window losing focus. A hold outlives that release, and its next Step
  brings its window back to the front and presses its keys again.
- **Superseding.** A request sent with `supersedes_itself` whose identifier
  matches a running hold updates that hold's desired keys and lease, through
  `Updates`, instead of cancelling it (`AsyncTaskManager._handle_duplicate_request`).
  Keys in both sets stay down.
- **The lease.** When it runs out with no newer request, the hold releases its
  keys (key cause `lease`) and ends, so a stalled Engine never leaves a key down.
- **Releases.** Cancelling a hold (a Preemption) releases every direction key the
  ledger holds, as `focused_inputs` does (D2). `release_all` and Discord `PAUSE`'s
  release end the client's holds first (`end_holds`), so their keys stay up. The
  focus switch's release does not end them.
- **Reports.** A hold calls its request's `result_callbacks` on every reconcile
  with a `HoldReport`: the direction keys that stayed down since the previous
  reconcile, and for how long. Its end reports nothing more.
- **Main publishes the client state.** Per client, a `metadata` entry
  (`client_state/<ign>`) holds the highest priority among the Actions running
  for it, and its facing: the last `left`/`right` keydown delivered, which the
  ledger keeps beside the held set. An Engine reads it (`read_client_state`).
  This departs from the rejection above of "pushing ledger state to
  DecisionMakers" only in kind: the held set is still read at dispatch and never
  published, so no compile→dispatch race returns. The facing and the priority
  are what a decision needs before it sends anything at all.
