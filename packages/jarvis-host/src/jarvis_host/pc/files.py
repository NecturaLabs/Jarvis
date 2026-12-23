"""The owner's files: listed and read inside the read roots, written inside the write roots.

`jarvis-tools` does the work (ADR 0080). Each call carries the whole `Boundary`, and the program
keeps nothing between two calls. It resolves every path through its links before it checks it, so
a link inside a root cannot lead out of it, and then opens it one name at a time from `/`,
following no link. A file under home or in the workspace with a second name on disk (a hard link)
is never read or added to. Some things are never read or written whatever the roots say: keys,
tokens, password stores, browser profiles and Jarvis's own state (`SECRET_NAMES`, `SECRET_PATHS`,
plus the owner's `files.deny`). Without an answer of the program nothing is read or written, and
the tool says so.

What a file holds, and the names in a folder, were written by someone (a download, a program), so
they reach the model as `file` data, marked as such; nothing asks before a call (ADR 0041).
Hidden files and folders under home stay shut unless `files.hidden_allow` opens them.

Jarvis's workspace (`files.workspace`) is always readable and writable, and a path with no
folder (a bare name, a relative path) is written there. Inside it a hidden name is no bar (only
secrets and version-control folders are).

A write is bound before it runs (`bind_write`): the resolved path, the folders it would make and,
for `replace`, the old file; it runs only if that path still resolves to itself, needs no folder
the binding did not name and, for `replace`, finds the same file. Outside the workspace a write
never touches a hidden file or folder (no `~/.bashrc`, `~/.config/…`); it never replaces a file by
accident (`create` refuses an existing file) and never makes a file executable.

`open_folder` and `open_regular` open for Python what the user names elsewhere, by the same rules.
"""

from __future__ import annotations

import contextlib
import errno
import logging
import os
import stat
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from jarvis import contract, operationdata
from jarvis.jsonutil import answered
from jarvis.operations import FileReference, Operation, Result, UncertainOutcomeError
from jarvis.pictures import from_url
from jarvis.policy import Origin
from jarvis_host.pc.boundary import Boundary, FileBoundaryError, FileRefusalError

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.config_tools import ToolsConfig
    from jarvis_host.toolprogram import ToolProgram

log = logging.getLogger(__name__)

SESSION: Final = "files"  # the program keeps nothing between two calls
WITHIN_S: Final = 60.0  # for a program that hangs: a search ends by itself long before
MAX_CONTENT: int = operationdata.INDEX["answer"]["write_file_characters"]
_LIMITS: dict[str, Any] = contract.FILES["limits"]
MAX_READ_BYTES: int = _LIMITS["read_bytes"]
# A result's header without its path, its closing line and the agent's wrapper around it.
HEADROOM: int = _LIMITS["headroom"]
FOLDER_MODE = 0o755
PREVIEW_WIDTH: int = _LIMITS["preview"]
_FOLDER_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_SWAPPED = frozenset({errno.ELOOP, errno.ENOTDIR})  # a name on the way became a link or a file


def _say(group: str, what: str, shown: str = "", /, **values: object) -> str:
    """Return one of the texts Rust says as well, about the file `shown`."""
    words: str = contract.FILES[group][what]
    return words.format(path=shown, **values)


def _listed(names: list[str]) -> str:
    """Return names as they are said in a list: "a", "a and b", "a, b and c"."""
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _printable(line: str) -> str:
    """Return a line with every control character shown as a replacement mark."""
    text = "".join(ch if ch.isprintable() else "\ufffd" for ch in line.replace("\t", " "))
    return text if len(text) <= PREVIEW_WIDTH else text[: PREVIEW_WIDTH - 1] + "\u2026"


def open_folder(
    folder: Path, *, create: int = 0, vet: tuple[int, Callable[[int], None]] | None = None
) -> int:
    """Open a resolved folder one name at a time from `/`, following no link on the way.

    The last `create` names may be missing; they are made (mode `FOLDER_MODE`) as they are met.
    `vet` is a name's place on the way and a check to run on that folder as opened, which raises
    to stop (the descriptor is then closed).
    What `os.open` and `os.mkdir` raise passes through: `FileNotFoundError` for a missing folder
    that may not be made, `ELOOP` for a link on the way and `ENOTDIR` for a name that is no folder.
    """
    names = folder.parts[1:]
    fd = os.open("/", _FOLDER_FLAGS)
    for index, name in enumerate(names):
        try:
            inner = _open_inner(fd, name, make=index >= len(names) - create)
        finally:
            os.close(fd)
        if vet is not None and vet[0] == index:
            try:
                vet[1](inner)
            except BaseException:
                os.close(inner)
                raise
        fd = inner
    return fd


def _open_inner(fd: int, name: str, *, make: bool) -> int:
    """Open the folder `name` inside the open folder `fd` without following a link.

    With `make`, a missing one is made first.

    Raises:
        FileNotFoundError: it is missing and `make` is off.
    """
    try:
        return os.open(name, _FOLDER_FLAGS, dir_fd=fd)
    except FileNotFoundError:
        if not make:
            raise
    with contextlib.suppress(FileExistsError):  # another write made it in between
        os.mkdir(name, FOLDER_MODE, dir_fd=fd)
    return os.open(name, _FOLDER_FLAGS, dir_fd=fd)


