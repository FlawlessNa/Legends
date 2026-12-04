"""
The game layer's Event Types and payload types.

An **Event Type** is the stable, semantic name of what a Telemetry Record
describes - the key an offline analyzer groups on. It is a dotted
``<area>.<event>`` string in ``snake_case``, where the area is a behaviour
domain worth filtering a Session on::

    recovery.map_check_failed       inventory.shop_opened

The area list is an **open set**: a new area arrives by adding a constant here,
and there is no central registry to keep in step. It is deliberately *not* the
four Log Buckets - those partition code for routing and carry a catch-all
``other``, which is dead weight as a grouping key. Areas so far:

* ``recovery`` - the bot noticed it was in a bad state and did something about
  it.
* ``combat`` - what the bot chose to hit, and with what.
* ``inventory`` - the trip to town, milestone by milestone.
* ``rebuff`` - the cross-Engine handshake that gets a party buffed together.
* ``chat`` - lines read in the chat log that the bot reacts to.
* ``movement`` - Movement Plans started and targets reached, with deliberately
  minimal fields (#331). The movement-framework map may add records but not
  repurpose these.
* ``rotation`` - the Hunting Area rotation: the area it was given and the
  destinations its source picks (#571). ADR 0001 reserved this area for the
  movement-framework map, which may add records to it.
* ``area`` - what the area watch saw and did in the Hunting Area: someone
  settled, someone left, the character standing by (#580).
* ``state`` - where the character was, sampled on a clock rather than on an
  event.
* ``position`` - each read of the character's virtual position, whatever it
  read (#392).
* ``perception`` - how often Observations were made, and how fresh (#706).

This module sits at the package root rather than under ``decision_makers/`` or
``model/`` because movement telemetry is assembled across both - anywhere
deeper invites a circular import. The engine layer keeps its own constants in
``botting/telemetry_events.py``; neither module imports the other.

Every Producer passes a constant from a module like this one, never a literal,
and builds its payload through the matching ``TypedDict``. ``emit_event()``'s
signature stays permissive on purpose - the typing is the Producer's discipline,
not the transport's, because telemetry may never raise inside the thing it is
observing. Payloads carry **JSON primitives only**, converted at the call site:
an ``int()`` around anything a numpy pipeline produced, a ``Box`` decomposed
into named fields rather than handed over whole.
"""

import math
from collections.abc import Iterable, Sequence
from typing import Any, Final, SupportsInt, TypedDict

# --- recovery -------------------------------------------------------------
#: The in-map check failed; the minimap is being toggled to clear it.
RECOVERY_MAP_CHECK_FAILED: Final = "recovery.map_check_failed"
#: The in-map check passed on the retry - the bot was in the map all along.
RECOVERY_MAP_CHECK_RECOVERED: Final = "recovery.map_check_recovered"
#: Mobs reappeared while the mob-spawn failsafe was rotating, so normal
#: operation resumes. Its *start* stays a text-log warning: something is wrong
#: at that point and a human wants to see it.
RECOVERY_MOB_SPAWN_RESTORED: Final = "recovery.mob_spawn_restored"
#: A Stuck detector fired (CONTEXT.md -> Movement recovery). One record per
#: firing, whatever the Reaction Ladder then does with it - Trial analysis and
#: live detection read this same signal.
RECOVERY_STUCK_DETECTED: Final = "recovery.stuck_detected"
#: The Reaction Ladder's first rung: keys released, brief pause, random jump.
RECOVERY_REFLEX: Final = "recovery.reflex"
#: The Reaction Ladder's second rung: the target is dropped. The payload names
#: the suspected grid connection - attribution for #120's defect filing.
RECOVERY_ABANDON: Final = "recovery.abandon"
#: The Reaction Ladder's last rung: the bot pauses with keys released and waits
#: for a human resume.
RECOVERY_ESCALATE: Final = "recovery.escalate"
#: A Reaction Ladder that had advanced was reset - by real progress, or by a
#: natural target change.
RECOVERY_LADDER_RESET: Final = "recovery.ladder_reset"
#: The character's position stayed unplaced (``UNSURE``, or not read) for the
#: Unsure position window while the rotation held: reported once per episode,
#: with a Discord alert, and nothing done in-game (#398).
RECOVERY_POSITION_UNSURE: Final = "recovery.position_unsure"

