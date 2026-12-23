"""Which of the web filters are on (ADR 0079).

The owner of the PC switches one with `jarvisctl webchat filter`. The choice is a file in the
host's own state, read at each look-up: it needs no restart and stays through one. No page, account
or tool of Jarvis Web reaches it, and a filter without a switch is always on.
"""

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from jarvis import contract
from jarvis.files import read_text, write_atomic
from jarvis.jsonutil import obj
from jarvis_host.paths import host_state_dir

if TYPE_CHECKING:
    from pathlib import Path

FILE: Final = "web-filters.json"


@dataclass(frozen=True, slots=True)
class State:
    """A filter as the owner has it."""

    name: str
    about: str
    on: bool
    has_switch: bool


def file() -> Path:
    """Return where the choice is kept, the same however the server was started."""
    return host_state_dir() / FILE


def _chosen() -> dict[str, Any]:
    """Return what the owner chose. A file that cannot be read chose nothing."""
    try:
        return obj(json.loads(read_text(file(), links=False)))
    except OSError, ValueError, RecursionError:
        return {}


def states() -> list[State]:
    """Return every filter with its state."""
    chosen = _chosen()
    return [
        State(
            name,
            said["about"],
            not said["has_switch"] or chosen.get(name, said["on_at_first"]) is not False,
            said["has_switch"],
        )
        for name, said in contract.filters().items()
    ]


def off() -> list[str]:
    """Return the names of the filters that are switched off now."""
    return [state.name for state in states() if not state.on]


def switch(name: str, *, on: bool) -> None:
    """Switch a filter on or off.

    Raises:
        ValueError: there is no such filter, or it has no switch.
    """
    said: dict[str, str] = contract.jarvisctl()["webchat"]
    state = next((state for state in states() if state.name == name), None)
    if state is None:
        msg = said["filter_unknown"].format(name=repr(name))
        raise ValueError(msg)
    if not state.has_switch:
        msg = said["filter_fixed"].format(name=repr(name))
        raise ValueError(msg)
    write_atomic(file(), json.dumps({**_chosen(), name: on}) + "\n", 0o600)