def open_regular(path: Path, shown: str, *, single: bool) -> tuple[int, os.stat_result]:
    """Open a file for reading without following any link or blocking on a pipe.

    With `single`, a file with more than one name on disk (a hard link) is refused.

    Raises:
        FileRefusalError: it is missing, a folder, not a regular file, reached through a link,
            or hard-linked when `single`.
    """
    if not path.name:
        raise FileRefusalError(_say("said", "folder", shown), note=_say("said", "folder_note"))
    try:
        folder = open_folder(path.parent)
    except FileNotFoundError as exc:
        raise FileRefusalError(_say("said", "missing", shown)) from exc
    except OSError as exc:
        log.warning("a file could not be opened: %s", exc)
        why = "swapped" if exc.errno in _SWAPPED else "unopened"
        raise FileRefusalError(_say("said", why, shown)) from exc
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        fd = os.open(path.name, flags, dir_fd=folder)
    except FileNotFoundError as exc:
        raise FileRefusalError(_say("said", "missing", shown)) from exc
    except IsADirectoryError as exc:
        raise FileRefusalError(
            _say("said", "folder", shown), note=_say("said", "folder_note")
        ) from exc
    except OSError as exc:
        log.warning("a file could not be opened: %s", exc)
        raise FileRefusalError(_say("said", "unopened", shown)) from exc
    finally:
        os.close(folder)
    info = os.fstat(fd)
    if stat.S_ISDIR(info.st_mode):
        os.close(fd)
        raise FileRefusalError(_say("said", "folder", shown), note=_say("said", "folder_note"))
    if not stat.S_ISREG(info.st_mode):
        os.close(fd)
        raise FileRefusalError(_say("said", "not_regular", shown))
    if single and info.st_nlink > 1:
        os.close(fd)
        raise FileRefusalError(_say("said", "linked", shown))
    return fd, info


