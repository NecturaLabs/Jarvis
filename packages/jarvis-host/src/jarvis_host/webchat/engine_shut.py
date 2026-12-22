"""What a profile's `files.deny` keeps from the Rust engine and its commands.

The engine's file tools get the setting as it is and judge every path by it. What is there when a
request begins is also masked in the sandbox, for the commands and for an engine that would not
keep to the setting. The rules are those of `Boundary`, which the Python worker goes by.
"""

from __future__ import annotations

import errno
import fnmatch
import glob
import os
import re
from collections import deque
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Final

from jarvis.filedefaults import deny_pattern, one_form
from jarvis_host.webchat.shell import WORKSPACE
from jarvis_host.webchat.workspaces import TMP_DIR, WorkspaceError

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

MOST_MASKS: Final = 500  # each is a mount, and a sandbox with thousands starts slowly
SCRATCH: Final = "/tmp"  # ruff: ignore[hardcoded-temp-file] - the sandbox's second view of `TMP_DIR`
LINKS: Final = 40  # as many as Linux follows on one path
UNMASKED: Final = (
    "Not run: files.deny names more files and folders than a command can be kept from. "
    "Work with the file tools, and tell the user that commands are off until fewer match."
)
_WILDCARD: Final = re.compile(r"[*?\[]")


@dataclass(frozen=True, slots=True)
class Shut:
    """The names and the absolute paths the setting holds, each perhaps with wildcards.

    A path under home is not among them: a workspace is never there.
    """

    names: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()

    @classmethod
    def of(cls, deny: Iterable[str], workspace: Path) -> Shut:
        """Read the setting for a workspace, whose own links may lead to what a path names."""
        entries = [deny_pattern(entry) for entry in deny]
        paths = [entry for entry in entries if entry.startswith("/")]
        paths += [real for path in paths if (real := _resolved(path, workspace))]
        paths += [
            SCRATCH + path.removeprefix(f"{WORKSPACE}/{TMP_DIR}")
            for path in paths
            if path.startswith(f"{WORKSPACE}/{TMP_DIR}/")
        ]
        names = (entry for entry in entries if "/" not in entry)
        return cls(tuple(names), tuple(dict.fromkeys(paths)))

    def told(self) -> dict[str, list[str]]:
        """Return it as the engine takes it."""
        return {"names": list(self.names), "paths": list(self.paths)}

    def masks(self, workspace: Path) -> tuple[list[str], bool]:
        """Return what lays something nobody can read over each such file and folder there is now.

        And whether that is all of them. If not, no command may run.

        Raises:
            WorkspaceError: the workspace cannot be read.
        """
        found = _Masks(self)
        folders = [PurePosixPath()] if self.names or self.paths else []
        while folders and not found.full:
            below = folders.pop()
            try:
                with os.scandir(workspace / below) as listing:
                    entries = list(listing)
            except FileNotFoundError:
                continue
            except OSError as exc:
                if not below.parts:
                    raise WorkspaceError from exc
                found.add(below, folder=True)  # a command could open it and look inside
                continue
            for entry in entries:
                path, folder = below / entry.name, entry.is_dir(follow_symlinks=False)
                if not found.shut(path) or path.parts == (TMP_DIR,):
                    if folder:
                        folders.append(path)
                elif not entry.is_symlink():  # what a link leads to is judged where that is
                    found.add(path, folder=folder)
        return found.command, not found.full


@dataclass(slots=True)
class _Masks:
    """The masks found so far, and the rules made ready for many thousand names."""

    rules: Shut
    command: list[str] = field(default_factory=list[str])
    full: bool = False  # there were more
    _left: int = field(default_factory=lambda: MOST_MASKS)
    _names: re.Pattern[str] | None = None
    _paths: list[tuple[int, re.Pattern[str]]] = field(
        default_factory=list[tuple[int, re.Pattern[str]]]
    )

    def __post_init__(self) -> None:
        """Read each pattern once."""
        if names := [fnmatch.translate(one_form(name).casefold()) for name in self.rules.names]:
            self._names = re.compile("|".join(names))
        self._paths = [
            (len(PurePosixPath(path).parts), re.compile(fnmatch.translate(one_form(path))))
            for path in self.rules.paths
        ]

    def shut(self, path: PurePosixPath) -> bool:
        """Whether a path is what the setting names. The folders above it are not."""
        if self._names is not None and self._names.match(one_form(path.name).casefold()):
            return True
        parts = ("/", WORKSPACE.strip("/"), *map(one_form, path.parts))
        return any(
            depth <= len(parts) and rule.match(str(PurePosixPath(*parts[:depth])))
            for depth, rule in self._paths
        )

    def add(self, path: PurePosixPath, *, folder: bool) -> None:
        """Mask one, while there is room."""
        if not self._left:
            self.full = True
            return
        self._left -= 1
        hide = ("--perms", "0000", "--tmpfs") if folder else ("--ro-bind", "/dev/null")
        self.command += (*hide, str(PurePosixPath(WORKSPACE, path)))
        if path.parts[0] == TMP_DIR:
            self.command += (*hide, str(PurePosixPath(SCRATCH, *path.parts[1:])))


def _resolved(pattern: str, workspace: Path) -> str:
    """Return a path pattern with the workspace's links followed up to its first wildcard, or "".

    Where a link cannot be looked at, it is the folder that hides it.

    Raises:
        WorkspaceError: that folder is the workspace itself.
    """
    parts = PurePosixPath(pattern).parts[1:]
    fixed = next((i for i, part in enumerate(parts) if _WILDCARD.search(part)), len(parts))
    root, ahead, at, links = WORKSPACE.strip("/"), deque(parts[:fixed]), list[str](), 0
    while ahead:
        part = ahead.popleft()
        if part == "..":
            del at[-1:]
            continue
        at.append(part)
        if at[0] != root or len(at) == 1:
            continue  # nothing of this PC is there
        try:
            target = workspace.joinpath(*at[1:]).readlink()
        except OSError as exc:
            if exc.errno in {errno.EINVAL, errno.ENOENT, errno.ENOTDIR}:
                continue  # no link, or nothing there yet
            if len(at) == len((root, part)):
                raise WorkspaceError from exc
            return str(PurePosixPath("/", *map(glob.escape, at[:-1])))
        links += 1
        if links > LINKS:
            return ""
        at = [] if target.is_absolute() else at[:-1]
        ahead.extendleft(reversed(target.parts[target.is_absolute() :]))
    if not links or at[:1] != [root]:
        return ""
    return str(PurePosixPath("/", *map(glob.escape, at), *parts[fixed:]))
