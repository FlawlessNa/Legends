# Writing a DecisionMaker

How to write a DecisionMaker, or change one, against the framework of ADR 0004: the Supervisor, Data Keys, Providers, Pauses, Claims and Signals.
The terms are defined in `CONTEXT.md` ("Decision-making"); use them.

Every DecisionMaker in the tree is written against it, but the parked `InventoryManager` (`maple/AGENTS.md`), which raises on import; its port is a ticket of its own.
MapleStory's keys and Providers are in `maple/decision_makers/providers/`, one module per Provider; its package docstring lists them.
`CheckStillInMap` is the worked example below.

## The shape

A DecisionMaker written against the framework:

- has no mixin in its class hierarchy (it may still subclass another DecisionMaker or a plain base class);
- declares the Data Keys it reads in `reads`, the ones it only peeks at in `observes`, the steerable ones it may claim in `steers`, the classes it may pause in `pauses`, and the classes whose Actions it cancels in `cancels`;
- does no I/O in `__init__`, and does its one-time I/O in `setup()`;
- uses no `has_*` flag, no `hasattr`, no `getattr(self.data, ...)`, and no task name built from a string;
- stays an asynchronous loop: `_decide()` runs one decision, and Actions go to Main Process through `self.send(...)`.

Data that DecisionMakers share is a Provider's.
Plain logic (mob counting, the closest mob's direction) is functions, or a small helper class the DecisionMaker holds.

## A minimal example

```python
from typing import Any

from botting.core import DecisionMaker, Key, Provider


class MobCountProvider(Provider):
    """Produces MOB_COUNT for the whole Bot, however many DecisionMakers read it."""

    def __init__(self, *args: Any, count_threshold: int = 3, **settings: object) -> None:
        super().__init__(*args, **settings)  # pure: no I/O here
        self.count_threshold = count_threshold

    def setup(self) -> None:
        # One-time I/O first, if any, then one register per key provided.
        self.register(MOB_COUNT, self._count, threshold=0.5)

    def _count(self) -> int:
        ...


MOB_COUNT: Key[int] = Key("mob_count", provider=MobCountProvider)


class Looter(DecisionMaker):
    reads = (MOB_COUNT,)
    pauses = (Pilot,)
    _throttle = 0.5

    async def _decide(self) -> None:
        if self.read(MOB_COUNT) == 0:
            async with self.pause(Pilot, reason="looting"):
                await self._loot()
```

Nothing wires `MobCountProvider` to `Looter`: declaring `MOB_COUNT` in `reads` is enough.
When the Bot starts, assembly builds `MobCountProvider` once, sets it up, and only then builds `Looter`.

## Data Keys

A Data Key, `Key[T]`, names one piece of shared data, its type, and the one Provider that produces it.

- Define a key right after its Provider's class, in the Provider's module.
  Making the key adds it to the Provider's `provides`; a Provider never declares `provides` itself, so a key cannot have two producers.
- Its `name` is unique within a Bot.
  Assembly refuses two keys of one name.
- One producer per key: `BotData.create_attribute` and `set_static` on a name a Provider owns raise `OwnedByProvider`.
- `steerable=True` marks a key a Claim may steer (see "Steering shared data: Claims"). `DESTINATION` is one.

## Providers

A Provider produces the values of the keys that name it.
It belongs to the Bot, not to a DecisionMaker.

- **`__init__` only wires.**
  It receives the Bot's `BotData`, the pipe, the `ProxyFactory`, and the Bot's profile settings as keywords: the same settings every DecisionMaker of the Bot receives.
  Name the settings you use as keyword parameters and pass the rest on to `super().__init__`.
- **`setup()` does the one-time I/O**, then calls `self.register(KEY, update_function, threshold=..., error_handler=..., max_retries=...)` once for every key the Provider provides.
  `register` takes exactly what `BotData.create_attribute` takes, and behaves the same: the value is refreshed on read once `threshold` seconds have passed, the error handler runs and the update is retried when it raises, and it is read at once when no `initial_value` is given.
  A Provider that does not register every key it provides refuses the start.
- **`needs`** lists the keys of other Providers this one reads, with `self.read(KEY)`.
  Assembly sets those Providers up first.
  Reading a key not in `needs` raises `KeyNotDeclared`.
- **Its own keys.** `self.read(KEY)` and `self.refresh(KEY)` also take a key the Provider provides, once it is registered (the minimap's error handler refreshes the minimap's reading).
- **Setting its own keys.** `self.store(KEY, value)` sets a key it provides without running its update: for a Provider that decides two keys at once, or replaces its value outside a refresh (`DESTINATION`'s Abandon).
  It refuses a claimed key; `self.claimed(KEY)` says whether one is, so a Provider steers its own key only when nothing claims it.
- **Actions.** A Provider may send Actions with `self.send(request)` (the minimap's error handler moves the mouse).
  They carry no Correlation ID, since no single decision owns them, and `self.emit(...)` attributes the Provider's records to its own module.

### Bot-level Providers

Some data is not produced from the settings but found and checked by the Bot at start: the game window's handle, the map checked on the minimap, the screen readers built from the sprites every DecisionMaker's `screen_readers` declares.
A **Bot-level** Provider serves it.

- It sets `bot_level = True`, and takes what the Bot found as keyword arguments beside the settings: `ScreenReadersProvider(..., sprites=..., minimap=...)`.
- The Bot builds it in `child_init`, with `data.providers.add(ProviderClass, **values)`, which sets it up at once.
  Assembly never builds one: it skips those built, and refuses a Bot whose DecisionMakers read a key of one its Bot did not build.
- `Bot.child_init` builds the first, `WindowProvider`, which serves `HANDLE` (`botting.core`).
  `MapleBot.child_init` adds MapleStory's, in the order it always found them: the screen readers, the map, the character, the map's mobs, the client's chat keys, then the profile's movement stats (`ProfileProvider`).
  The frame is not Bot-level: `PerceptionProvider` serves it, with `OBSERVATION`, `POSITION` and `ON_SCREEN_POSITION`, from one Observation per frame (#706), and assembly builds it for any DecisionMaker that reads one of them.
- A key a Bot-level Provider serves is read like any other: declare it in `reads`.
- A value the Bot changes while it runs is a Bot-level key too: `RepliesProvider` serves `REPLIES_ON`, and `Bot.replies` switches it, which refreshes the key for every reader. Never a `BotData` static read by name.

## Reading data

- `self.read(KEY)` returns the key's value, typed, refreshed first when its threshold has passed.
  The key must be in `reads`, or it raises `KeyNotDeclared`.
- `self.refresh(KEY)` reads the value now, whatever its threshold: for a decision that must see the client as it is, such as a fresh `FRAME`.
  `refresh(FRAME)` waits for an Observation of a frame captured after the call, and blocks the loop for about two passes meanwhile; a plain `read(FRAME)` is the latest Observation's, which perception keeps fresh by itself.
  In a decision loop, read the latest, or `await fresh_observation(self)` (declare `OBSERVATION` and `awaits = (OBSERVATION_READY,)`) when the frame must show what the decision just did (#721).
- What is on the client (mobs, the Camera, our box, the play area, whether we are on a rope) is the Observation's: read `OBSERVATION`, never run a detection model in a DecisionMaker.
- `self.peek(KEY)` returns the last known value without refreshing it, or None when there is none.
  The key must be in `reads` or `observes`.
  A key that is only observed never causes its Provider to be built, so `peek` is for a DecisionMaker that watches what others read, such as a state snapshot.
- `self.valid_age(KEY)` is how long ago, in seconds on the Bot's clock, the key was last refreshed to a valid value (not None, nor empty), without refreshing it: movement recovery asks it of `POSITION` before it charges a Stuck clock.
  The key must be in `reads` or `observes`.
- A subclass that reads more than its parent writes `reads = (*Parent.reads, EXTRA)`.

## Assembly: what refuses the start

`Bot.start` assembles the Bot before the start barrier, before any DecisionMaker runs:

1. It collects the class-level declarations of every DecisionMaker; nothing is built yet.
2. It resolves the Providers of every key read or steered, then of every key those Providers need, and orders them.
3. It refuses the start with `StartupRefused` on a cycle between Providers (naming it), two keys with the same name (naming both), a DecisionMaker steering a key that is not steerable (naming both), a `pauses` or `cancels` entry that resolves to nothing, a Signal awaited that nothing in the Bot announces (naming the Signal and the DecisionMaker), or a key read whose Bot-level Provider the Bot did not build (naming it).
4. It builds every Provider not built yet (the Bot-level ones were, by `child_init`), then runs each `setup()`, in order.
5. It builds every DecisionMaker, then runs each `setup()`.

`Bot.start` runs this as `Bot.assemble()`, then waits at the start barrier.
A test that needs a Bot's DecisionMakers built as the Engine builds them calls `assemble()`.

So a Bot wired wrong fails at startup with a message that names the cause, never mid-session.

## Pausing other DecisionMakers

- Declare the classes you may pause: `pauses = (Pilot,)`.
  Where importing the class would create an import cycle, the entry is its dotted path as a string; assembly resolves it.
- Hold a Pause for as long as you need it: `async with self.pause(Pilot, reason="..."):`.
  It is released when the block exits, by any route, including your own decision being cancelled.
  Pass `cancel_actions=True` to also cancel the Actions the paused class already sent.
- A DecisionMaker that needs a human calls `self.pause_for_user(*classes, reason="...")`; only Discord `RESUME` releases it.
- **Idling the character is a Claim, not a Pause on the `Pilot`.** Pausing the Pilot stops its hitting too, so whatever only holds the character still or sends it elsewhere claims `DESTINATION` (a spot, `wander`) and leaves the Pilot running: it walks there, stands, and hits what comes into reach. Pause the Pilot only to stop the bot for a human.
  A Claim that lasts until the user's `RESUME` waits for it with `await self.until_user_resumes(since)`, `since` being `self.user_resumes()` when it began, inside its `claim` block: `AreaWatch`'s stand-by is the example, from a decision loop of its own (`loops()`).
  To stop every other DecisionMaker of the Bot, declare them all, as `ChatReplies.pauses` (`GM_STOPS`) does, with a test that the list covers the package: a Pause on a class the Bot does not run does nothing.
- A paused DecisionMaker keeps its state.
  Before every start and restart, the Supervisor calls `on_start()`, and once its loops have stopped, `on_stop()`: put resets there, never in an override of the loop.
- A DecisionMaker with several loops (one per buff) overrides `loops()`, and nothing else.

## Steering shared data: Claims

A key declared `steerable` serves either its Provider's own value or, while a DecisionMaker holds a **Claim** on it, the value source that DecisionMaker claimed it with.

```python
from botting.core import fixed

class Rebuffer(DecisionMaker):
    steers = (DESTINATION,)

    async def _decide(self) -> None:
        async with self.claim(DESTINATION, fixed(spot), reason="rebuff spot"):
            ...
```

- Declare the keys you may claim in `steers`. Assembly builds their Providers, and refuses the start when one is not steerable. A steered key may also be read.
- What is claimed is a **source**: a function given the key's Provider, called at every refresh while the Claim is held. `fixed(value)` serves one value, `following(read)` whatever `read()` returns now, and a Provider's module may offer more: `wander` steers `DESTINATION` into its random mode, and `wander_in_area` into random points of the Hunting Area. The key keeps refreshing on its own threshold; taking the Claim refreshes it once.
- **Exclusive.** A second Claim on a held key raises `ClaimHeld` at once, naming the holder and its reason. A DecisionMaker that wants to wait does so itself.
- **Scoped.** It is released when the block exits, by any route: normally, an exception, a Pause on its holder or a crash. The key then serves its Provider's own value again: the one it served when the Claim was taken, refreshed on its threshold from its Provider's own update.
- A Claim that belongs to a whole run, not to one decision, goes in `holds_for_run()`: the Supervisor enters it after `on_start()` and leaves it once the loops have stopped, before `on_stop()`. `TrialRunner` claims `DESTINATION` there.
- `data.claimed` and `data.released` record each Claim, with its key, holder and reason.
- Nothing writes around a Claim: `Provider.store`, and a write to the key's attribute in `BotData`, raise `ClaimHeld` while it is held.

`CheckMobsStillSpawn` is the worked takeover: when mobs stop spawning it holds a Claim on `DESTINATION` with `wander` (`wander_in_area` when the rotation has a Hunting Area) until they come back, so nothing is left claimed if it is cancelled half-way. It pauses nothing: the Pilot wanders to its points and hits a mob it meets on the way. When they never come back, it takes a user-held Pause on the Pilot and the checks before its Claim is released.

## Adding a rotation

A rotation is a destination source, the targeting policy: it says where the character goes, as a `Target` decided from each Observation, and the one `Pilot` takes it there.
Add one without touching the others:

1. **Write the source**, one module under `maple/decision_makers/providers/sources/`, shaped as `DestinationSource` (`providers/destination.py`).
   `needs` lists the Data Keys it reads, `target(observation)` returns the `Target` now (`sources/target.py`: the point, why, the mobs it aims at and the facing to arrive with), `abandon(observation)` returns a different one for Movement recovery, and `allows(point)` says whether a point is inside its fence.
   It reads the Observation it is given and reads and emits through the `DestinationProvider` it is built with (`random.py` is the smallest example); it captures nothing, detects nothing and sends no keys.
   Its own settings are the Provider's keywords, checked in `setup()`, as `hunt_travel_offset` and `hunt_switch_margin` are.
2. **Register it**: one `register_source("name", YourSource)` line in `providers/destination.py`.
   The Provider's `needs` becomes the union of every source's, so a key your source reads is built for every bot that has a destination: its Provider does no I/O and refuses nothing while another rotation is named.
3. **Add its name to `ROTATIONS`** in `maple/decision_makers/rotation_setting.py`.
   That constant, not the registry, is what the profile is checked against, and a test holds the two equal.
4. **Name it in the profile**: `rotation: name`, documented in `profiles/example.yaml`.

## Cancelling another's Actions, and taking turns

- An Action names the Actions it cancels in `cancel_tasks`, with `action_names(cls, ign)`, never a string built by hand: `cancel_tasks=action_names(Pilot, self.data.ign)`.
  That is every Action the class sends: `action_name(cls, ign)`, and one more per name in its `side_actions` (the Pilot's hold is `Pilot(<ign>) hold`, its casts `Pilot(<ign>) cast`), so a canceller cannot miss one.
  Declare those classes in `cancels = (...)`, as `pauses` is declared; assembly refuses an entry that resolves to nothing.
- A DecisionMaker that must send one Action at a time holds a `TurnGate` (the Turn Gate, `CONTEXT.md`), made in `setup()` over its Manager lock: `TurnGate(self._proxies.instance(repr(self), "Lock"))`.
  `await gate.enter()` waits for its turn without blocking the event loop (`gate.try_enter()` takes it only when it is free), `gate.releaser` goes in the Action's `callbacks` so Main Process leaves the gate once the Action is done, `await gate.leave()` leaves it for a decision that sends nothing, and `on_start()` calls `gate.reset()`.
  `gate.leave_now()` leaves it without yielding, for a decision that must not give the event loop away before it ends (the `Pilot`, checking that its Atomic move or cast is done).
  The `Pilot` is the example: its Atomic moves and its casts take one gate, so a cast never cuts an Atomic move.
- An Action that keeps keys down (`controller.hold_keys`, Desired Keys in `CONTEXT.md`) takes no Turn Gate: send it with `supersedes_itself=True`, and each newer request replaces the running hold instead of cancelling it. The hold releases its keys when its lease lapses, so renew it from every decision; the `Pilot` is the example.

## A worker thread beside the loop

A DecisionMaker may move slow work off the event loop with `asyncio.to_thread` (the Pilot plans there), but `BotData` and the Providers are made for the loop: name in the module docstring every Provider the worker touches, and keep everything else on the loop.

- **The Pilot's worker** (`_think`) touches the targeting policy, `DestinationProvider.target()`: it refreshes `DESTINATION`, emits `destination.target`, and the `hunting_area` source reads `AREA_PRESENCE` and the graph's travel times; then `PathingProvider.plan`.
  The loop touches the same keys meanwhile (`AreaWatch` reads `AREA_PRESENCE`, `CheckMobsStillSpawn` and `AreaWatch` claim `DESTINATION`).
- **One worker at a time.** A decision a Pause cancels leaves its worker running; the Pilot's lock (`_thinking`) makes the next one wait for it, so a quick resume never plans beside it.
- **Hitting stays on the loop.** The attack an Observation offers is read from that Observation and keys the loop reads (`ATTACKS`, `FACING`, `ON_SCREEN_POSITION`), never from the worker.

## Signals

A Signal, `Signal[T]`, announces that something happened, so that other DecisionMakers wait for it instead of polling.
It is typed by its payload, and in-process: no Manager object, no thread, and nothing is sent to Main Process.
A Signal is not a Telemetry Record.

```python
MOB_KILLED: Signal[int] = Signal("mob_killed")


class Hitter(DecisionMaker):
    announces = (MOB_KILLED,)

    async def _decide(self) -> None:
        ...
        self.announce(MOB_KILLED, mob_id)


class Looter(DecisionMaker):
    awaits = (MOB_KILLED,)

    async def _decide(self) -> None:
        mob_id = await self.wait_for(MOB_KILLED)
```

- Define a Signal once, in the module of whoever announces it; whoever awaits it imports it.
  It is compared by identity.
- `announces` is declared by a DecisionMaker or a Provider.
  `awaits` is declared by a DecisionMaker.
  A Provider may announce from `setup()` or from an update function.
- `self.announce(SIGNAL, payload)` wakes every waiter.
  It raises `SignalNotDeclared` when the Signal is not in `announces`.
- `await self.wait_for(SIGNAL)` returns the payload of the next announcement after the call.
  An announcement made before the call does not count, so a DecisionMaker that must not miss one reads `last` first, then waits.
  It raises `SignalNotDeclared` when the Signal is not in `awaits`.
  Cancelling the wait, which a Pause does, leaves nothing behind.
- A DecisionMaker that decides once per announcement overrides `pace()` to await it (the `Pilot` waits for `OBSERVATION_READY`): the loop awaits `pace()` before each decision, and the wait is not timed as the decision.
- `self.last(SIGNAL)` returns the latest announcement, whose `.payload` is the payload and `.at` is when it came on the Bot's clock, or None when it has not been announced.
  The Signal must be in `announces` or `awaits`.
- Assembly refuses the start when a DecisionMaker awaits a Signal that no DecisionMaker or Provider of the Bot announces.
  A Provider is only built when a DecisionMaker reads one of its keys, so a Provider whose only job is to announce must also provide a key that is read.

## A worked example: `CheckStillInMap`

`CheckStillInMap` (`maple/decision_makers/ensure_still_in_map.py`) checks every 3 s that the minimap shows the bot's map, recovers the minimap once when it does not, and stops the bot when it still does not.

```python
class CheckStillInMap(DecisionMaker):
    _throttle = 3.0
    screen_readers = (MINIMAP,)
    reads = (WORLD_MAP, *MinimapRecovery.reads, *Reactions.reads)
    pauses = (
        Pilot,
        "maple.decision_makers.ensure_still_in_map.CheckStillInMap",
        CheckMobsStillSpawn,
    )

    def __init__(self, metadata, data, pipe, **kwargs):
        super().__init__(metadata, data, pipe)
        self._recovery = MinimapRecovery(self, self._proxies)
        self._reactions = Reactions(self, self)

    def setup(self):
        if self.read(MINIMAP_READER) is None:
            raise StartupRefused(f"{self} checks the minimap, and has no reader.")
        self.map_name = map_title(self.read(WORLD_MAP))

    async def _decide(self):
        ...
        self.pause_for_user(
            Pilot, CheckStillInMap, CheckMobsStillSpawn,
            reason=f"not on {self.map_name}",
        )
        self._reactions.react("advanced")
```

What each part shows:

1. **It reads only keys, all declared.**
   The minimap's reader and the map are Bot-level keys, and the frame is the latest Observation's; nothing else on `BotData` is read.
   Declaring `MinimapRecovery`'s keys is what builds `MinimapProvider`: there is no flag to check first.
2. **Its logic is helpers it holds.**
   The recovery is `MinimapRecovery`, the reactions are `Reactions`.
   Each declares the keys it reads as `reads`, and the DecisionMaker spreads them into its own, so it reads nothing undeclared.
   A helper may share state across holders: `Reactions.react` keeps one 10 s cooldown for every holder in the process.
3. **It stops others with a Pause.**
   It stops three classes until a human looks, itself included, with a user-held Pause, declared in `pauses`.
   Its own class is a dotted path there, since a class cannot name itself in its own body.
   Only Discord `RESUME` releases it.
4. **`__init__` only builds; `setup()` reads.**
   `setup()` reads `WORLD_MAP` for the map's name, and refuses the start when there is no minimap reader.
5. **What must be fresh is awaited, never refreshed.**
   The first check reads the latest Observation's frame, a pass or two old.
   The check after its recovery awaits `fresh_observation`: an Observation of a frame captured after the recovery, the loop running meanwhile (#721).
6. **Its tests run on real keys** (`tests/test_maple/test_minimap_consumers.py`).
   They build the Bot-level Providers as `MapleBot.child_init` builds them, and the real perception, with a client that shows the frame the test sets, so the check runs with no game client.

## Testing one

A DecisionMaker's decisions can be tested without a game client:

- define the Providers and DecisionMakers the test needs in the test, and start a test Bot as `tests/test_botting/test_data_keys.py` does;
- give `BotData` a fake clock, `BotData(ign, clock=fake)`, so thresholds and the time queries move only when the test says, with no `sleep`;
- for MapleStory's, `tests/test_maple/serving.py` builds the Bot-level Providers from stand-ins, as `MapleBot.child_init` builds them, and `override(data, KEY, ...)` stands in for what a key's Provider reads off the client: its update function, its threshold, or its value now;
- for Pauses, `tests/test_botting/test_supervisor.py` shows how to tell a running DecisionMaker from a paused one.

`docs/agents/testing.md` has the general rules.