class FileOps:
    """`list_dir`, `read_file`, `search_files` and `write_file` within a `Boundary`.

    `max_chars` is the room for one result, so a long file is read in parts the model can ask for.
    `part_chars` is the most text one write carries, so a long file is written in parts too: one
    answer of the model holds the call, and a whole file in one would be cut off at its cap.
    """

    def __init__(
        self,
        boundary: Boundary,
        program: ToolProgram,
        *,
        max_chars: int,
        part_chars: int = MAX_CONTENT,
    ) -> None:
        """Work within `boundary`: at most `max_chars` characters a result, `part_chars` a write."""
        super().__init__()
        self._boundary = boundary
        self._program = program
        self._part_chars = max(1, min(part_chars, MAX_CONTENT))
        self._setting = {
            "boundary": boundary_setting(boundary),
            "room": max_chars - HEADROOM,
            "shows": True,
        }

    # --- what the program does ----------------------------------------------------------------

    def list_dir(self, args: dict[str, Any]) -> Result:
        """Return what is in a folder."""
        return self._ask("list_dir", args, _found, _say("listed", "unopened", _path(args)))

    def read_file(self, args: dict[str, Any]) -> Result:
        """Return a text file's lines, as much as fits one result, or a picture to look at."""
        return self._ask("read_file", args, _found, _say("said", "unopened", _path(args)))

    def search_files(self, args: dict[str, Any]) -> Result:
        """Return where a text is in a folder and below it, or which files have a name."""
        return self._ask("search_files", args, _found, _say("searched", "unopened", _path(args)))

    def bind_write(self, args: dict[str, Any]) -> dict[str, Any]:
        """Resolve the path before the write, so the write goes to that exact file.

        The bound arguments also say how many folders the write would make (`new_folders`) and,
        for `replace`, the old file's size (`old_size`, None when there is none) and which file it
        is (`old_file`), so the write refuses when they no longer hold.
        """
        bound = self._ask("bind_file", args, dict, _say("written", "failed", _path(args)))
        return {**args, **bound}

    def write_file(self, args: dict[str, Any]) -> Result:
        """Write the bound file, if what was bound still holds."""
        # The program makes no write after this, long before nobody waits for its answer any more.
        # The clock is the one that runs on while the program is stopped.
        until = time.clock_gettime(time.CLOCK_BOOTTIME) + WITHIN_S / 2
        failed = _say("written", "failed", _path(args))
        return self._ask("write_file", {**args, "until": until}, _written, failed, writes=True)

    def _ask[T](
        self,
        name: str,
        args: dict[str, Any],
        made: Callable[[dict[str, Any]], T],
        missing: str,
        *,
        writes: bool = False,
    ) -> T:
        """Return what `made` makes of what the program did.

        What the program refused, or could not do, is raised in its words.

        Raises:
            FileRefusalError: there is no answer (`missing`), so nothing was read or written.
            UncertainOutcomeError: it ended or hung with a write, or said nothing that can be read.
                The write may be done, or the system may have been at it when the program hung;
                else it is not made any more.
        """
        try:
            said = self._program.call(
                name, args, session=SESSION, within=WITHIN_S, setting=self._setting
            )
        except TimeoutError:
            said = {}
        done = None if said is None else answered(said, made, _refusal)
        if done is not None:
            return done
        if writes and said is not None:
            raise UncertainOutcomeError(contract.FILES["written"]["uncertain"])
        raise FileRefusalError(missing)

    # --- what a write is said to do -----------------------------------------------------------

    def write_summary(self, args: dict[str, Any]) -> str:
        """Return what a write does, in words: how, which file, and what is made.

        It is a sentence the owner can follow by ear: the file by its name and the folder it is
        in, with no path symbols, counts or sizes.
        """
        path = Path(str(args.get("path", "")))
        where = self._said_file(path)
        mode = str(args.get("mode"))
        mode = mode if mode in {"edit", "replace", "append"} else "create"
        text = _say("summary", mode, file=where)
        if mode == "edit":
            return text
        new = int(args.get("new_folders") or 0) if path.is_absolute() else 0
        if new:
            made = [p.name for p in path.parents[:new]]
            what = "folder" if new == 1 else "folders"
            text += _say("summary", what, names=_listed(made[::-1]))
        return text

    def _said_file(self, path: Path) -> str:
        """Say a file by its name and the folders it is in: "notes.md in Jarvis in Documents".

        Control characters in a name are shown as marks, so a name cannot add a line.
        """
        within, unnamed = _say("summary", "in"), _say("summary", "unnamed")
        if not path.is_absolute():
            names = [path.name, *reversed(path.parent.parts)] if path.name else [unnamed]
            return within.join(_printable(name) for name in names)
        folder = self._boundary.show(path.parent).removeprefix("~/")
        if folder == "~":
            return _say("summary", "at_home", name=_printable(path.name))
        names = [path.name, *reversed([part for part in folder.split("/") if part])]
        return within.join(_printable(name) for name in names)

    # --- the operations -----------------------------------------------------------------------

    def operations(self) -> list[Operation]:
        """Return `list_dir`, `read_file`, `search_files` and `write_file`."""
        part = self._part_chars
        ws = self._boundary.workspace
        label = self._boundary.show(ws) if ws is not None else "/workspace"
        # A sandbox's file tools see the workspace and nothing else.
        in_workspace = self._boundary.read_roots == self._boundary.write_roots == (ws,)
        where = {"in_workspace": in_workspace, "label": label}
        return [
            Operation.of(
                "list_dir",
                self.list_dir,
                where,
            ),
            Operation.of(
                "read_file",
                self.read_file,
                {**where, "every_name": self._boundary.opens_every_name},
            ),
            Operation.of(
                "search_files",
                self.search_files,
                where,
            ),
            Operation.of(
                "write_file",
                self.write_file,
                {**where, "part": part},
                spoken_summary=self.write_summary,
                prepare=self.bind_write,
            ),
        ]


def _path(args: dict[str, Any]) -> str:
    return str(args.get("path", ""))


def boundary_setting(boundary: Boundary) -> dict[str, Any]:
    """Return a boundary as the program reads it."""
    home, workspace, given = boundary.home, boundary.workspace, boundary.workspace_given
    return {
        "home": str(home),
        "read_roots": [str(root) for root in boundary.read_roots],
        "write_roots": [str(root) for root in boundary.write_roots],
        "deny": list(boundary.deny),
        "deny_paths": list(boundary.deny_paths),
        "protected": [str(path) for path in boundary.protected],
        "hidden_allow": list(boundary.hidden_allow),
        "workspace": None if workspace is None else str(workspace),
        "workspace_given": None if given is None else str(given),
        "opens_every_name": boundary.opens_every_name,
    }


def _refusal(failed: dict[str, Any]) -> FileRefusalError:
    kind = FileBoundaryError if failed["kind"] == "refused" else FileRefusalError
    return kind(failed["text"], note=failed["note"])


def _written(done: dict[str, Any]) -> Result:
    return Result(done["text"], spoken=done["spoken"], note=done["note"])


def _found(done: dict[str, Any]) -> Result:
    """Return what was read as a `Result`: text that others wrote, or a picture of theirs."""
    return Result(
        done["text"],
        Origin.FILE,
        note=done["note"],
        prose=done["prose"],
        truncated=done["truncated"],
        file_report=done["report"],
        entries=tuple(
            FileReference(entry["path"], "", entry["source"], entry["namespace"], entry["spelling"])
            for entry in done["entries"]
        ),
        look=None if (look := done.get("look")) is None else from_url(*look),
    )


def file_ops(tools: ToolsConfig, boundary: Boundary, *, max_chars: int, part_chars: int) -> FileOps:
    """Return the file operations with the program that the settings name."""
    from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

    program = toolprogram.shared(toolprogram.chosen(tools))
    return FileOps(boundary, program, max_chars=max_chars, part_chars=part_chars)
