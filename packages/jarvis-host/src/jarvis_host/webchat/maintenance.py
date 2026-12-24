"""Whether Jarvis Web is closed for maintenance.

Everyone but its owners is then turned away in words, on the page and in the terminal client, while
the owner goes on working with it. The switch is a file beside the site's other state, looked for at
each request: turning it needs no restart, and it stays through one.
"""

from typing import TYPE_CHECKING, Final

from jarvis import contract

if TYPE_CHECKING:
    from pathlib import Path

FILE: Final = "maintenance"
WORDS: str = contract.TEXTS["service"]["maintenance"]


def on(root: Path) -> bool:
    """Whether the site whose state is in `root` is closed.

    It is while the file is there, whatever it is, and when nobody can look for it.
    """
    try:
        (root / FILE).lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def switch(root: Path, *, closed: bool) -> bool:
    """Close or open the site, and return whether that changed anything."""
    if on(root) == closed:
        return False
    if closed:
        (root / FILE).touch(mode=0o600)
    else:
        (root / FILE).unlink(missing_ok=True)
    return True
