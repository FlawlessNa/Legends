"""
Where the character is on screen: its box on the client, in client pixels.

**The position fusion's box first** (#680). When the position read is
`fused`, the box is the one of the character that read chose, on the frame it
read: ours, cross-checked with the minimap (`Fusion.box`). That is the model's box
for a `MyCharacter` sighting, and our name tag's text, just under the feet,
for a tag's.

**The detection model's otherwise**, as before #680: the model's
`Character` and `MyCharacter` boxes, with the minimap and the chat hidden, and
ours picked among them (`Character.get_onscreen_position`): a `MyCharacter`
box outright, else by name tag, continuity, then confidence. Nothing checks
that box against the minimap.

Each read says which answered (`position.on_screen`).
"""

from botting.core import HANDLE, Key, Provider, StartupRefused
from botting.screen import Frame
from botting.utilities import Box
from maple.screen.chat import ChatReader
from maple.telemetry_events import POSITION_ON_SCREEN, PositionOnScreenPayload

from .character import CHARACTER
from .client import FRAME
from .map import POSITION_FUSION
from .minimap import MINIMAP_BOX, POSITION
from .screen_readers import CHAT_READER

type OnScreenBox = tuple[int, int, int, int]
"""`(x1, y1, x2, y2)` in client px."""


class OnScreenPositionProvider(Provider):
    """
    Serves `ON_SCREEN_POSITION`: our character's box on the current frame, the
    position fusion's when it is fused, the detection model's otherwise.
    `MobsHitting` created it, and sizes its skill's reach around it.
    """

    needs = (
        HANDLE,
        CHARACTER,
        FRAME,
        MINIMAP_BOX,
        CHAT_READER,
        POSITION_FUSION,
        POSITION,
    )

    #: Seconds a box is served before a read finds the character again.
    REFRESH = 0.25
    #: The detection model's acceptance threshold for the character.
    ACCEPTANCE = 0.65

    def setup(self) -> None:
        """
        :raises StartupRefused: the Bot has no chat reader, which hides the chat.
            A Bot that reads this key has one: `MobsHitting` declares it.
        """
        self._chat_reader()
        self.register(ON_SCREEN_POSITION, self._find, threshold=self.REFRESH)

    def _chat_reader(self) -> ChatReader:
        reader = self.read(CHAT_READER)
        if reader is None:
            raise StartupRefused(
                f"{self} has no chat reader: the Bot's sprites have no chat."
            )
        return reader

    def _find(self) -> OnScreenBox | None:
        """
        The character's box (x1, y1, x2, y2) on the current frame, or None when
        neither path finds it.
        """
        frame = self.read(FRAME)
        fused, why = self._fused(frame)
        if fused is not None:
            self.emit(POSITION_ON_SCREEN, on_screen_payload("fused", fused, ""))
            return fused
        found = self.read(CHARACTER).get_onscreen_position(
            frame.pixels,
            self.read(HANDLE),
            self.regions_to_hide(),
            acceptance_threshold=self.ACCEPTANCE,
        )
        source = None if found is None else "detection"
        self.emit(POSITION_ON_SCREEN, on_screen_payload(source, found, why))
        return found

    def _fused(self, frame: Frame) -> tuple[OnScreenBox | None, str]:
        """
        The box of the character the position fusion chose, clipped to the
        client, when the position read is `fused`; else None, and why not.

        The position is read as every consumer reads it (refreshed when stale),
        and its box is taken only from the fusion read that gave it.
        """
        fusion = self.read(POSITION_FUSION)
        if fusion is None:
            return None, "no position is read on this map"
        position = self.read(POSITION)
        last = fusion.last
        if last is None or last.position != position:
            return None, "the position wasn't read by the fusion"
        if last.box is None:
            value = position.value
            state = position.status.value if value is None else value.source.value
            return None, f"position {state}: {position.detail}"
        width, height = frame.client_size
        x1, y1, x2, y2 = last.box
        return (max(0, x1), max(0, y1), min(width, x2), min(height, y2)), ""

    def regions_to_hide(self) -> list[Box]:
        """
        Where a character found on screen is not ours, in client pixels: the
        minimap, as `MinimapProvider` last read it, and the chat, while the chat
        reader finds it whole. A region not read yet is left out.
        """
        regions = [self.read(MINIMAP_BOX)]
        regions.append(self._chat_reader().region(self.read(FRAME)))
        return [region for region in regions if region is not None]


def on_screen_payload(
    source: str | None, box: OnScreenBox | None, detail: str
) -> PositionOnScreenPayload:
    """`position.on_screen`'s payload."""
    x1, y1, x2, y2 = (None,) * 4 if box is None else (int(v) for v in box)
    return {
        "source": source,
        "x1": x1,
        "y1": y1,
        "x2": x2,
        "y2": y2,
        "detail": detail,
    }


#: The character's box on the client (x1, y1, x2, y2), in client pixels; None
#: when the last read did not find it.
ON_SCREEN_POSITION: Key[OnScreenBox | None] = Key(
    "on_screen_position", OnScreenPositionProvider
)
