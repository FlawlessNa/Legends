"""
MapleStory's Data Keys and the Providers that serve them, one module per
Provider (ADR 0004; `docs/agents/decision-makers.md`).

**Bot-level Providers** serve what `MapleBot.child_init` finds and checks at
start, and the Bot builds them there (`Providers.add`), before any
DecisionMaker:

- `client`: the client's chat keys. The window's handle, `HANDLE`, is the
  generic Bot's (`botting.core.window`), re-exported here.
- `screen_readers`: the screen readers, and the sprites they are built on.
- `map`: the map's ID, its `WorldMap`, the game's physics, the position reader.
- `mobs`: the map's mobs, as detection looks for them.
- `character`: the character, and the buffs the profile casts.
- `skills`: the character's skills, from the client's files, for the names
  its `Skill Keys` give.
- `profile`: the profile's speed and jump stats, and its Calibration constants.

The replies switch, `REPLIES_ON`, is the generic Bot's too
(`botting.core.replies`), re-exported here.

**Assembly-built Providers** are built when a DecisionMaker reads one of their
keys:

- `perception`: the latest Observation (`OBSERVATION`, announced with
  `OBSERVATION_READY`), made from each new frame in a worker thread, and the
  frame (`FRAME`) and the character's box on screen (`ON_SCREEN_POSITION`)
  served from it (#706).
- `minimap`: the minimap's reading, and the character's virtual position,
  from the latest Observation.
- `destination`: where the rotation heads next, and the platform it is on:
  the point of the `Target` the destination source the profile's `rotation`
  names decides from each Observation (`sources/`).
  `DESTINATION` is steerable: a DecisionMaker claims it to send the character
  elsewhere (`wander`, `wander_in_area`, or `botting.core.fixed` and
  `following`).
- `pathing`: the Path to `DESTINATION`, its Movement Plan, and what the plan is
  compiled with at dispatch.
- `buffs`: the profile's buffs, as their icons show them.
- `menus`: the ability menu, with the speed and jump it shows, and the
  inventory menu.
- `status_bar`: the status bar's reading.
- `quick_slots`: the quick slots' reading.
- `chat`: the chat's new lines, and whether its log is shown.
- `other_players`: the other players' minimap markers, in virtual px.
- `hunting_area`: the Hunting Area the `hunting_area` rotation hunts, its
  stretches a Path reaches, and whether another player has settled in it;
  each None with another rotation.
- `attacks`: the profile's attacks, in order, each with its reach and
  `min_mobs`, and which way a one-sided attack faces.
"""

from botting.core import HANDLE, REPLIES_ON

from .attacks import ATTACKS, FACING, Attack, AttacksProvider, Facing
from .buffs import BUFFS_READING, BuffsProvider
from .character import BUFF_NAMES, CHARACTER, CharacterProvider
from .chat import CHAT_LINES, CHAT_SHOWN, ChatProvider
from .client import CHAT_KEYS, ClientProvider
from .destination import (
    DESTINATION,
    DESTINATION_PLATFORM,
    DestinationProvider,
    DestinationSource,
    Target,
    wander,
    wander_in_area,
)
from .hunting_area import (
    AREA_PRESENCE,
    AREA_STRETCHES,
    HUNTING_AREA,
    AreaPresence,
    HuntingAreaProvider,
    PresenceCounter,
)
from .map import GAME_PHYSICS, MAP_ID, POSITION_FUSION, WORLD_MAP, MapProvider
from .menus import (
    ABILITY_MENU,
    ABILITY_MENU_DISPLAYED,
    AVAILABLE_AP,
    CURRENT_MESOS,
    INVENTORY_MENU,
    INVENTORY_MENU_ACTIVE_TAB,
    INVENTORY_MENU_DISPLAYED,
    INVENTORY_MENU_EXTENDED,
    INVENTORY_SPACE_LEFT,
    JUMP_MULTIPLIER,
    SPEED_MULTIPLIER,
    WEAPON,
    AbilityMenuProvider,
    EquipmentMenuProvider,
    InventoryMenuProvider,
)
from .minimap import (
    MINIMAP_BOX,
    MINIMAP_READING,
    MINIMAP_SHOWN,
    POSITION,
    MinimapProvider,
    MinimapRecovery,
    PositionReader,
    position_or_unsure,
)
from .mobs import MOBS, MobsProvider
from .other_players import OTHER_PLAYERS, OtherPlayers, OtherPlayersProvider
from .pathing import (
    ACTION_DURATION,
    ALWAYS_RELEASE_KEYS,
    MOVEMENT_HANDLER,
    MOVEMENTS,
    PATH,
    MovementPlan,
    PathingProvider,
    actionable,
    pathing,
)
from .perception import (
    FRAME,
    OBSERVATION,
    OBSERVATION_READY,
    ON_SCREEN_POSITION,
    PerceptionProvider,
    fresh_observation,
)
from .profile import (
    CALIBRATION,
    INPUT_LATENCY,
    PROFILE_JUMP_MULTIPLIER,
    PROFILE_SPEED_MULTIPLIER,
    ProfileProvider,
)
from .quick_slots import QUICK_SLOTS_READING, QuickSlotsProvider
from .screen_readers import (
    BUFFS_READER,
    CHAT_READER,
    FRAME_CHECK,
    MINIMAP_READER,
    QUICK_SLOTS_READER,
    READER_SPRITES,
    STATUS_BAR_READER,
    ScreenReadersProvider,
)
from .skills import SKILLS, SkillsProvider
from .status_bar import STATUS_BAR_READING, StatusBarProvider