# --- combat ---------------------------------------------------------------
#: Enough mobs were in an attack's reach, so it is being cast: the first of
#: the profile's `attacks` that fired (#638).
COMBAT_MOBS_HIT: Final = "combat.mobs_hit"
#: A decision cast nothing while a mob's box overlapped one of a weapon-based
#: attack's swings but not their overlap, its reach: the mob may have been hit,
#: and wasn't counted (spec #631 D12). At most once a second (#638).
COMBAT_PARTIAL_REACH: Final = "combat.partial_reach"
#: retired: never emitted since #711 (``combat.in_reach`` and
#: ``combat.in_sight`` measure what it bounded). It was a decision that detected
#: the mobs on its frame and cast nothing: how many it found (none included),
#: and when the frame was captured (#699).
COMBAT_LOOKED: Final = "combat.looked"
#: The first Observation a decision looked at with an attack it could choose,
#: after one without (#706): the start of a run of them. It carries the
#: Correlation ID of the decision that saw it, which the cast it leads to
#: carries too. The reaction is that cast's first ``key.down`` ``t`` minus this
#: ``frame_at``.
COMBAT_IN_REACH: Final = "combat.in_reach"
#: The first Observation a decision looked at with a mob on screen, after one
#: without (#706). The cast it leads to names its Correlation ID
#: (``combat.mobs_hit``'s ``in_sight``): the time from sight to cast.
COMBAT_IN_SIGHT: Final = "combat.in_sight"
#: retired: never emitted since #631
COMBAT_TELECAST: Final = "combat.telecast"
#: retired: never emitted since #631
COMBAT_TELECAST_UNAVAILABLE: Final = "combat.telecast_unavailable"

# --- inventory ------------------------------------------------------------
#: The inventory filled up and the trip to town has begun.
INVENTORY_CLEANUP_STARTED: Final = "inventory.cleanup_started"
#: The character reached the spot it casts its door from.
INVENTORY_DOOR_SPOT_REACHED: Final = "inventory.door_spot_reached"
#: The character came out of the door and is in town.
INVENTORY_TOWN_REACHED: Final = "inventory.town_reached"
#: The NPC shop is open and ready to be sold into.
INVENTORY_SHOP_OPENED: Final = "inventory.shop_opened"
#: The target tab is empty.
INVENTORY_CLEARED: Final = "inventory.cleared"
#: The character is back in its original map with rotation restored.
INVENTORY_CLEANUP_COMPLETED: Final = "inventory.cleanup_completed"

# --- rebuff ---------------------------------------------------------------
#: This member declared it is time for the party to rebuff.
REBUFF_SIGNALLED: Final = "rebuff.signalled"
#: Every member is within range of the rebuff location.
REBUFF_MEMBERS_IN_POSITION: Final = "rebuff.members_in_position"
#: Every member's buffs are up; the handshake is over.
REBUFF_PARTY_COMPLETE: Final = "rebuff.party_complete"
#: The shared ready state was cleared, ending one rebuff round.
REBUFF_STATE_RESET: Final = "rebuff.state_reset"

# --- chat -----------------------------------------------------------------
#: A GM's line appeared in the chat log. One record per line, the first time
#: it is read; ``ChatReplies`` raises the alarm on it.
CHAT_GM_LINE: Final = "chat.gm_line"
#: Automatic replies were stopped or handed back, from Discord.
CHAT_REPLIES_TOGGLED: Final = "chat.replies_toggled"
#: A chat line asks for a reply, or for the model's judgement: one record per
#: line of the conversation, the first time it is addressed.
CHAT_LINE_ADDRESSED: Final = "chat.line_addressed"
#: A reply was handed to Main Process to type.
CHAT_REPLY_SENT: Final = "chat.reply_sent"
#: The model chose to say nothing, under any address.
CHAT_REPLY_SILENT: Final = "chat.reply_silent"
#: No reply came of lines that asked for one.
CHAT_REPLY_FAILED: Final = "chat.reply_failed"
#: The session's model calls passed their limit: the session ends and the game
#: is closed.
CHAT_REPLY_LIMITED: Final = "chat.reply_limited"

