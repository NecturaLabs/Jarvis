"""Runs Git for the repositories of plugins (docs/adr/0027), and shows what one says.

Git gets the settings and variables of `contracts/plugins.json` and none of the owner's. Hooks are
off, only https is allowed, no link is written, and it has a limit of memory.
"""

import os
import unicodedata
from typing import TYPE_CHECKING, Any, Final

from jarvis import contract
from jarvis_host import plugins
from jarvis_host.update import EndlessError, UpdateError

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from jarvis_host.update import Launch

_SAID: Final[dict[str, str]] = contract.PLUGINS["said"]
_LIMITS: Final[dict[str, int]] = contract.PLUGINS["limits"]
_GIT: Final[dict[str, Any]] = contract.PLUGINS["git"]
GIT_S: Final = _LIMITS["git_s"]
# What starts Git: it ends with Jarvis, and gets so much memory and no more.
MOST_MEMORY: Final = _LIMITS["git_bytes"]
STARTED_BY: Final[tuple[str, ...]] = tuple(
    word.format(bytes=MOST_MEMORY) for word in _GIT["started_by"]
)
# What Git and the system say when there is no more.
_NO_MEMORY: Final = ("out of memory", "cannot allocate memory")
_REASON: Final = _LIMITS["reason"]
# Everything Git is told on every call: no hooks, https only, no links written, no submodules.
SAFE: Final[tuple[str, ...]] = tuple(
    word for setting in _GIT["settings"] for word in ("-c", setting)
)
# What Git may inherit: where it is and the network settings. Nothing else of the owner's
# environment: their home, Git configuration, credentials and `GIT_*` settings stay out.
INHERITED: Final[tuple[str, ...]] = tuple(_GIT["inherited"])
# Letters that print as nothing: fillers, a blank braille cell, variation selectors.
_BLANKS: Final = tuple((int(low, 16), int(high, 16)) for low, high in contract.PLUGINS["blank"])
_NOT_FOUND: Final = _SAID["no_git"]


class PluginError(Exception):
    """A plugin step that could not complete."""


class TooMuchSaidError(PluginError):
    """Git said more than is read. `said` has the start of it."""

    def __init__(self, message: str, said: str) -> None:
        """Keep what was said by then."""
        super().__init__(message)
        self.said = said


def _env(cwd: Path, *, local: bool = False, attributes: str = "") -> dict[str, str]:
    env = {name: os.environ[name] for name in INHERITED if name in os.environ}
    # The plugins folder can lie in a repository of the owner's, which has settings, too.
    env[_GIT["not_above"]] = str(cwd.parent)
    if local:
        env.update(_GIT["local"])  # a partial clone must not fetch what it is asked about
    if attributes:
        env[_GIT["attributes_of"]] = attributes
    env.update(_GIT["environment"])
    return env


def _said(name: str, /, **about: object) -> str:
    return _SAID[name].format(**about)


class Git:
    """Runs Git with the safe settings through the launcher the CLI gave."""

    def __init__(self, launch: Launch) -> None:
        """Run every command through `launch`."""
        super().__init__()
        self._launch = launch

    def run(
        self,
        cwd: Path,
        *args: str,
        timeout: float = GIT_S,
        abort_when: Callable[[], bool] | None = None,
        local: bool = False,
        attributes: str = "",
    ) -> tuple[int, str]:
        """Return Git's exit status and its output (errors included).

        With `local` Git answers from what the clone holds and never fetches a missing object.
        With `attributes` it takes those from this tree, and not from the files of the repository.

        Raises:
            PluginError: Git is missing, ran past `timeout` or was stopped by `abort_when`.
            TooMuchSaidError: a watched Git (`abort_when`) said more than is read.
        """
        watch = {} if abort_when is None else {"abort_when": abort_when}
        try:
            done = self._launch(
                ("git", *SAFE, *args),
                cwd=cwd,
                timeout=timeout,
                env=_env(cwd, local=local, attributes=attributes),
                show=False,
                **watch,
            )
        except FileNotFoundError as error:
            raise PluginError(_NOT_FOUND) from error
        except EndlessError as error:
            msg = _said("git_endless", command=args[0])
            raise TooMuchSaidError(msg, error.said.strip()) from error
        except (OSError, UpdateError) as error:
            raise PluginError(plugins.tidy(str(error), _REASON)) from error
        return done.returncode, (done.stdout or "").strip() or (done.stderr or "").strip()

    def read(
        self,
        cwd: Path,
        *args: str,
        timeout: float = GIT_S,
        abort_when: Callable[[], bool] | None = None,
        attributes: str = "",
    ) -> str:
        """Return what Git printed.

        Raises:
            PluginError: Git failed.
        """
        code, out = self.run(
            cwd, *args, timeout=timeout, abort_when=abort_when, attributes=attributes
        )
        if code and any(words in out.lower() for words in _NO_MEMORY):
            raise PluginError(_said("git_memory", command=args[0], limit=MOST_MEMORY // 2**20))
        if code:
            why = plugins.tidy(shown(out), _REASON)
            raise PluginError(_said("git_failed", command=args[0], why=why))
        return out

    def head(self, folder: Path) -> tuple[str, str]:
        """Return the commit a downloaded repository is at, and its date."""
        commit, _, date = self.read(folder, "log", "-1", "--format=%H %cI").partition(" ")
        return commit, date


def _hidden(char: str) -> bool:
    """Return whether `char` is a control, format or blank-looking character a person cannot see."""
    return char not in "\n\t" and (
        unicodedata.category(char) in {"Cc", "Cf", "Zl", "Zp"}
        or any(low <= ord(char) <= high for low, high in _BLANKS)
    )


def shown(text: str) -> str:
    r"""Return `text` with every control, invisible and blank-looking character shown as `?`.

    So is each that ends a line but `\n`: a skill could make a line look like another one with it.

    What a repository's text and file names say reaches only the owner's terminal, and a terminal
    obeys escape sequences, so none is passed on. Characters that print as nothing (a Hangul
    filler, a blank braille cell, variation selectors) are marked too, so text cannot hide.
    """
    return "".join("?" if _hidden(char) else char for char in text)
