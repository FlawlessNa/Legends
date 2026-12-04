"""
How the Pilot hits (#710, spec #705 § "3 · Decision", step 3): which attack an
Observation offers, what it records about the mobs it sees, and the cast it
sends. MobsHitting's logic, folded into the Pilot as a part of it, as
`MovementRecovery` is.

**An Observation offers an attack** when the first of the profile's `attacks`
with at least its `min_mobs` in reach on a side fires (`attack_choice.choose`),
the reach placed on screen down to the chat's top (the Observation's play
area), and the character is neither on a rope nor in the air. A profile with no
`attacks` offers none: the Pilot moves and never casts.

**Each look records** when an attack first became possible (`combat.in_reach`)
and when a mob was first on screen (`combat.in_sight`), after a look without,
and the cast it leads to names both (`combat.mobs_hit`, with its frame's
`frame_at`), so a run measures the reaction. A look that casts nothing is
`combat.looked`, with `combat.partial_reach` at most once a second.

**The cast** is `cast_skill_compiler`, compiled at dispatch, capped at twice the
skill's cast time plus a second (`send_cast`). Its facing tap reads the facing
the Held-Keys Ledger keeps, which is the one Main Process publishes, and
presses nothing when the character already faces the chosen side.

Everything here runs on the Engine's loop, from the Observation and the keys
the Pilot reads: nothing of it is touched from the Pilot's planning worker.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from botting import PARENT_LOG, controller
from botting.core import StartupRefused
from maple.actions.skills_related_v2 import cast_skill_compiler
from maple.model.characters.placed_reach import Placement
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
from .providers import ATTACKS, CHAT_READER, FACING, ON_SCREEN_POSITION, Attack

if TYPE_CHECKING:
    from botting.core import DecisionMaker

    from .perception import Observation

logger = logging.getLogger(f"{PARENT_LOG}.{__name__}")

#: Seconds between two `combat.partial_reach` events, at least.
PARTIAL_REACH_EVERY = 1.0


@dataclass(frozen=True)
class Offer:
    """
    The attack an Observation offers, and where its reach was placed.

    :ivar choice: The attack, its side and the mobs it counts.
    :ivar where: The reach's placement on the Observation's frame.
    :ivar frame_at: When that frame was captured.
    """

    choice: Choice
    where: Placement
    frame_at: float


class Hitting:
    """
    The Pilot's hitting: the attack each Observation offers, and its cast. The
    module docstring has the rules.
    """

    def __init__(
        self, decision_maker: DecisionMaker, clock: Callable[[], float]
    ) -> None:
        """
        :param decision_maker: The Pilot: what is read, peeked and emitted
            through.
        :param clock: Seconds, monotonic: spaces the `combat.partial_reach`
            events.
        """
        self._dm = decision_maker
        self._clock = clock
        #: The profile's attacks, in order; none when it lists none. Set by
        #: `setup()`.
        self.attacks: tuple[Attack, ...] = ()
        #: When `combat.partial_reach` was last emitted.
        self._partial_at = -math.inf
        #: Whether a client size with no known play area was logged: once per
        #: Session.
        self._no_play_area_logged = False
        #: The runs of looks that saw an attack to choose, and a mob on screen.
        self._reach_run = _Run()
        self._sight_run = _Run()

    def setup(self) -> None:
        """
        :raises StartupRefused: the profile lists attacks, and the Bot has no
            chat reader, which places the chat a reach stops at.
        """
        self.attacks = self._dm.read(ATTACKS) or ()
        if self.attacks and self._dm.read(CHAT_READER) is None:
            raise StartupRefused(
                f"{self._dm} reaches down to the chat, and has no reader."
            )

    def look(self, observation: Observation, *, free: bool) -> Offer | None:
        """
        The attack `observation` offers, recorded as the module docstring says.

        :param free: Whether the character can cast: neither on a rope nor in
            the air. When not, mobs are in sight and none is in reach.
        :return: The attack to cast; None for none.
        """
        if not self.attacks:
            return None
        correlation_id = self._dm.correlation_id
        if self._sight_run.look(bool(observation.mobs), correlation_id):
            self._dm.emit(COMBAT_IN_SIGHT, _sight(observation))
        where = self._placement(observation) if free else None
        if where is None:
            self._reach_run.look(False, correlation_id)
            return None
        mobs = [mob.box for mob in observation.mobs]
        choice = choose(self.attacks, mobs, where, self._dm.read(FACING))
        if self._reach_run.look(choice is not None, correlation_id):
            assert choice is not None, "a run of reach starts with a choice"
            self._dm.emit(COMBAT_IN_REACH, _reach(choice, where, observation))
        if choice is None:
            looked: LookedPayload = {
                "frame_at": observation.captured_at,
                "mobs": len(mobs),
            }
            self._dm.emit(COMBAT_LOOKED, looked)
            self._report_partial(mobs, where, observation.frame.origin)
            return None
        return Offer(choice, where, observation.captured_at)

    def hit(
        self, offer: Offer, origin: tuple[int, int], handle: int
    ) -> tuple[Callable[..., Any], tuple[Any, ...]]:
        """
        Record the cast of `offer` (`combat.mobs_hit`), and give its procedure
        and arguments for the Action that sends it.

        :param origin: Where the client's top left is on the screen.
        :param handle: The client window.
        """
        choice, where = offer.choice, offer.where
        hit: MobsHitPayload = {
            "mob_count": len(choice.mobs),
            "direction": choice.direction,
            "attack": choice.attack.skill.name,
            "mobs": [_offset(where, mob) for mob in choice.mobs],
            "frame_at": offer.frame_at,
            "in_reach": self._reach_run.take(),
            "in_sight": self._sight_run.take(),
            **_anchor(where, origin),
        }
        self._dm.emit(COMBAT_MOBS_HIT, hit)
        compiler = functools.partial(
            cast_skill_compiler,
            handle=handle,
            ign=self._dm.data.ign,
            skill=choice.attack.skill,
            direction=choice.direction,
            # The key records of the cast carry this decision's id (#538).
            correlation_id=self._dm.correlation_id,
        )
        # The sequence runs for the skill's cast time by construction, plus a
        # short facing prelude: doubled, and a second more, is its cap.
        timeout = 2 * choice.attack.skill.animation_time + 1.0
        return send_cast, (handle, compiler, timeout)

    def _placement(self, observation: Observation) -> Placement | None:
        """
        Where a reach goes on this Observation, down to the chat's top (its
        play area), from the character's box, or the last one found when it
        has none; None with no box, or, logged once per Session, when the
        client's size has no known play area to scale it by.
        """
        on_screen = observation.on_screen or self._dm.peek(ON_SCREEN_POSITION)
        if not on_screen:
            return None
        client_size = observation.client_size
        play_area = play_area_size(client_size)
        if play_area is None:
            if not self._no_play_area_logged:
                self._no_play_area_logged = True
                logger.warning(
                    "%s casts nothing: a client of %s has no known play area, so "
                    "no reach can be placed on it (camera.PLAY_AREAS).",
                    self._dm,
                    client_size,
                )
            return None
        return Placement.on_screen(
            on_screen, client_size, play_area, observation.play_area.bottom
        )

    def _report_partial(
        self, mobs: list[ClientBox], where: Placement, origin: tuple[int, int]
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
        self._dm.emit(COMBAT_PARTIAL_REACH, payload)


async def send_cast(handle: int, compiler: Callable[..., Any], timeout: float) -> None:
    """
    The cast's procedure, in Main Process: compiled at dispatch (so it sees this
    client's held keys and facing, inside the focus lock), and capped at
    `timeout` seconds.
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


class _Run:
    """
    A run of looks that each saw something (an attack to choose, a mob on
    screen): its first look's Correlation ID, until a cast takes it.
    """

    def __init__(self) -> None:
        #: Whether the last look saw it.
        self.seeing = False
        #: The run's first look's Correlation ID, until a cast takes it.
        self.started: str | None = None

    def look(self, sees: bool, correlation_id: str | None) -> bool:
        """
        One look: whether it starts a run, seeing what the last one did not.
        The run is then this look's.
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