# --- movement -------------------------------------------------------------
#: The Pilot planned a Path (#709), or `TrialRunner` is about to ship a
#: Movement Plan.
MOVEMENT_PLAN_STARTED: Final = "movement.plan_started"
#: A rotation mode judged that the character reached its target.
MOVEMENT_TARGET_REACHED: Final = "movement.target_reached"

# --- rotation -------------------------------------------------------------
#: The Hunting Area the rotation hunts was set, once per Session, at start: the
#: one the profile names, or the one chosen in the launch window.
ROTATION_AREA_SET: Final = "rotation.area_set"
#: retired: never emitted since #708 (``destination.target`` says it). It was
#: the Hunting Area source's new destination, or its becoming crowded out:
#: ``x``, ``y`` in virtual px, ``why``, and ``mobs``, how many a cast reaches
#: from there.
ROTATION_DESTINATION_PICKED: Final = "rotation.destination_picked"

# --- destination ----------------------------------------------------------
#: The Destination source's Target changed (#708): another point, or the same
#: one for another reason. Emitted by ``DestinationProvider``.
DESTINATION_TARGET: Final = "destination.target"

# --- pilot ----------------------------------------------------------------
#: The Pilot planned again, for one of its reasons (#709).
PILOT_REPLANNED: Final = "pilot.replanned"
#: The Pilot's Desired Keys changed (#709).
PILOT_KEYS: Final = "pilot.keys"

# --- area -----------------------------------------------------------------
#: Another player settled in the Hunting Area, and the Discord alert went.
AREA_PLAYER_SETTLED: Final = "area.player_settled"
#: Settled ended: no other player has been inside for long enough.
AREA_PLAYER_LEFT: Final = "area.player_left"
#: Nothing was left to go for, so the character stopped travelling until
#: Discord ``RESUME``.
AREA_STAND_BY: Final = "area.stand_by"

# --- state ----------------------------------------------------------------
#: A periodic sample of where the character is and where it is heading.
STATE_SNAPSHOT: Final = "state.snapshot"

# --- position -------------------------------------------------------------
#: The character's virtual position was read: one record per read of
#: ``current_position``, ``UNSURE`` ones included, so an analyzer can count
#: reads per source and time how long the position stayed unsure.
POSITION_READ: Final = "position.read"
#: Our character's box on screen was read (``ON_SCREEN_POSITION``): one record
#: per read, saying which path found it, so an analyzer can count how often
#: the position fusion's box was served and how often the detection model's.
POSITION_ON_SCREEN: Final = "position.on_screen"

# --- perception -----------------------------------------------------------

#: Once a second, the Observations published in it: how many, the gaps
#: between them, how long each took to make and how old each was when
#: published, and how many showed a mob (#706).
PERCEPTION_RATE: Final = "perception.rate"


class MapCheckPayload(TypedDict):
    """``recovery.map_check_*``: the map the check was made against."""

    map_name: str


class MobSpawnRestoredPayload(TypedDict):
    """``recovery.mob_spawn_restored``: what the failsafe was watching for."""

    alert_timer: float
    alert_threshold: int


class TargetFields(TypedDict):
    """
    The target every ``recovery.*`` record of the Stuck monitor names.

    ``target_x``/``target_y`` are minimap (canvas) px, as they always were: where
    the marker is drawn for feet at the target, None when the bot has no minimap
    transform. ``target_vx``/``target_vy`` are the target in virtual px, which is
    what the monitor judges in since #398.
    """

    target_x: int | None
    target_y: int | None
    target_vx: float
    target_vy: float


class StuckDetectedPayload(TargetFields):
    """
    ``recovery.stuck_detected``: which symptom, aimed at what, and by how much.

    ``measure`` and ``threshold`` are in the symptom's own unit - gated seconds
    for Stall/Stagnation/Target Timeout, repeat count for Plan Churn, wall
    seconds for Starvation - so an analyzer can read how decisively a detector
    fired without re-deriving its window.
    """

    symptom: str
    measure: float
    threshold: float


