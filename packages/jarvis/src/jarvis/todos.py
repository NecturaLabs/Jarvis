"""The chat's todo list: `todo_write` keeps it, the window shows it above the input.

The list belongs to the conversation: `/compact` leaves it, `/clear` and a resumed conversation
start it empty (the registry's resets). The operation changes nothing outside the chat, so it is
`safe`; it is offered only where the list is shown: the chat window (`jarvis chat`) and an ACP
client (`jarvis acp`, as the session's plan), never by voice.
"""

import threading
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from jarvis.jsonutil import objs
from jarvis.operations import Operation, OperationError, Result, one_line

if TYPE_CHECKING:
    from collections.abc import Callable

NAME = "todo_write"
MAX_ITEMS = 20


class Status(StrEnum):
    """Where a task stands."""

    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"


@dataclass(frozen=True, slots=True)
class Todo:
    """One task of the list."""

    content: str
    status: Status


class TodoList:
    """The conversation's tasks. A window subscribes to hear of each change (from any thread)."""

    def __init__(self) -> None:
        """Start empty."""
        super().__init__()
        self._lock = threading.Lock()
        self._items: tuple[Todo, ...] = ()
        self._listeners: list[Callable[[tuple[Todo, ...]], None]] = []

    @property
    def items(self) -> tuple[Todo, ...]:
        """The tasks now, in order."""
        with self._lock:
            return self._items

    def subscribe(self, listener: Callable[[tuple[Todo, ...]], None]) -> None:
        """Call `listener` with the whole list after every change."""
        with self._lock:
            self._listeners.append(listener)

    def replace(self, items: tuple[Todo, ...]) -> None:
        """Make `items` the list, and tell the listeners."""
        with self._lock:
            self._items = items
            listeners = list(self._listeners)
        for listener in listeners:
            listener(items)

    def clear(self) -> None:
        """Empty the list (a new conversation)."""
        if self._items:
            self.replace(())


def progress(items: tuple[Todo, ...]) -> str:
    """Return where the list stands in words: "4 tasks: 2 done, 1 in progress and 1 still to do"."""
    if not items:
        return "The todo list is cleared."
    counts = {status: sum(1 for item in items if item.status is status) for status in Status}
    parts = [
        f"{counts[Status.COMPLETED]} done",
        f"{counts[Status.IN_PROGRESS]} in progress",
        f"{counts[Status.PENDING]} still to do",
    ]
    standing = f"{', '.join(parts[:-1])} and {parts[-1]}"
    return (
        f"The todo list is updated: {len(items)} task{'' if len(items) == 1 else 's'}, "
        f"{standing}. The owner already sees the list in the chat, so don't read it out."
    )


ABOUT = (
    "Keep a todo list for multi-step work, shown to the owner in the chat. Send the whole list "
    "each call; an empty list clears it."
)


def _status(value: object) -> Status:
    try:
        return Status(str(value))
    except ValueError:
        msg = (
            "every task needs a status: pending, in_progress or completed. Call it again with "
            "one on each."
        )
        raise OperationError(msg) from None


def operation(todos: TodoList | None) -> Operation:
    """Return `todo_write`: the model's way to keep the conversation's todo list.

    The call replaces the list; at most `MAX_ITEMS` tasks and at most one in progress. Its text is
    the model's own, shown as data in the window.
    """

    def run(args: dict[str, object]) -> Result:
        items = tuple(
            Todo(one_line(str(row.get("content", ""))), _status(row.get("status")))
            for row in objs(args["todos"])
        )
        if any(not item.content for item in items):
            msg = "every task needs words of its own. Call it again with words on each."
            raise OperationError(msg)
        if sum(1 for item in items if item.status is Status.IN_PROGRESS) > 1:
            msg = (
                "only one task can be in_progress at a time, so the list was not changed. Call "
                "it again with one."
            )
            raise OperationError(msg)
        if todos is None:
            # The CLI keeps the rows on the current turn, with no separate window.
            completed = sum(item.status is Status.COMPLETED for item in items)
            return Result(f"{completed}/{len(items)} complete" if items else "Plan cleared")
        todos.replace(items)
        return Result(progress(items))

    return Operation(
        "todo_write",
        ABOUT
        if todos is not None
        else (
            "Update the plan for this request. Send every task each time, with at most one "
            "in progress. Mark tasks complete only after doing the work."
        ),
        {
            "type": "object",
            "properties": {
                "todos": {
                    "type": "array",
                    "maxItems": MAX_ITEMS,
                    "items": {
                        "type": "object",
                        "properties": {
                            "content": {"type": "string"},
                            "status": {"type": "string", "enum": [s.value for s in Status]},
                        },
                    },
                }
            },
            "required": ["todos"],
        },
        run,
        side_effect=False,
        spoken_summary=lambda _args: "update the todo list",
    )
