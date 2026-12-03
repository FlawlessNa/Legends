import asyncio
import functools
import logging
import math
import multiprocessing.connection
import multiprocessing.managers
import time
from collections.abc import Callable, Sequence
from typing import Any

from botting import PARENT_LOG, controller
from botting.core import (
    ActionRequest,
    BotData,
    DecisionMaker,
    StartupRefused,
    TurnGate,
    action_name,
)
from maple.actions.skills_related_v2 import cast_skill_compiler
from maple.model.characters.placed_reach import Placement
from maple.screen.chat import CHAT
from maple.screen.minimap import MINIMAP
from maple.screen.name_tag import NAME_TAGS
from maple.screen.position.camera import play_area_size
from maple.telemetry_events import (
    COMBAT_IN_REACH,
    COMBAT_IN_SIGHT,
    COMBAT_LOOKED,
    COMBAT_MOBS_HIT,
    COMBAT_PARTIAL_REACH,
    FeetAnchor,
    InReachPayload,
    InSightPayload,
    LookedPayload,
    MobOffset,
    MobsHitPayload,
    PartialReachPayload,
)

from .attack_choice import Choice, ClientBox, choose, partial
from .perception import Observation
from .providers import (
    ATTACKS,
    CHAT_READER,
    FACING,
    HANDLE,
    MOBS,
    OBSERVATION,
    ON_SCREEN_POSITION,
    Attack,
)
from .rotation import Rotation

logger = logging.getLogger(f"{PARENT_LOG}.{__name__}")

#: Seconds between two `combat.partial_reach` events, at least.
PARTIAL_REACH_EVERY = 1.0