class PositionUnsurePayload(TargetFields):
    """
    ``recovery.position_unsure``: how long the position went unplaced, in wall
    seconds, against the window that reported it.
    """

    measure: float
    threshold: float


class ReactionPayload(TargetFields):
    """
    ``recovery.reflex`` / ``recovery.abandon`` / ``recovery.escalate``: which
    symptom advanced the ladder, and the suspected move when the Movement Plan
    named one. Suspect fields are None when no plan was in hand.

    ``suspected_start_x`` to ``suspected_end_y`` are minimap (canvas) px, as they
    always were; since #398 they are where the minimap draws the marker for the
    graph move's take-off and landing, which the ``_vx``/``_vy`` fields carry in
    virtual px.
    """

    symptom: str
    reflex_attempt: int
    abandon_count: int
    suspected_movement: str | None
    suspected_start_x: int | None
    suspected_start_y: int | None
    suspected_end_x: int | None
    suspected_end_y: int | None
    suspected_start_vx: float | None
    suspected_start_vy: float | None
    suspected_end_vx: float | None
    suspected_end_vy: float | None


class LadderResetPayload(TargetFields):
    """``recovery.ladder_reset``: why an engaged ladder was reset."""

    reason: str


class MobOffset(TypedDict):
    """A mob's detection box from the character's feet, in client px."""

    left: int
    top: int
    right: int
    bottom: int


class FeetAnchor(TypedDict):
    """
    Where a ``MobOffset`` is measured from, on the screen, so a recording's video
    (the whole screen, 1:1 with client px) can place it: the character's feet in
    client px, and the client area's top left in screen px (#640). A mob's box
    on a video frame is its offset plus ``feet_x``/``feet_y`` plus
    ``client_left``/``client_top``.
    """

    feet_x: float
    feet_y: float
    client_left: int
    client_top: int


class MobsHitPayload(FeetAnchor):
    """
    ``combat.mobs_hit``: how many mobs, and which way the cast faces; since
    #638, the attack cast and each counted mob's box from the feet; since #640,
    the ``FeetAnchor`` fields; since #699, ``frame_at``.
    """

    mob_count: int
    direction: str | None
    attack: str
    mobs: list[MobOffset]
    #: The decision's frame's ``captured_at`` (``time.monotonic()``, seconds):
    #: the clock of ``key.down``'s ``t``.
    frame_at: float
    #: Since #706, the Correlation ID of the ``combat.in_reach`` this cast is
    #: the first of, or None when its run of reach had a cast already. It is
    #: this cast's own Correlation ID.
    in_reach: str | None
    #: Since #706, the Correlation ID of the ``combat.in_sight`` this cast is
    #: the first of, or None when its run of sight had a cast already.
    in_sight: str | None


class InReachPayload(FeetAnchor):
    """
    ``combat.in_reach``: the attack that could be chosen, the mobs it would
    hit, and when the Observation's frame was captured.
    """

    attack: str
    mob_count: int
    #: The Observation's frame's ``captured_at`` (``time.monotonic()``,
    #: seconds): the clock of ``key.down``'s ``t``.
    frame_at: float


class InSightPayload(TypedDict):
    """
    ``combat.in_sight``: how many mobs the Observation showed, and when its
    frame was captured.
    """

    mobs: int
    #: The Observation's frame's ``captured_at`` (``time.monotonic()``,
    #: seconds).
    frame_at: float


class LookedPayload(TypedDict):
    """
    ``combat.looked`` (retired since #711): when the frame was captured, and how
    many mobs it held. Kept so older Sessions' records still have their shape.
    """

    #: The frame's ``captured_at`` (``time.monotonic()``, seconds).
    frame_at: float
    #: How many mobs the detection found on it.
    mobs: int


class PartialReachPayload(FeetAnchor):
    """
    ``combat.partial_reach``: the weapon-based attack, and the boxes from the
    feet of the mobs in one of its swings and out of its reach; since #640, the
    ``FeetAnchor`` fields.
    """

    attack: str
    mobs: list[MobOffset]


