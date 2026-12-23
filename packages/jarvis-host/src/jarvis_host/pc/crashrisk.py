"""Whether a fullscreen window may be a game, which can crash when the windows around it change.

The window tools, `open_app` and `stop_process` leave a fullscreen game alone. A fullscreen editor
or browser takes no harm, so a window is spared unless it is known to be another program: one
whose class is that of an installed program's desktop entry that is no game's, one of Omarchy's
terminal windows, or a web app's, and that Omarchy does not tag as a game. What is not known
(a game started by a launcher, a Windows program) counts as a game.
"""

import functools
import re
import time
from typing import TYPE_CHECKING, Final, Protocol, cast

from jarvis import contract
from jarvis_host.pc.desktopapps import application_dirs, program_is_game

if TYPE_CHECKING:
    from collections.abc import Mapping

KEPT_S = 60.0  # how long what an installed program is stays known
# A window Steam or its compositor made for a game, and a Windows program's.
_GAME_CLASS: Final = re.compile(contract.DESKTOP["games"]["classes"], re.IGNORECASE)
# Omarchy's own terminal windows, and a site a Chromium browser runs as an app: both without an
# entry that names their class.
_HARMLESS_CLASS: Final = re.compile(contract.DESKTOP["games"]["harmless"])


class _Window(Protocol):
    @property
    def klass(self) -> str: ...

    @property
    def game(self) -> bool: ...


def marked_game(client: Mapping[str, object]) -> bool:
    """Whether Hyprland lists a window as a game: its content type, or Omarchy's `game` tag."""
    tags = client.get("tags")
    named = tags if isinstance(tags, list) else []
    # A `*` ends a tag that a window rule set.
    return client.get("contentType") == "game" or any(
        isinstance(tag, str) and tag.rstrip("*") == "game" for tag in cast("list[object]", named)
    )


def may_be_game(window: _Window) -> bool:
    """Whether a fullscreen `window` may be a game's: True when it is not known."""
    if window.game or not window.klass or _GAME_CLASS.fullmatch(window.klass):
        return True
    if _HARMLESS_CLASS.fullmatch(window.klass):
        return False
    return known_game(window.klass, int(time.monotonic() // KEPT_S)) is not False


@functools.lru_cache(maxsize=64)
def known_game(klass: str, _minute: int) -> bool | None:
    """Return `program_is_game`, kept for `KEPT_S`: it reads every desktop entry."""
    return program_is_game(klass, application_dirs())
