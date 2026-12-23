"""Why Jarvis Web takes no request now, or ends one."""

import sqlite3
from contextlib import contextmanager
from typing import TYPE_CHECKING

from jarvis.agent.constants import MAINTENANCE
from jarvis_host.webchat.weblog import run_failed

if TYPE_CHECKING:
    from collections.abc import Generator

    from jarvis_host.webchat.chat import _Ticket
    from jarvis_host.webchat.runs import Run


BUSY = "You already have a request in line, or the line is full. Try again shortly."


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


@contextmanager
def end_told(run: Run, ticket: _Ticket) -> Generator[None]:
    """Tell the page how a request ended that did not get to say so itself."""
    try:
        yield
    except ChatStoppedError:
        run.emit("stopped", **({"saved": True} if ticket.kept else {}))
    except ChatBusyError as exc:
        run_failed(run, exc)
        run.emit("error", error=BUSY)
    except sqlite3.Error as exc:
        run_failed(run, exc)
        run.emit("error", error="Could not save this reply. Try again.")
    except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - logged and told
        run_failed(run, exc)
        run.emit("error", error=MAINTENANCE)