class InventoryCleanupPayload(TypedDict):
    """``inventory.cleanup_started``: how the character is getting to town."""

    method: str


class InventoryMilestonePayload(TypedDict):
    """Every other ``inventory.*`` event: whose trip this is."""

    ign: str


class RebuffPayload(TypedDict):
    """Every ``rebuff.*`` event: which member emitted it."""

    ign: str


class ChatLinePayload(TypedDict):
    """
    ``chat.gm_line``: what the line says, and where it was drawn.

    ``text`` is None when the line's text couldn't be read in full: the line's
    image goes to Discord instead, not into the record.
    """

    kind: str
    text: str | None
    row_top: int


class LineAddressedPayload(TypedDict):
    """
    ``chat.line_addressed``: the line's place in the conversation, its kind, and
    its address (``gm``, ``must`` or ``judge``). Never who wrote it, or what.
    """

    seq: int
    kind: str
    address: str


class ReplySentPayload(TypedDict):
    """
    ``chat.reply_sent``: the last line the reply answers (``seq``), the channel
    and length of the reply, how long the model took (``model_ms``), and how
    long the reply then waited for the read delay to end (``wait_ms``, 0 when
    the model took longer than the delay).
    """

    seq: int
    channel: str
    chars: int
    model_ms: int
    wait_ms: int


class ReplySilentPayload(TypedDict):
    """``chat.reply_silent``: the last line left unanswered, and its burst's
    address: a ``must`` or ``gm`` silence is the model ignoring the rules."""

    seq: int
    address: str


class ReplyFailedPayload(TypedDict):
    """
    ``chat.reply_failed``: the last line left unanswered, and why, as one word
    (``model_timeout``, ``model_error``, ``model_refused``, ``rejected``,
    ``no_target``, ``nothing_read``, ``replies_off``). The full reason is in the
    log, which may quote what was said; this never does.
    """

    seq: int
    reason: str


class ReplyLimitedPayload(TypedDict):
    """``chat.reply_limited``: the model calls made in the window, at the limit."""

    calls_in_window: int


class RepliesToggledPayload(TypedDict):
    """
    ``chat.replies_toggled``: whether automatic replies are now on, and which
    Discord command did it: ``discord_replies`` for ``REPLIES``,
    ``discord_write`` for the ``WRITE`` that implies it.
    """

    on: bool
    source: str


class PlanStartedPayload(TypedDict):
    """
    ``movement.plan_started``: the Movement Plan being shipped, and from where to
    where.

    Each of ``components`` is ``[movement_type, length]``, ``movement_type``
    being the ``MovementTypes`` member name, with the meaning it always had:
    for a walk or a climb, ``length`` in minimap (canvas) px, not time; for a
    gesture (``JUMP*``, ``TELEPORT_*``, ``ENTER_PORTAL``), how many: 1 per jump
    or portal, the casts for a teleport. ``components_v`` is ``[movement_type,
    length]`` with every ``length`` measured in virtual px, to 0.1, gestures
    included (#396). ``from_vx``/``from_vy`` is the virtual position the Path was
    planned from, ``target_vx``/``target_vy`` the virtual target; ``from_x``,
    ``from_y``, ``target_x`` and ``target_y`` are their canvas-px equivalents
    through the minimap transform (the marker's pixel, as the minimap reads
    it).

    Since #699, ``from_*`` is the position read the Path was really planned
    from, and ``read_at`` the capture time (``time.monotonic()``, seconds) of
    that read's frame. Before it, ``from_*`` was the last position read when
    the plan was sent, which could be a read newer than the Path's, and there
    was no ``read_at``.

    ``transitions`` is one entry per component, in order (#12): ``{"narrow",
    "edge_departure", "grabs_rope", "start", "end"}``, the precision flags the
    Plan was built with and the transition's virtual take-off and landing
    (``[vx, vy]``, to 0.1; None for a component built by hand). It is what lets
    an analyzer tell a precision movement from the Session alone. A Session
    recorded before #12 has none.
    """

    components: list[list[Any]]
    components_v: list[list[Any]]
    transitions: list[dict[str, Any]]
    from_x: int
    from_y: int
    target_x: int
    target_y: int
    from_vx: float
    from_vy: float
    target_vx: float
    target_vy: float
    read_at: float