class MobsHitting(DecisionMaker):
    """
    Casts the first of the profile's `attacks` with at least its `min_mobs` in
    reach, facing as `facing` says, cancelling the rotation's movement for the
    cast (spec #631 § 6).

    One cast at a time, through its gate: a decision waits for the gate, takes
    the latest Observation (#706), checks the ladder, goes down the attacks with
    its mobs, then sends the cast, whose callback leaves the gate from Main
    Process once the cast is done. A decision that sends nothing leaves it
    itself.

    Each decision also tells when an attack first became possible
    (`combat.in_reach`) and when a mob was first on screen (`combat.in_sight`),
    after a decision without, so a run measures the reaction (#706).
    """

    screen_readers = (MINIMAP, CHAT, NAME_TAGS)
    #: `MOBS` is read by perception, which detects them; it stays declared so a
    #: Bot of this DecisionMaker builds the map's mobs (`MapleBot`).
    reads = (
        HANDLE,
        ATTACKS,
        FACING,
        OBSERVATION,
        MOBS,
        CHAT_READER,
        ON_SCREEN_POSITION,
    )
    cancels = (Rotation,)

    def __init__(
        self,
        metadata: multiprocessing.managers.DictProxy,
        data: BotData,
        pipe: multiprocessing.connection.Connection,
        clock: Callable[[], float] = time.monotonic,
        **kwargs: object,
    ) -> None:
        """
        :param clock: Seconds, monotonic: spaces the `combat.partial_reach`
            events.
        """
        super().__init__(metadata, data, pipe)
        #: The profile's attacks, in order. Set by `setup()`.
        self.attacks: tuple[Attack, ...]
        #: Its turn on the client. Made by `setup()`.
        self.gate: TurnGate
        self._clock = clock
        #: When `combat.partial_reach` was last emitted.
        self._partial_at = -math.inf
        #: Whether a client size with no known play area was logged: once per
        #: Session.
        self._no_play_area_logged = False
        #: The Correlation ID of the `combat.in_reach` and `combat.in_sight` of
        #: the run in progress; None when the last decision had none. The
        #: run's first cast takes them (`combat.mobs_hit`).
        self._reach_run: _Run = _Run()
        self._sight_run: _Run = _Run()

    def setup(self) -> None:
        """
        :raises StartupRefused: the Bot has no chat reader, which places the
            chat a reach stops at; or the profile has no `attacks`.
        """
        if self.read(CHAT_READER) is None:
            raise StartupRefused(f"{self} reaches down to the chat, and has no reader.")
        attacks = self.read(ATTACKS)
        if attacks is None:
            raise StartupRefused(
                f"{self} casts the profile's attacks, and it has none: list them "
                "in `attacks`, each a skill and its min_mobs, such as "
                "`attacks: [{skill: Power Strike, min_mobs: 1}]`."
            )
        self.attacks = attacks
        self.gate = TurnGate(self._proxies.instance(repr(self), "Lock"))

    def on_start(self) -> None:
        # Ensures the gate is actually free before the loop starts, no matter
        # what: a run cancelled while holding it would otherwise leave it held.
        self.gate.reset()

    def _hit_mobs(self, attack: Attack, direction: str | None) -> ActionRequest:
        """
        Builds the Action that casts `attack` at the mobs on screen.

        `direction` is the facing the cast is preluded with: the chosen side for
        a one-sided attack, None for a two-sided one.
        """
        compiler = functools.partial(
            cast_skill_compiler,
            handle=self.read(HANDLE),
            ign=self.data.ign,
            skill=attack.skill,
            direction=direction,
            # The key records of the cast carry this decision's id (#538).
            correlation_id=self.correlation_id,
        )
        return self._cast_request(compiler, attack.skill.animation_time)

    def _cast_request(self, compiler: Callable, cast_time: float) -> ActionRequest:
        """
        Wraps a dispatch-time compiler into the Action this DecisionMaker sends.

        The Action's priority, cancellation and gate handling are defined here, in
        exactly one place, whatever compiler it is handed.

        The sequence `cast_skill` builds runs for the skill's cast time by
        construction, plus a short direction prelude - so the cap is known here,
        without compiling. Doubled, as it was when it read the compiled duration.
        """
        timeout = 2 * cast_time + 1.0

        return ActionRequest(
            f"{self}",
            self._cap_duration,
            ign=self.data.ign,
            priority=2,
            cancel_tasks=[action_name(Rotation, self.data.ign)],
            block_lower_priority=True,
            callbacks=[self.gate.releaser],
            # cancels_itself=True,
            args=(self.read(HANDLE), compiler, timeout),
        )

    @staticmethod
    async def _cap_duration(
        handle: int, compiler: Callable[..., Any], timeout: float
    ) -> None:
        """
        Compiles the cast at dispatch (so it sees this client's held keys, read from
        the Held-Keys Ledger inside the focus lock) and caps how long it may run.
        """
        try:
            await asyncio.wait_for(
                controller.compile_and_send(handle, compiler), timeout=timeout
            )
        except TimeoutError:
            logger.error(
                "Skill cast on handle %s exceeded its %.2fs cap and was cancelled.",
                handle,
                timeout,
            )

    def _placement(
        self, on_screen_pos: Sequence[int], observation: Observation
    ) -> Placement | None:
        """
        Where a reach goes on this Observation, down to the chat's top (its
        play area); None, logged once per Session, when the client's size has
        no known play area to scale it by.
        """
        client_size = observation.client_size
        play_area = play_area_size(client_size)
        if play_area is None:
            if not self._no_play_area_logged:
                self._no_play_area_logged = True
                logger.warning(
                    "%s casts nothing: a client of %s has no known play area, so "
                    "no reach can be placed on it (camera.PLAY_AREAS).",
                    self,
                    client_size,
                )
            return None
        return Placement.on_screen(
            on_screen_pos, client_size, play_area, observation.play_area.bottom
        )

    def _report_partial(
        self,
        mobs: list[ClientBox],
        where: Placement,
        origin: tuple[int, int],
    ) -> None:
        """
        `combat.partial_reach`, at most once every `PARTIAL_REACH_EVERY`, when a
        mob is in one of a weapon-based attack's swings and out of its reach.
        """
        now = self._clock()
        if now - self._partial_at < PARTIAL_REACH_EVERY:
            return
        found = partial(self.attacks, mobs, where)
        if found is None:
            return
        attack, skipped = found
        self._partial_at = now
        payload: PartialReachPayload = {
            "attack": attack.skill.name,
            "mobs": [_offset(where, mob) for mob in skipped],
            **_anchor(where, origin),
        }
        self.emit(COMBAT_PARTIAL_REACH, payload)

    async def _decide(self) -> None:
        """
        Waits for the gate, then takes the latest Observation and skips a rope or
        a ladder. Then casts the first attack with at least its `min_mobs` of
        the Observation's mobs in reach on a side, facing as `facing` says.

        A cast is recorded as `combat.mobs_hit`; a decision that cast nothing as
        `combat.looked`. Both carry the frame's capture time, which the attack's
        `key.down` is measured from (#699). The first decision with an attack
        to choose, or a mob on screen, after one without, is recorded too
        (`combat.in_reach`, `combat.in_sight`), and the cast it leads to names
        it (#706).
        """
        await self.gate.enter()
        observation = self.read(OBSERVATION)
        frame_at = observation.captured_at
        if self._sight_run.look(bool(observation.mobs), self.correlation_id):
            self.emit(COMBAT_IN_SIGHT, _sight(observation))
        if observation.on_rope:
            self._reach_run.look(False, self.correlation_id)
            await self.gate.leave()
            return

        # The box of this Observation, or the last one found when it has none.
        on_screen_pos = observation.on_screen or self.peek(ON_SCREEN_POSITION)
        where = (
            None if not on_screen_pos else self._placement(on_screen_pos, observation)
        )
        if where is None:
            self._reach_run.look(False, self.correlation_id)
            await self.gate.leave()
            return

        mobs = [mob.box for mob in observation.mobs]
        choice = choose(self.attacks, mobs, where, self.read(FACING))
        if self._reach_run.look(choice is not None, self.correlation_id):
            assert choice is not None, "a run of reach starts with a choice"
            self.emit(COMBAT_IN_REACH, _reach(choice, where, observation))
        if choice is not None:
            hit: MobsHitPayload = {
                "mob_count": len(choice.mobs),
                "direction": choice.direction,
                "attack": choice.attack.skill.name,
                "mobs": [_offset(where, mob) for mob in choice.mobs],
                "frame_at": frame_at,
                "in_reach": self._reach_run.take(),
                "in_sight": self._sight_run.take(),
                **_anchor(where, observation.frame.origin),
            }
            self.emit(COMBAT_MOBS_HIT, hit)
            self.send(self._hit_mobs(choice.attack, choice.direction))
            return
        looked: LookedPayload = {"frame_at": frame_at, "mobs": len(mobs)}
        self.emit(COMBAT_LOOKED, looked)
        self._report_partial(mobs, where, observation.frame.origin)
        await self.gate.leave()