__all__ = [
    "ABILITY_MENU",
    "ABILITY_MENU_DISPLAYED",
    "ACTION_DURATION",
    "ALWAYS_RELEASE_KEYS",
    "AREA_PRESENCE",
    "AREA_STRETCHES",
    "ATTACKS",
    "AVAILABLE_AP",
    "BUFFS_READER",
    "BUFFS_READING",
    "BUFF_NAMES",
    "CALIBRATION",
    "CHARACTER",
    "CHAT_KEYS",
    "CHAT_LINES",
    "CHAT_READER",
    "CHAT_SHOWN",
    "CURRENT_MESOS",
    "DESTINATION",
    "DESTINATION_PLATFORM",
    "FACING",
    "FRAME",
    "FRAME_CHECK",
    "GAME_PHYSICS",
    "HANDLE",
    "HUNTING_AREA",
    "INPUT_LATENCY",
    "INVENTORY_MENU",
    "INVENTORY_MENU_ACTIVE_TAB",
    "INVENTORY_MENU_DISPLAYED",
    "INVENTORY_MENU_EXTENDED",
    "INVENTORY_SPACE_LEFT",
    "JUMP_MULTIPLIER",
    "MAP_ID",
    "MINIMAP_BOX",
    "MINIMAP_READER",
    "MINIMAP_READING",
    "MINIMAP_SHOWN",
    "MOBS",
    "MOVEMENTS",
    "MOVEMENT_HANDLER",
    "OBSERVATION",
    "OBSERVATION_READY",
    "ON_SCREEN_POSITION",
    "OTHER_PLAYERS",
    "PATH",
    "POSITION",
    "POSITION_FUSION",
    "PROFILE_JUMP_MULTIPLIER",
    "PROFILE_SPEED_MULTIPLIER",
    "QUICK_SLOTS_READER",
    "QUICK_SLOTS_READING",
    "READER_SPRITES",
    "REPLIES_ON",
    "SKILLS",
    "SPEED_MULTIPLIER",
    "STATUS_BAR_READER",
    "STATUS_BAR_READING",
    "WEAPON",
    "WORLD_MAP",
    "AbilityMenuProvider",
    "AreaPresence",
    "Attack",
    "AttacksProvider",
    "BuffsProvider",
    "CharacterProvider",
    "ChatProvider",
    "ClientProvider",
    "DestinationProvider",
    "DestinationSource",
    "EquipmentMenuProvider",
    "Facing",
    "HuntingAreaProvider",
    "InventoryMenuProvider",
    "MapProvider",
    "MinimapProvider",
    "MinimapRecovery",
    "MobsProvider",
    "MovementPlan",
    "OtherPlayers",
    "OtherPlayersProvider",
    "PathingProvider",
    "PerceptionProvider",
    "PositionReader",
    "PresenceCounter",
    "ProfileProvider",
    "QuickSlotsProvider",
    "ScreenReadersProvider",
    "SkillsProvider",
    "StatusBarProvider",
    "Target",
    "actionable",
    "fresh_observation",
    "pathing",
    "position_or_unsure",
    "wander",
    "wander_in_area",
]