class TargetReachedPayload(TypedDict):
    """
    ``movement.target_reached``: the target, and how far off the character was.

    ``target_x``, ``target_y`` and ``distance`` are in minimap (canvas) px.
    ``target_vx``/``target_vy`` is the target in virtual px, ``vx``/``vy`` the
    character's virtual position and ``virtual_distance`` between the two;
    each is None when the arrival wasn't judged with one. Since #398 the
    rotation judges arrival in virtual px, and the canvas fields are where the
    minimap draws the marker for each.
    """

    target_x: int
    target_y: int
    distance: float
    target_vx: float | None
    target_vy: float | None
    vx: float | None
    vy: float | None
    virtual_distance: float | None


class AreaSetPayload(TypedDict):
    """
    ``rotation.area_set``: the map, the rectangle in virtual px, and the area's
    name, None for one drawn and not saved. ``origin`` is ``"profile"`` when the
    profile's ``hunting_area`` named it, ``"window"`` when it was chosen in the
    launch window.
    """

    map_id: int
    left: int
    top: int
    right: int
    bottom: int
    name: str | None
    origin: str


class DestinationTargetPayload(TypedDict):
    """
    ``destination.target``: ``why`` the character goes there (``"mobs"``,
    ``"look_around"``, ``"abandon"``, ``"crowded_out"`` or ``"claimed"``);
    the spot, ``x`` and ``y`` in virtual px; ``mobs``, the feet of the mobs it
    aims at, ``[x, y]`` in virtual px to 0.1; ``facing``, ``"left"`` or
    ``"right"`` to arrive facing, None when no side is aimed; ``score``, the
    source's score of the spot (``hunting_area``: mobs reached per second of
    travel), None when it scores none; and ``frame_at``, when the frame the
    Target was decided on was captured (``time.monotonic()``), None when no
    Observation was made yet.
    """

    why: str
    x: float
    y: float
    mobs: list[list[float]]
    facing: str | None
    score: float | None
    frame_at: float | None


class AreaWatchPayload(TypedDict):
    """
    ``area.player_settled``, ``area.player_left`` and ``area.stand_by``: how
    many other players were inside the area on the last read, and the share of
    its cells nobody is near. Counts only: no name, no position.
    """

    inside: int
    free_share: float


class StateSnapshotPayload(TypedDict):
    """
    ``state.snapshot``: every field is None while its value is unknown.

    ``x``/``y`` and ``target_x``/``target_y`` are minimap (canvas) px, as they
    always were; since #398 they are where the minimap draws the marker for the
    virtual position and target, which ``vx``/``vy`` and
    ``target_vx``/``target_vy`` carry.
    """

    x: int | None
    y: int | None
    target_x: int | None
    target_y: int | None
    on_screen_x: int | None
    on_screen_y: int | None
    vx: float | None
    vy: float | None
    target_vx: float | None
    target_vy: float | None


class PositionReadPayload(TypedDict):
    """
    ``position.read``: what the read gave, and what each read said
    (`maple.screen.position.Fusion`). Positions are in virtual px; a field is
    None when its read didn't give it.

    ``status`` is the Reading's status value (``read`` or ``unsure``);
    ``source`` is ``fused`` or ``coarse``, None unless read. ``found`` counts the
    characters found on screen, ``near`` those within the window around the
    minimap's position;
    ``by_tag`` says the finder could tell ours apart by its name tag (or, on a
    map whose model has ``MyCharacter``, by that class: #680, and ``detail``
    says which chose it), so only a character marked ours could be chosen;
    ``own_elsewhere`` that a character marked ours was found outside the
    window. ``detail`` is why, as the Reading says it.
    """

    status: str
    source: str | None
    x: float | None
    y: float | None
    minimap_x: int | None
    minimap_y: int | None
    camera_x: int | None
    camera_y: int | None
    found: int
    near: int
    by_tag: bool
    own_elsewhere: bool
    detail: str


