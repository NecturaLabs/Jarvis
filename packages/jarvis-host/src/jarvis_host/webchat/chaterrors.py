"""Why Jarvis Web takes no request now, or ends one."""


class ChatBusyError(Exception):
    """This profile already has a request in line or running, or the line is full."""


class ChatDrainingError(Exception):
    """The service is restarting and takes no new request."""


class ChatElsewhereError(ChatBusyError):
    """This profile's request is running in another chat; `chat` is that chat."""

    def __init__(self, chat: str) -> None:
        """Name the chat the profile is working in."""
        super().__init__(chat)
        self.chat = chat


class ChatStoppedError(Exception):
    """The current generation was cancelled or its session ended."""