class _Run:
    """
    A run of decisions that each saw something (an attack to choose, a mob on
    screen): its first decision's Correlation ID, until a cast takes it.
    """

    def __init__(self) -> None:
        #: Whether the last decision saw it.
        self.seeing = False
        #: The run's first decision's Correlation ID, until a cast takes it.
        self.started: str | None = None

    def look(self, sees: bool, correlation_id: str | None) -> bool:
        """
        One decision: whether it starts a run, seeing what the last one did not.
        The run is then this decision's.
        """
        started = sees and not self.seeing
        if started:
            self.started = correlation_id
        elif not sees:
            self.started = None
        self.seeing = sees
        return started

    def take(self) -> str | None:
        """The run's first Correlation ID, for its first cast; None after."""
        taken, self.started = self.started, None
        return taken


def _sight(observation: Observation) -> InSightPayload:
    return {"mobs": len(observation.mobs), "frame_at": observation.captured_at}


def _reach(
    choice: Choice, where: Placement, observation: Observation
) -> InReachPayload:
    return {
        "attack": choice.attack.skill.name,
        "mob_count": len(choice.mobs),
        "frame_at": observation.captured_at,
        **_anchor(where, observation.frame.origin),
    }


def _client_box(mob: Sequence[int]) -> ClientBox:
    """A detection's `x1, y1, x2, y2` as ints: numpy's are converted here."""
    x1, y1, x2, y2 = mob
    return int(x1), int(y1), int(x2), int(y2)


def _anchor(where: Placement, origin: tuple[int, int]) -> FeetAnchor:
    """Where the offsets are from, on the screen (#640)."""
    return {
        "feet_x": round(where.feet[0], 1),
        "feet_y": round(where.feet[1], 1),
        "client_left": origin[0],
        "client_top": origin[1],
    }


def _offset(where: Placement, mob: ClientBox) -> MobOffset:
    left, top, right, bottom = where.offset(mob)
    return {"left": left, "top": top, "right": right, "bottom": bottom}