class PositionOnScreenPayload(TypedDict):
    """
    ``position.on_screen``: our character's box on the client, in client px,
    and which path found it (#680; once per Observation since #706,
    `maple.decision_makers.perception.on_screen_box`).

    ``source`` is ``fused`` when the box is the one the position fusion chose
    on a `fused` read, ``detection`` when the detection model's fallback
    (`Character.get_onscreen_position`) found it, None when neither did, and
    the box's fields are None. ``detail`` is why the fusion's box wasn't
    served: the position read's detail, empty when it was.
    """

    source: str | None
    x1: int | None
    y1: int | None
    x2: int | None
    y2: int | None
    detail: str


class PerceptionRatePayload(TypedDict):
    """
    ``perception.rate``: the Observations published in about a second.
    Times are in ms, rounded to the ms.
    """

    #: How many Observations were published.
    observations: int
    #: The time between each one's frame and the one before's
    #: (``captured_at``), in order.
    gaps_ms: list[int]
    #: How long making one took (the capture, the models and the readers): the
    #: median and the longest.
    pass_median_ms: float
    pass_max_ms: float
    #: How old each one's frame was when it was published: the median and the
    #: oldest.
    age_median_ms: float
    age_max_ms: float
    #: How many showed a mob.
    with_mobs: int
    #: How long each stage of making one took, by stage, in the order made:
    #: `capture`, then `perceive`'s `minimap`, `chat`, `camera`, `position`
    #: (the rest of the position read: the character finder and its model),
    #: `on_screen` and `mobs` (#721). The median and the longest.
    stage_median_ms: dict[str, float]
    stage_max_ms: dict[str, float]
    #: What kept one from being made at once and published as soon as made:
    #: `worker`, a pass already running in the worker (the task's, or a
    #: refresh's), and `loop`, the event loop busy when it was done. The
    #: median and the longest. A gap is about a pass and these.
    wait_median_ms: dict[str, float]
    wait_max_ms: dict[str, float]


#: The ``MovementTypes`` names whose ``components`` length is a distance; every
#: other component's is a count.
_TRAVEL = ("WALK_", "CLIMB_")


def plan_started_payload(
    movements: Iterable[Any],
    position: Sequence[Any],
    target: Sequence[Any],
    *,
    virtual_position: Sequence[Any],
    virtual_target: Sequence[Any],
    scale: float,
    read_at: float,
) -> PlanStartedPayload:
    """
    :param movements: ``_MovementComponent``s, each with ``movement_type`` and
        ``length`` (virtual px).
    :param position: The position the Path was planned from, canvas px.
    :param target: The target, canvas px.
    :param virtual_position: The virtual position the Path was planned from.
    :param virtual_target: The virtual target it was planned to.
    :param scale: Virtual px per canvas px, for ``components``' lengths.
    :param read_at: When the frame of the read the Path was planned from was
        captured (``time.monotonic()``).
    """
    movements_list = list(movements)
    moves = [
        (
            getattr(m.movement_type, "name", str(m.movement_type)),
            float(m.length),
            int(getattr(m, "casts", 1)),
        )
        for m in movements_list
    ]
    return {
        "components": [
            [name, round(length / scale) if name.startswith(_TRAVEL) else casts]
            for name, length, casts in moves
        ],
        "components_v": [[name, round(length, 1)] for name, length, _ in moves],
        "transitions": [_transition(m) for m in movements_list],
        "from_x": int(position[0]),
        "from_y": int(position[1]),
        "target_x": int(target[0]),
        "target_y": int(target[1]),
        "from_vx": round(float(virtual_position[0]), 1),
        "from_vy": round(float(virtual_position[1]), 1),
        "target_vx": round(float(virtual_target[0]), 1),
        "target_vy": round(float(virtual_target[1]), 1),
        "read_at": float(read_at),
    }


def _transition(component: object) -> dict[str, Any]:
    """One component's precision flags and virtual take-off and landing."""

    def point(value: Sequence[Any] | None) -> list[float] | None:
        return None if value is None else [round(float(v), 1) for v in value[:2]]

    return {
        "narrow": bool(getattr(component, "narrow", False)),
        "edge_departure": bool(getattr(component, "edge_departure", False)),
        "grabs_rope": bool(getattr(component, "grabs_rope", False)),
        "start": point(getattr(component, "start", None)),
        "end": point(getattr(component, "end", None)),
    }


