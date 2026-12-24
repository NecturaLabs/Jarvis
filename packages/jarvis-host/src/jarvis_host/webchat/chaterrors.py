"""Why Jarvis Web takes no request now, or ends one."""

import sqlite3
from contextlib import contextmanager
from typing import TYPE_CHECKING

from jarvis import contract
from jarvis_host.webchat.weblog import run_failed

if TYPE_CHECKING:
    from collections.abc import Generator

    from jarvis_host.webchat.runs import Run
    from jarvis_host.webchat.tickets import Ticket


BUSY: str = contract.TEXTS["run"]["busy"]
MAINTENANCE: str = contract.TEXTS["service"]["maintenance"]


class ChatBusyError(Exception):
    """This profile already has a request in line or running, or the line is full."""


class ChatStoppedError(Exception):
    """The current generation was cancelled or its session ended."""


@contextmanager
def end_told(run: Run, ticket: Ticket) -> Generator[None]:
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
        run.emit("error", error=contract.TEXTS["run"]["unsaved"])
    except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - logged and told
        run_failed(run, exc)
        run.emit("error", error=MAINTENANCE)
