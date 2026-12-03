"""
The game client: the keys its chat takes. Its window's handle is the generic
Bot's, `botting.core.HANDLE`; what it shows is the latest Observation's
(`perception`, #706).
"""

from typing import Any

from botting.core import Key, Provider


class ClientProvider(Provider):
    """
    Serves `CHAT_KEYS`.

    Bot-level: the Bot reads the chat keys when it is built, so a malformed
    binding refuses the start.
    """

    bot_level = True

    def __init__(
        self,
        *args: Any,  # noqa: ANN401 - Provider's own
        chat_keys: dict[str, str],
        **settings: object,
    ) -> None:
        """
        :param chat_keys: Every chat channel's key (`startup_chat_keys`).
        """
        super().__init__(*args, **settings)
        self.chat_keys = chat_keys

    def setup(self) -> None:
        self.register(CHAT_KEYS, lambda: self.chat_keys)


#: Every chat channel's key, read once from the keybindings at start.
CHAT_KEYS: Key[dict[str, str]] = Key("chat_keys", ClientProvider)