def target_reached_payload(
    position: Sequence[Any],
    target: Sequence[Any],
    *,
    virtual_position: Sequence[Any] | None = None,
    virtual_target: Sequence[Any] | None = None,
) -> TargetReachedPayload:
    """
    :param position: The character's position, canvas px.
    :param target: The target it was judged to have reached, canvas px.
    :param virtual_position: The character's virtual position, when known.
    :param virtual_target: The target in virtual px, when known.
    """
    virtual_distance = None
    if virtual_position is not None and virtual_target is not None:
        virtual_distance = round(float(math.dist(virtual_position, virtual_target)), 1)
    return {
        "target_x": int(target[0]),
        "target_y": int(target[1]),
        "distance": float(math.dist(position, target)),
        "target_vx": _rounded(virtual_target, 0),
        "target_vy": _rounded(virtual_target, 1),
        "vx": _rounded(virtual_position, 0),
        "vy": _rounded(virtual_position, 1),
        "virtual_distance": virtual_distance,
    }


def _rounded(point: Sequence[Any] | None, axis: int) -> float | None:
    return None if point is None else round(float(point[axis]), 1)


def _as_int(value: SupportsInt | None) -> int | None:
    return None if value is None else int(value)


def state_snapshot_payload(
    position: Sequence[Any] | None,
    target: Sequence[Any] | None,
    on_screen: Sequence[Any] | None,
    *,
    virtual_position: Sequence[Any] | None = None,
    virtual_target: Sequence[Any] | None = None,
) -> StateSnapshotPayload:
    """
    :param position: The minimap (canvas px) position, or None if unknown.
    :param target: The rotation's target in canvas px, or None if unknown.
    :param on_screen: The character's on-screen box ``(x1, y1, x2, y2)``, or None
        if unknown; reported as its centre.
    :param virtual_position: The virtual position, or None if unknown.
    :param virtual_target: The target in virtual px, or None if unknown.
    """
    on_screen_x = on_screen_y = None
    if on_screen is not None:
        x1, y1, x2, y2 = on_screen
        on_screen_x, on_screen_y = int((x1 + x2) / 2), int((y1 + y2) / 2)
    return {
        "x": _as_int(position[0]) if position is not None else None,
        "y": _as_int(position[1]) if position is not None else None,
        "target_x": _as_int(target[0]) if target is not None else None,
        "target_y": _as_int(target[1]) if target is not None else None,
        "on_screen_x": on_screen_x,
        "on_screen_y": on_screen_y,
        "vx": _rounded(virtual_position, 0),
        "vy": _rounded(virtual_position, 1),
        "target_vx": _rounded(virtual_target, 0),
        "target_vy": _rounded(virtual_target, 1),
    }


class PilotReplannedPayload(TypedDict):
    """
    ``pilot.replanned``: why the Pilot planned, from where, to where, and how
    long the plan took (#709). Positions are virtual px, ``[x, y]`` to 0.1.
    """

    #: ``target``, ``off_path``, ``move_ended``, ``resumed`` or ``recovery``.
    reason: str
    #: When the frame of the Observation it planned on was captured
    #: (``time.monotonic()``).
    frame_at: float
    #: Where the Path starts: the position it planned from.
    start: list[float]
    #: The target's point.
    target: list[float]
    #: How long planning took, in ms: the Path's search and its Movement Plan.
    plan_ms: float
    #: Whether a Path joins them.
    found: bool


class PilotKeysPayload(TypedDict):
    """
    ``pilot.keys``: the Pilot's Desired Keys changed (#709). Positions are
    virtual px, ``[x, y]`` to 0.1.
    """

    #: The direction keys it asks to be down, sorted; empty to stand.
    keys: list[str]
    #: When the frame of the Observation it decided on was captured
    #: (``time.monotonic()``).
    frame_at: float
    #: Where the character was on that frame.
    position: list[float]
    #: The target's point, the spot it heads for.
    spot: list[float]
