"""How Jarvis Web looks and behaves for one account, the same in every browser it signs in to.

Only what was chosen is kept: a browser fills in the rest from its own defaults. Hands-free
listening is not here, so turning it on in one browser never opens the microphone in another.
"""

import fcntl
import os
from contextlib import contextmanager
from itertools import starmap
from typing import TYPE_CHECKING, Final

from jarvis import contract
from jarvis.statefile import StateFile

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    from jarvis_host.webchat.device_api import Reply

ROUTE: Final = "/api/preferences"
TEXTS: Final[dict[str, str]] = contract.TEXTS["accounts"]
_SWITCH: Final = (True, False)
CHOICES: Final[dict[str, tuple[str | bool, ...]]] = {
    **{name: tuple(values) for name, values in contract.CHOICES["web_setting"].items()},
    **{name: _SWITCH for name in contract.CHOICES["web_switch"] if name != "handsFree"},
}


@contextmanager
def _alone(root: Path) -> Generator[None]:
    """Hold the account's folder, so that a change by the Rust server or another thread waits."""
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        fcntl.flock(folder, fcntl.LOCK_EX)
        yield
    finally:
        os.close(folder)


def _file(root: Path) -> StateFile:
    return StateFile(root / "web-preferences.json", 1, "an account's Jarvis Web settings")


def _known(name: object, value: object) -> bool:
    # A boolean equals 0 or 1, so the type is compared too.
    return isinstance(name, str) and any(
        value == choice and type(value) is type(choice) for choice in CHOICES.get(name, ())
    )


def read(root: Path) -> dict[str, object]:
    """Return what the account chose; empty when it never chose anything."""
    saved = _file(root).read() or {}
    return {name: value for name, value in saved.items() if _known(name, value)}


def change(root: Path, chosen: object) -> dict[str, object]:
    """Keep the settings in `chosen`, leaving the others as they were, and return them all.

    Raises:
        ValueError: `chosen` is not an object of known settings and values.
    """
    if not isinstance(chosen, dict) or not all(starmap(_known, chosen.items())):
        raise ValueError
    with _alone(root):
        kept = {**read(root), **chosen}
        _file(root).write(kept)
    return kept


def reply(root: Path, body: dict[str, object], subject: str | None) -> Reply:
    """Answer the page's change to the settings of the account it showed, `subject`.

    A page left open while another account signed in still shows the first one's settings.
    """
    if body.get("subject") != subject:
        return {"error": TEXTS["account_changed"]}, 409
    try:
        return {"preferences": change(root, body.get("preferences"))}, 200
    except ValueError:
        return {"error": TEXTS["unknown_setting"]}, 400
    except OSError:
        return {"error": "Could not save your settings. Try again."}, 500
