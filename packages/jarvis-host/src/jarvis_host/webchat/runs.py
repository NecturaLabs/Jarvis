"""A request's events, as its work tells them to `jarvis-web` and as a restart left them.

The program numbers them, keeps them in the service's own `runs/` folder and hands them to every
page that follows the request (`host-rs/web/src/runs/`).
"""

import json
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from jarvis_host.webchat.chaterrors import MAINTENANCE
from jarvis_host.webchat.wire import clean_todos

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from jarvis_host.webchat.web_state import WebTurn


def state_folder(root: Path) -> Path:
    """Return a web profile's Jarvis state folder, as its sandboxed agent sees it."""
    return root / "state" / "jarvis"


def transcript_folder(root: Path) -> Path:
    """Return where a web profile's session transcripts are kept, the desktop's layout."""
    return state_folder(root) / "transcripts"


class Run:
    """One request's events. The program numbers them, keeps them and hands them to its pages."""

    def __init__(self, say: Callable[..., None], profile: str, meta: dict[str, Any]) -> None:
        """Tell the events of the request that `meta` was kept with to `say`."""
        self.profile = profile
        self.chat: str = meta["chat"]
        self.request: str = meta["request"]
        self.title: str = meta["title"]
        self.words: str = meta["display"]  # what the request said
        self.started_at: float = meta["started_at"]
        self.failure = ""  # what kind of error ended it, for the log
        self.before: Path | None = None  # the events up to a restart, if one cut it
        self._say = say

    def emit(self, kind: str, /, **values: object) -> None:
        """Make the next event, and note when it says that no model answered."""
        said = str(values.get("text", "")).split("\n\n") if kind == "done" else []
        if any(part.endswith(MAINTENANCE) for part in said):  # notes may stand around it
            self.failure = "ModelError"  # no model answered: the reply only says so
        if kind == "draft" or (kind == "text" and values.get("accepted") is not True):
            # It keeps its number, but nothing that may be replaced is replayed as prose.
            kind, values = "progress", dict[str, object](phase="generating")
        self._say("event", kind=kind, values=values)

    def restore_turn(self, turn: WebTurn) -> None:
        """Carry the steps and the todo list into a restarted worker's eventual reply."""
        for event in _events(self.before):
            if event.get("type") in {"step", "compacted", "resumed"}:
                turn.steps.observe(event)
            elif event.get("type") == "todos":
                turn.todos = clean_todos(event.get("todos"))


def event_line(payload: dict[str, object]) -> bytes:
    """Write one event as a page reads it (`contracts/messages.json`)."""
    return json.dumps(payload, ensure_ascii=False).encode() + b"\n"


def _events(file: Path | None) -> Iterator[dict[str, Any]]:
    """Yield each numbered event in a run's file, skipping damaged lines."""
    try:
        lines = [] if file is None else file.read_bytes().split(b"\n")
    except OSError:
        return
    for line in lines[:-1]:  # what follows the last newline was cut in the middle by a crash
        with suppress(ValueError):
            event = json.loads(line)
            if isinstance(event, dict) and type(event.get("seq")) is int:
                yield event
