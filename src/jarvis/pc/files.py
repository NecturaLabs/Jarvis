"""The owner's files: listed and read inside the read roots, written inside the write roots.

Every path is resolved through its links before it is checked, so a link inside a root cannot
lead out of it, and a link to a secret is refused as the secret. The checked path is then opened
one name at a time from `/`, following no link, so a folder swapped for a link after the check is
refused rather than followed. A file under home with a second name on disk (a hard link) is never
read or added to, since that name may be a secret's. Some things are never read or
written whatever the roots say: keys, tokens, password stores, browser profiles and Jarvis's own
state (`SECRET_NAMES`, `SECRET_PATHS`, plus the owner's `files.deny`).

What a file holds, and the names in a folder, were written by someone (a download, a program), so
they reach the model as `file` data: they never raise a class, side effects need a yes while they
are in the conversation, and so does sending text off the PC (`policy.decide`), unless the owner
turned questions off. Hidden files and folders under home stay shut unless `files.hidden_allow`
opens them.

Jarvis's workspace (`files.workspace`) is always readable and writable, and a path with no
folder (a bare name, a relative path) is written there. Inside it a hidden name is no bar (only
secrets and version-control folders are), and a call that makes a new file, or writes one Jarvis
made, needs no question (`FileOps.unasked`, ADR 0025).

Writing is `confirm`: it asks first unless the owner turned questions off
(`boundaries.bypass_consent`). The question names the resolved path, the folders the write would
make and, for `replace`, the old file's size; the write runs only if that path still resolves to
itself, needs no folder the question did not name and, for `replace`, finds the size it named. A
name that turned into a link after the question is refused. A write never touches a hidden file
or folder (no `~/.bashrc`, `~/.config/…`), never replaces a file by accident (`create` refuses an
existing file) and never makes a file executable.
"""

import contextlib
import errno
import fnmatch
import glob
import itertools
import logging
import os
import re
import secrets
import stat
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, cast

from jarvis.config import SYSTEM_FOLDER_NAMES, ConfigError, deny_pattern, workspace_refusal
from jarvis.operations import (
    DATA_WRAP_CHARS,
    UNASKED_ARG,
    Operation,
    OperationError,
    OperationRefusedError,
    Result,
    cut_inert,
    inert_chars,
)
from jarvis.pc.workspace import folder_problem, workspace_path, workspace_problem
from jarvis.pictures import MAX_FILE_BYTES, PictureError, prepare
from jarvis.pictures import SUFFIXES as PICTURE_SUFFIXES
from jarvis.policy import OpClass, Origin

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from jarvis.config import FilesConfig
    from jarvis.pc.regexwork import RegexWorker
    from jarvis.pc.workspace import Ledger

log = logging.getLogger(__name__)

NEW_FILE = "a new file in the workspace"  # `FileOps.unasked`: the reasons a write needs no yes
MADE_FILE = "a file Jarvis made in the workspace"
MAX_PATH = 1000
MAX_CONTENT = 20000
MAX_ENTRIES = 200
MAX_SCANNED = 10_000  # entries read from one folder; a bigger one is listed from these
MAX_READ_BYTES = 4 * 1024 * 1024
BINARY_PROBE = 8192
KIB = 1024
# A result's header without its path, its closing line and the agent's wrapper around it.
HEADROOM = 200 + DATA_WRAP_CHARS
# What one result always holds, however long its path: a few spelled-out brackets, so reading
# in parts always moves on. Only a path near MAX_PATH at the lowest cap makes a result overshoot.
MIN_ROOM = 32
FILE_MODE = 0o644
FOLDER_MODE = 0o755
_CARRIED_MODE = 0o666  # what a replace keeps of the old file's mode: never execute or special bits
PREVIEW_LINES = 3  # of what a write puts in, shown under the question in the chat
PREVIEW_WIDTH = 160
_FOLDER_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_SWAPPED = frozenset({errno.ELOOP, errno.ENOTDIR})  # a name on the way became a link or a file

# Names never read, listed or written, wherever they are (shell-style, matched case-blind).
SECRET_NAMES = (
    ".ssh",
    ".gnupg",
    ".password-store",
    ".aws",
    ".azure",
    ".kube",
    ".docker",
    ".netrc",
    ".git-credentials",
    ".pgpass",
    ".npmrc",
    ".pypirc",
    ".vault-token",
    ".pki",
    ".mozilla",
    ".thunderbird",
    ".claude",
    ".codex",
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.kdbx",
    "*.keystore",
    "*.gpg",
    "id_rsa*",
    "id_dsa*",
    "id_ecdsa*",
    "id_ed25519*",
    "*credential*",
    "*secret*",
    "*password*",
    "*.token",
    "*_history",
    ".*history",
    ".histfile",
    "cookies",
    "cookies.sqlite*",
    "login data*",
)
# Folders under the home folder that hold secrets: keyrings, logins and browser profiles.
SECRET_PATHS = (
    ".config/gh",
    ".config/hub",
    ".config/rclone",
    ".config/Bitwarden*",
    ".config/1Password",
    ".config/keepassxc",
    ".config/chromium",
    ".config/google-chrome*",
    ".config/BraveSoftware",
    ".config/vivaldi*",
    ".config/microsoft-edge*",
    ".config/Signal",
    ".config/discord",
    ".local/share/keyrings",
    ".local/share/kwalletd",
    ".cargo/credentials*",
)


SYSTEM_FOLDERS = tuple(Path(name) for name in SYSTEM_FOLDER_NAMES)
# Folders whose contents run programs (hooks): never written, even in the workspace.
_VERSION_CONTROL = frozenset({".git", ".hg", ".svn"})

# A search (`search_files`) is cut short at any of these, and says so.
SEARCH_LIMIT = 50  # matches shown unless the call asks for fewer or more
MAX_SEARCH_LIMIT = 200
MAX_SEARCH_FILES = 20_000  # files looked at in one search
MAX_SEARCH_FILE = 2 * 1024 * 1024  # a file bigger than this is passed over
MAX_SEARCH_BYTES = 256 * 1024 * 1024  # text read in one search
SEARCH_SECONDS = 8.0
MAX_SEARCH_DEPTH = 24
MAX_PATTERN = 300
MATCH_WIDTH = 600  # how much of a line a regular expression looks at
SNIPPET_WIDTH = 200  # how much of a matching line is shown
MAX_OPEN_REPEATS = 3  # open-ended repeats (`*`, `+`) in one regular expression
_WIDE_REPEAT = 20  # `{n,m}` with a bigger `m` is as costly as an open-ended repeat
_SKIPPED_FOLDERS = frozenset(
    {*_VERSION_CONTROL, "node_modules", "__pycache__", ".venv", ".mypy_cache", ".pytest_cache"}
)
_now = time.monotonic  # a search's clock, apart from every other use of the time
_REPEAT_COUNT = re.compile(r"\{(\d*)(,?)(\d*)\}")


class FileRefusalError(OperationError):
    """A failed file operation, whose words reach the model as `file` data (`Failed:`).

    A denial by the boundaries is its subclass `FileBoundaryError`, worded `Refused:`.

    It names paths found on disk (a link's target, a folder's entries), which anyone can choose.
    """

    def __init__(self, message: str, *, note: str = "") -> None:
        """Keep the message, marked as file data, and Jarvis's own word beside it (`note`)."""
        super().__init__(message, origin=Origin.FILE, note=note)


class FileBoundaryError(FileRefusalError, OperationRefusedError):
    """A file the owner's boundaries do not allow: outside the folders, private or hidden.

    The agent words it `Refused:`, as every other boundary denial; nothing was tried. It is still
    a `FileRefusalError`, so what catches that or `OperationError` catches it too.
    """


def _content(line: str) -> str:
    """Return a line without its line ending."""
    return line.splitlines()[0] if line else ""


def _size(count: int) -> str:
    """Return a size in words: 512 bytes, 1.2 kilobytes, 3.4 megabytes."""
    value = float(count)
    for unit in ("bytes", "kilobytes", "megabytes", "gigabytes"):
        if value < KIB or unit == "gigabytes":
            return f"{count} bytes" if unit == "bytes" else f"{value:.1f} {unit}"
        value /= KIB
    return f"{count} bytes"


def _inside(path: Path, roots: Iterable[Path]) -> bool:
    return any(path == root or path.is_relative_to(root) for root in roots)


_WILDCARD = re.compile(r"[*?\[]")


def _anchored(pattern: str, home: Path) -> str:
    """Return a `files.deny` path as an absolute pattern: under home unless written absolute.

    The folders before the first wildcard are resolved through links, as the paths it is matched
    with are, and taken literally.
    """
    written = PurePosixPath(pattern)
    base, parts = (
        (written.anchor, written.parts[1:]) if written.is_absolute() else (home, written.parts)
    )
    fixed = next((i for i, part in enumerate(parts) if _WILDCARD.search(part)), len(parts))
    head = glob.escape(os.path.realpath(PurePosixPath(base, *parts[:fixed])))
    return str(PurePosixPath(head, *parts[fixed:]))


def _starts_with(path: Path, pattern: str) -> bool:
    """Return whether a resolved path is what an absolute pattern names, or inside it."""
    depth = len(PurePosixPath(pattern).parts)
    return len(path.parts) >= depth and fnmatch.fnmatch(str(Path(*path.parts[:depth])), pattern)


def _listed(names: list[str]) -> str:
    """Return names as they are said in a list: "a", "a and b", "a, b and c"."""
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _printable(line: str) -> str:
    """Return a line with every control character shown as a replacement mark."""
    text = "".join(ch if ch.isprintable() else "\ufffd" for ch in line.replace("\t", " "))
    return text if len(text) <= PREVIEW_WIDTH else text[: PREVIEW_WIDTH - 1] + "\u2026"


def _open_folder(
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
    os.mkdir(name, FOLDER_MODE, dir_fd=fd)
    return os.open(name, _FOLDER_FLAGS, dir_fd=fd)


@dataclass(frozen=True, slots=True)
class Boundary:
    """Where Jarvis may read and write, resolved through links once when it is made."""

    home: Path
    read_roots: tuple[Path, ...]
    write_roots: tuple[Path, ...]
    deny: tuple[str, ...] = ()  # the owner's names, matched against every part of a path
    deny_paths: tuple[str, ...] = ()  # the owner's paths, absolute (under home when written so)
    protected: tuple[Path, ...] = ()
    hidden_allow: tuple[str, ...] = ()
    workspace: Path | None = None  # Jarvis's own folder: in both roots, hidden names allowed
    workspace_given: Path | None = None  # ... as the config writes it, links not followed

    @classmethod
    def of(
        cls,
        config: FilesConfig,
        home: Path,
        *,
        protected: Iterable[Path] = (),
        workspace: bool = True,
    ) -> Boundary:
        """Return the boundary a `[files]` section sets; `protected` folders are never touched.

        The workspace is added to both roots unless `workspace` is off (its folder is unsafe).

        Raises:
            ConfigError: the workspace is, holds or lies inside a protected folder.
        """
        home = Path(os.path.realpath(home))
        shut = (*protected, *SYSTEM_FOLDERS)
        refusal = workspace_refusal(config.workspace, home, shut)
        if refusal:
            msg = f"files.workspace {refusal}"
            raise ConfigError(msg)

        def expand(root: str) -> Path:
            text = str(home) + root[1:] if root.startswith("~") else root
            return Path(os.path.realpath(text))

        deny = [deny_pattern(entry) for entry in config.deny]
        folder = expand(config.workspace) if workspace else None
        extra = () if folder is None else (folder,)
        return cls(
            home,
            tuple(dict.fromkeys((*(expand(root) for root in config.read_roots), *extra))),
            tuple(dict.fromkeys((*(expand(root) for root in config.write_roots), *extra))),
            tuple(d for d in deny if "/" not in d),
            tuple(_anchored(d, home) for d in deny if "/" in d),
            tuple(Path(os.path.realpath(path)) for path in shut),
            tuple(config.hidden_allow),
            folder,
            workspace_path(config, home) if workspace else None,
        )

    def workspace_trouble(self) -> str:
        """Return why the workspace is not, now, a folder of the owner's alone, or "".

        A missing one is no trouble (it is made, mode 0700, on the next write).
        """
        given = self.workspace_given
        if given is None:
            return "is not in use"
        problem = workspace_problem(given, create=False)
        if not problem and Path(os.path.realpath(given)) != self.workspace:
            problem = "is not where it was when Jarvis started"
        return problem

    def hidden_in_workspace(self, path: Path) -> bool:
        """Return whether a path in the workspace has a hidden name (a dot) below the folder."""
        if self.workspace is None or not self.in_workspace(path):
            return False
        return any(part.startswith(".") for part in path.relative_to(self.workspace).parts)

    def in_workspace(self, path: Path) -> bool:
        """Return whether a resolved path is inside the workspace (the folder itself is not)."""
        return (
            self.workspace is not None
            and path.is_relative_to(self.workspace)
            and path != self.workspace
        )

    def show(self, path: Path) -> str:
        """Return a path as the owner says it: under home as `~/…`."""
        if path == self.home:
            return "~"
        return f"~/{path.relative_to(self.home)}" if path.is_relative_to(self.home) else str(path)

    def _resolve(self, raw: str, *, write: bool = False) -> Path:
        """Return what a path the model gave means, through every link that exists.

        A path with no folder (`notes.md`, `drafts/a.md`) is in the workspace. To read, it is
        there only if something of that name is, else under home, as before the workspace.

        Raises:
            FileRefusalError: the path is empty.
            FileBoundaryError: it names another user's home.
        """
        text = raw.strip()
        if not text or "\x00" in text:
            msg = "That is not a path."
            raise FileRefusalError(msg)
        if text == "~" or text.startswith("~/"):
            text = str(self.home) + text[1:]
        elif text.startswith("~"):
            msg = f"{text} is outside the folders that may be used."
            raise FileBoundaryError(msg)
        elif not text.startswith("/"):
            text = str(self._relative(text, write=write))
        return Path(os.path.realpath(text))

    def _relative(self, text: str, *, write: bool) -> Path:
        """Return where a relative path is: the workspace for a write, or a read that finds it."""
        if self.workspace is None:
            return self.home / text
        inside = self.workspace / text
        return inside if write or os.path.lexists(inside) else self.home / text

    def _base(self, path: Path) -> Path | None:
        """Return the folder a path is judged from: home, else the deepest root holding it."""
        if path.is_relative_to(self.home):
            return self.home
        holding = [r for r in (*self.read_roots, *self.write_roots) if path.is_relative_to(r)]
        return max(holding, key=lambda root: len(root.parts), default=None)

    def secret(self, path: Path) -> bool:
        """Return whether a resolved path is, or is inside, something never read or written."""
        if _inside(path, self.protected):
            return True
        base = self._base(path)
        below = path.relative_to(base).parts if base is not None else path.parts
        names = [part.casefold() for part in below]
        for pattern in (*SECRET_NAMES, *self.deny):
            if any(fnmatch.fnmatchcase(name, pattern.casefold()) for name in names):
                return True
        if any(_starts_with(path, pattern) for pattern in self.deny_paths):
            return True
        if base != self.home:
            return False
        for pattern in SECRET_PATHS:
            depth = len(Path(pattern).parts)
            if len(below) >= depth and fnmatch.fnmatch("/".join(below[:depth]), pattern):
                return True
        return False

    def hidden_closed(self, path: Path, *, folder: bool = False) -> bool:
        """Return whether a path is hidden under home and `files.hidden_allow` keeps it shut.

        A `folder` on the way to an opened one (`~/.config` for `.config/hypr`) may be listed;
        its entries are judged one by one.
        """
        if self._base(path) != self.home:
            return False
        below = path.relative_to(self.home).parts
        if not below or not below[0].startswith("."):
            return False
        for allowed in self.hidden_allow:
            pattern = allowed.strip().rstrip("/")
            parts = Path(pattern).parts
            if len(below) >= len(parts):
                if fnmatch.fnmatch("/".join(below[: len(parts)]), pattern):
                    return False
            elif folder and fnmatch.fnmatch("/".join(below), "/".join(parts[: len(below)])):
                return False
        return True

    def readable(self, raw: str, *, folder: bool = False) -> Path:
        """Return the resolved path to read, or to list when `folder`.

        Raises:
            FileBoundaryError: it is outside the read roots, private, or hidden and not opened.
        """
        path = self._resolve(raw)
        if not _inside(path, self.read_roots):
            msg = f"{self.show(path)} is outside the folders that may be read."
            raise FileBoundaryError(msg)
        if self.secret(path):
            msg = f"{self.show(path)} is private (keys, tokens or logins), so it was not read."
            raise FileBoundaryError(msg)
        if self.hidden_closed(path, folder=folder):
            msg = (
                f"{self.show(path)} is hidden, and hidden files under home stay shut, so it was "
                "not read."
            )
            raise FileBoundaryError(
                msg, note="Tell the owner it is hidden; they can open it in the file settings."
            )
        return path

    def writable(self, raw: str) -> Path:
        """Return the resolved path to write.

        Raises:
            FileRefusalError: it is the workspace folder itself.
            FileBoundaryError: it is outside the write roots, hidden or private.
        """
        path = self._resolve(raw, write=True)
        if path == self.workspace:
            msg = f"{self.show(path)} is the workspace folder, not a file."
            raise FileRefusalError(msg)
        roots = [root for root in self.write_roots if path.is_relative_to(root) and path != root]
        if not roots:
            msg = f"{self.show(path)} is outside the folders that may be written to."
            raise FileBoundaryError(msg)
        root = max(roots, key=lambda root: len(root.parts))
        below = path.relative_to(root).parts
        if root == self.workspace:
            if _VERSION_CONTROL.intersection(part.casefold() for part in below):
                msg = (
                    f"{self.show(path)} is inside a version-control folder, so it was not written."
                )
                raise FileBoundaryError(msg)
        elif any(part.startswith(".") for part in below):
            msg = f"{self.show(path)} is a hidden file or folder, so it was not written."
            raise FileBoundaryError(msg)
        if self.secret(path):
            msg = (
                f"{self.show(path)} looks private (keys, tokens or logins), so it was not written."
            )
            raise FileBoundaryError(msg)
        return path


def _open_regular(path: Path, shown: str, *, single: bool) -> tuple[int, os.stat_result]:
    """Open a file for reading without following any link or blocking on a pipe.

    With `single`, a file with more than one name on disk (a hard link) is refused.

    Raises:
        FileRefusalError: it is missing, a folder, not a regular file, reached through a link,
            or hard-linked when `single`.
    """
    if not path.name:
        msg = f"{shown} is a folder."
        raise FileRefusalError(msg, note="Use list_dir to see inside it.")
    try:
        folder = _open_folder(path.parent)
    except FileNotFoundError as exc:
        msg = f"There's no file at {shown}."
        raise FileRefusalError(msg) from exc
    except OSError as exc:
        log.warning("%s could not be opened: %s", shown, exc)
        msg = (
            f"The way to {shown} changed (a folder became a link), so it was not read."
            if exc.errno in _SWAPPED
            else f"{shown} could not be opened."
        )
        raise FileRefusalError(msg) from exc
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        fd = os.open(path.name, flags, dir_fd=folder)
    except FileNotFoundError as exc:
        msg = f"There's no file at {shown}."
        raise FileRefusalError(msg) from exc
    except IsADirectoryError as exc:
        msg = f"{shown} is a folder."
        raise FileRefusalError(msg, note="Use list_dir to see inside it.") from exc
    except OSError as exc:
        log.warning("%s could not be opened: %s", shown, exc)
        msg = f"{shown} could not be opened."
        raise FileRefusalError(msg) from exc
    finally:
        os.close(folder)
    info = os.fstat(fd)
    if stat.S_ISDIR(info.st_mode):
        os.close(fd)
        msg = f"{shown} is a folder."
        raise FileRefusalError(msg, note="Use list_dir to see inside it.")
    if not stat.S_ISREG(info.st_mode):
        os.close(fd)
        msg = f"{shown} is not a regular file, so it was not read."
        raise FileRefusalError(msg)
    if single and info.st_nlink > 1:
        os.close(fd)
        msg = f"{shown} has another name on disk (a hard link), so it was not read."
        raise FileRefusalError(msg)
    return fd, info


def _when(timestamp: float) -> str:
    return f"{datetime.fromtimestamp(timestamp).astimezone():%-d %B %Y}"


# --- searching ----------------------------------------------------------------------------------


class _StopError(Exception):
    """The search ends here: `reason` is "more" (the limit), "files", "bytes" or "time"."""

    def __init__(self, reason: str) -> None:
        """Keep the reason."""
        super().__init__(reason)
        self.reason = reason


@dataclass(slots=True)
class _Group:
    """A group of a regular expression as `_regex_problem` reads it."""

    alts: list[str] = field(default_factory=list[str])  # each alternative's first character
    open_repeat: bool = False  # holds a repeat that is open-ended or large
    starting: bool = True  # the next thing read is the start of an alternative


def _note(group: _Group, token: str) -> None:
    """Record the first thing of an alternative: a plain character, or "*" for anything else."""
    if group.starting:
        group.alts.append(token)
        group.starting = False


def _repeat(pattern: str, at: int) -> tuple[int, bool] | None:
    """Return the length of the repeat that starts at `at` and whether it is open-ended or large."""
    char = pattern[at]
    wide, length = char in "*+", 1
    if char == "{":
        found = _REPEAT_COUNT.match(pattern, at)
        if found is None or not (found.group(1) or found.group(3)):
            return None
        low, comma, high = found.groups()
        wide = (bool(comma) and (not high or int(high) > _WIDE_REPEAT)) or (
            not comma and int(low) > _WIDE_REPEAT
        )
        length = found.end() - at
    elif char != "?" and not wide:
        return None
    if pattern[at + length : at + length + 1] in {"?", "+"}:  # lazy or possessive
        length += 1
    return length, wide


def _class_end(pattern: str, at: int) -> int:
    """Return where the character class that starts at `at` ends."""
    end = at + 1
    if pattern[end : end + 1] == "^":
        end += 1
    if pattern[end : end + 1] == "]":
        end += 1
    while end < len(pattern) and pattern[end] != "]":
        end += 2 if pattern[end] == "\\" else 1
    return end + 1


def _group_start(pattern: str, at: int) -> tuple[int, bool]:
    """Return where the `(` at `at` ends and whether it opens a group (a flag does not)."""
    if not pattern.startswith("(?", at):
        return at + 1, True
    kind, after = pattern[at + 2 : at + 3], pattern[at + 3 : at + 4]
    if kind in {":", "=", "!", ">"}:
        return at + 3, True
    if kind == "<" and after in {"=", "!"}:
        return at + 4, True
    if kind == "<" or (kind == "P" and after == "<"):
        return pattern.index(">", at) + 1, True
    flags = re.compile(r"\(\?[aiLmsux-]+([:)])").match(pattern, at)
    if flags is not None:
        return flags.end(), flags.group(1) == ":"
    # A conditional, `(?(1)yes|no)`, is a group whose condition ends here; a comment or a named
    # back-reference is no group.
    return pattern.index(")", at) + 1, kind == "("


def _close(groups: list[_Group]) -> _Group | None:
    """Close the innermost group and return it, or None for a `)` that closes none."""
    if len(groups) == 1:
        return None
    done = groups.pop()
    _note(done, "*")
    groups[-1].open_repeat = groups[-1].open_repeat or done.open_repeat
    return done


def _regex_problem(pattern: str) -> str:
    """Return why a regular expression is refused as too costly to run, or "" when it is fine.

    Python's matcher backtracks, so a repeat inside a repeat (`(a+)+`), alternatives that start
    alike inside a repeat (`(a|aa)*`), or several open-ended repeats on one line can take
    longer than any search may. These are refused; a plain-text search has none of them.
    The pattern has compiled already, so its brackets match.
    """
    groups = [_Group()]
    closed: _Group | None = None  # the group just closed: a repeat after it applies to it
    open_ended, at = 0, 0
    while at < len(pattern):
        char = pattern[at]
        found = _repeat(pattern, at) if char in "*+?{" else None
        if found is not None:
            length, wide = found
            if wide:
                open_ended += 1
                if closed is not None and (closed.open_repeat or _overlapping(closed)):
                    return (
                        "has a repeat inside a repeat, such as (a+)+, which can take forever "
                        "to check. Say it more simply, or search for plain text"
                    )
                groups[-1].open_repeat = True
            closed, at = None, at + length
        elif char == "|":
            _note(groups[-1], "*")
            groups[-1].starting, closed, at = True, None, at + 1
        elif char == ")":
            closed, at = _close(groups), at + 1
        elif char == "(":
            _note(groups[-1], "*")
            at, opens = _group_start(pattern, at)
            if opens:
                groups.append(_Group())
            closed = None
        else:
            _note(groups[-1], char if char not in ".^$[\\" else "*")
            closed = None
            at = _class_end(pattern, at) if char == "[" else at + (2 if char == "\\" else 1)
    if open_ended > MAX_OPEN_REPEATS:
        return (
            f"has more than {MAX_OPEN_REPEATS} open-ended repeats (* or +), which can take "
            "forever to check. Say it more simply, or search for plain text"
        )
    return ""


def _overlapping(group: _Group) -> bool:
    """Return whether two alternatives of a group can start alike (an empty one always can)."""
    starts = [alt.casefold() for alt in group.alts]
    return len(starts) > 1 and (len(set(starts)) < len(starts) or "*" in starts)


def _glob_problem(glob: str) -> str:
    """Return why a file-name filter is refused, or "" when it is fine."""
    if glob.startswith("/") or "\x00" in glob or ".." in glob.split("/"):
        return "must be a name pattern such as *.py or src/*.py, with no .. and no leading /"
    return ""


def _glob_matches(glob: str, name: str, below: str) -> bool:
    """Return whether a file matches the filter: its name, or its path below the search folder."""
    return fnmatch.fnmatchcase((below if "/" in glob else name).casefold(), glob.casefold())


def _matcher(pattern: str, *, regex: bool, fold: bool) -> re.Pattern[str]:
    """Return what finds `pattern` in a line: plain text unless `regex`, which may be refused.

    Raises:
        FileRefusalError: the regular expression is not valid or could take forever to check.
    """
    flags = re.IGNORECASE if fold else 0
    if not regex:
        return re.compile(re.escape(pattern), flags)
    try:
        compiled = re.compile(pattern, flags)
    except (re.error, RecursionError, OverflowError) as exc:
        msg = f"That is not a valid regular expression: {exc}."
        raise FileRefusalError(msg) from exc
    if problem := _regex_problem(pattern):
        msg = f"The pattern {problem}."
        raise FileRefusalError(msg)
    return compiled


def _start(scan: _Search, matcher: re.Pattern[str], number: int, line: str) -> int:
    """Return where line `number`'s match starts: the worker's answer, or plain text found here."""
    if scan.worker is not None:
        return scan.starts.get(number, 0)
    found = matcher.search(line)
    return found.start() if found else 0


def _count(number: int, noun: str) -> str:
    """Return a count with its noun: "1 file", "3 files"."""
    return f"{number} {noun}{'' if number == 1 else 's'}"


def _stopped_words(reason: str) -> str:
    """Return how a search that was cut short says what cut it."""
    return {
        "files": f"after looking at {MAX_SEARCH_FILES} files",
        "bytes": f"after reading {_size(MAX_SEARCH_BYTES)} of text",
        "time": f"at its time limit of {SEARCH_SECONDS:g} seconds",
    }[reason]


def _snippet(line: str, start: int) -> str:
    """Return a line to show: control characters marked, a long one cut around `start`."""
    line = line.rstrip("\r")
    first = 0
    if len(line) > SNIPPET_WIDTH:
        first = max(0, start - SNIPPET_WIDTH // 3)
        shown = line[first : first + SNIPPET_WIDTH]
        line = ("…" if first else "") + shown + "…"
    return "".join(ch if ch.isprintable() else "\ufffd" for ch in line.replace("\t", " "))


@dataclass(slots=True)
class _Search:
    """What one `search_files` call looks for and has found so far."""

    matcher: re.Pattern[str] | None  # none: only file names are looked for
    literal: bool
    glob: str
    mode: str
    context: int
    limit: int
    deadline: float
    worker: RegexWorker | None = None  # matches a regular expression apart, killed at the deadline
    starts: dict[int, int] = field(default_factory=dict[int, int])  # the worker's, per line
    files: int = 0  # looked at
    read: int = 0  # bytes
    too_big: int = 0
    hits: int = 0  # matching lines (`content`) or files (the other modes)
    matched_files: int = 0
    out: list[str] = field(default_factory=list[str])

    def tick(self) -> None:
        """Stop when the time is up.

        Raises:
            _StopError: the time limit was reached.
        """
        if _now() > self.deadline:
            raise _StopError("time")


FILE_PICTURE = "the picture file you read"
_PICTURE_STARTS = (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a", b"BM")


def _picture_like(path: Path, data: bytes) -> bool:
    """Whether a file is meant as a picture: by its name, or by how its bytes begin."""
    return (
        path.suffix.lower() in PICTURE_SUFFIXES
        or data.startswith(_PICTURE_STARTS)
        or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")
    )


def _picture(path: Path, shown: str, data: bytes, info: os.stat_result) -> Result | None:
    """Return a picture file for the model to see, shrunk as a screenshot is; no window opens.

    What it shows was made by anyone: it comes as a file's content (`Origin.FILE`), and the
    agent shows it as outside data (`Agent._show_looks`). A file named or begun like a picture
    whose bytes are text ("BMI log", a `notes.gif` of words) is not one: None, read it as text.

    Raises:
        FileRefusalError: it is too large, or not a picture Jarvis can read.
    """
    text = b"\x00" not in data[:BINARY_PROBE]  # every picture format's header holds a zero byte
    if info.st_size > MAX_FILE_BYTES:
        if text:
            return None
        msg = f"{shown} is a picture too large to look at ({_size(info.st_size)})."
        raise FileRefusalError(msg)
    try:
        look = prepare(data, FILE_PICTURE)  # the file's own name is anyone's: only in `said`
    except PictureError as exc:
        if text:
            return None
        msg = f"{shown} could not be read as a picture: {exc}"
        raise FileRefusalError(msg) from exc
    said = (
        f"Picture {path.name} ({_size(info.st_size)}, {look.width} by {look.height} as you see"
        f" it, changed {_when(info.st_mtime)})."
    )
    return Result(said, Origin.FILE, look=look)


class FileOps:
    """`list_dir`, `read_file`, `search_files` and `write_file` within a `Boundary`.

    `max_chars` is the room for one result, so a long file is read in parts the model can ask for.
    `part_chars` is the most text one write carries, so a long file is written in parts too: one
    answer of the model holds the call, and a whole file in one would be cut off at its cap.
    `made` remembers the files Jarvis made in its workspace; without it only a new file there
    is written unasked, never a later write to it.
    """

    def __init__(
        self,
        boundary: Boundary,
        *,
        max_chars: int,
        part_chars: int = MAX_CONTENT,
        made: Ledger | None = None,
    ) -> None:
        """Work within `boundary`: at most `max_chars` characters a result, `part_chars` a write."""
        super().__init__()
        self._boundary = boundary
        self._max_chars = max_chars
        self._part_chars = max(1, min(part_chars, MAX_CONTENT))
        self._made = made

    # --- reading ------------------------------------------------------------------------------

    def _room(self, shown: str) -> int:
        """Return how much of a file or listing one result holds, measured as the agent sends it."""
        return max(MIN_ROOM, self._max_chars - HEADROOM - inert_chars(shown))

    def read_file(self, args: dict[str, Any]) -> Result:
        """Return a text file's lines from `from_line` on, as much as fits one result.

        A line longer than a whole result is given in pieces: `from_char` reads on inside it.

        Raises:
            FileRefusalError: the path is not allowed, not a readable regular file, or not text.
        """
        path = self._boundary.readable(str(args["path"]))
        shown = self._boundary.show(path)
        fd, info = _open_regular(path, shown, single=path.is_relative_to(self._boundary.home))
        with os.fdopen(fd, "rb") as handle:
            data = handle.read(MAX_READ_BYTES)
            if _picture_like(path, data):
                whole = data + handle.read(MAX_FILE_BYTES - len(data))
                picture = _picture(path, shown, whole, info)
                if picture is not None:
                    return picture
        if b"\x00" in data[:BINARY_PROBE]:
            msg = f"{shown} is not text ({_size(info.st_size)}), so it cannot be shown."
            raise FileRefusalError(msg)
        lines = data.decode("utf-8", errors="replace").splitlines(keepends=True)
        span, body, more = self._part(
            lines,
            max(1, int(args.get("from_line", 1))),
            max(1, int(args.get("from_char", 1))),
            shown,
        )
        head = f"File {path.name} ({_size(info.st_size)}, changed {_when(info.st_mtime)}, {span}):"
        note = ""
        if more:
            note = f"More follows: call read_file again with {more}."
        elif len(data) >= MAX_READ_BYTES and info.st_size > MAX_READ_BYTES:
            note = f"Only the first {_size(MAX_READ_BYTES)} can be read."
        return Result(f"{head}\n{body.rstrip(chr(10))}", Origin.FILE, note=note)

    def _part(self, lines: list[str], first: int, column: int, shown: str) -> tuple[str, str, str]:
        """Return the span read, the text and where the next part starts ("" at the end).

        Raises:
            FileRefusalError: `first` or `column` is past the end of the file or line.
        """
        total = len(lines)
        if total and first > total:
            msg = f"{shown} has only {total} lines."
            raise FileRefusalError(msg)
        pending = lines[first - 1 :]
        length = len(_content(pending[0])) if pending else 0
        if column > 1:
            if column > length:
                msg = f"Line {first} of {shown} has only {length} characters."
                raise FileRefusalError(msg)
            pending[0] = pending[0][column - 1 :]
        room = self._room(shown)
        if pending and inert_chars(_content(pending[0])) > room:
            # A line longer than a whole result: this piece of it, and where the next one starts.
            piece = cut_inert(pending[0], room)
            end = column - 1 + len(piece)
            span = f"line {first} of {total}, characters {column} to {end} of {length}"
            return span, piece, f"from_line={first}, from_char={end + 1}"
        body, used, last = "", 0, first - 1
        for line in pending:
            if body and used + inert_chars(line) > room:
                break
            body += line
            used += inert_chars(line)
            last += 1
        span = f"lines {first} to {last} of {total}" if total else "empty"
        if column > 1:
            span = f"lines {first} (from character {column}) to {last} of {total}"
        return span, body, f"from_line={last + 1}" if last < total else ""

    def list_dir(self, args: dict[str, Any]) -> Result:
        """List a folder: folders first, then files, with sizes and when they changed.

        Raises:
            FileRefusalError: the path is not allowed or not a folder.
        """
        path = self._boundary.readable(str(args["path"]), folder=True)
        shown = self._boundary.show(path)
        if not path.is_dir():
            msg = f"{shown} is not a folder." if path.exists() else f"There's no folder {shown}."
            raise FileRefusalError(msg)
        hidden = args.get("hidden") is True
        pattern = str(args.get("pattern", "")).casefold()
        try:
            folder = _open_folder(path)
        except OSError as exc:
            log.warning("%s could not be listed: %s", shown, exc)
            msg = (
                f"The way to {shown} changed (a folder became a link), so it was not listed."
                if exc.errno in _SWAPPED or isinstance(exc, FileNotFoundError)
                else f"{shown} could not be listed."
            )
            raise FileRefusalError(msg) from exc
        try:  # an entry reads its details through the folder's descriptor, so it stays open
            rows, more = self._rows(folder, path, shown, hidden=hidden, pattern=pattern)
        finally:
            os.close(folder)
        rows.sort(key=lambda row: (not row[0], row[1].casefold()))
        lines: list[str] = []
        used, room = 0, max(MIN_ROOM, self._room(shown) - inert_chars(pattern))
        for _folder, _name, line in rows[:MAX_ENTRIES]:
            if lines and used + inert_chars(line) + 1 > room:  # the first always shows
                break
            lines.append(line)
            used += inert_chars(line) + 1
        what = (
            f"more than {len(rows)} items"
            if more
            else f"{len(rows)} item{'' if len(rows) == 1 else 's'}"
        )
        text = f"Folder {shown} ({what}{', matching ' + pattern if pattern else ''}):"
        text += "\n" + "\n".join(lines) if lines else "\n(nothing to show)"
        if len(lines) < len(rows):
            text += f"\n… and {len(rows) - len(lines)} more."
        return Result(text, Origin.FILE)

    def _rows(
        self, folder: int, path: Path, shown: str, *, hidden: bool, pattern: str
    ) -> tuple[list[tuple[bool, str, str]], bool]:
        """Return the rows of an open folder that may be shown, and whether it holds more.

        Raises:
            FileRefusalError: the folder could not be read.
        """
        try:
            with os.scandir(folder) as found:
                entries = list(itertools.islice(found, MAX_SCANNED + 1))
        except OSError as exc:
            log.warning("%s could not be listed: %s", shown, exc)
            msg = f"{shown} could not be listed."
            raise FileRefusalError(msg) from exc
        rows: list[tuple[bool, str, str]] = []
        for entry in entries[:MAX_SCANNED]:
            if (entry.name.startswith(".") and not hidden) or (
                pattern and not fnmatch.fnmatchcase(entry.name.casefold(), pattern)
            ):
                continue
            real = Path(os.path.realpath(path / entry.name))
            if self._boundary.secret(real) or self._boundary.hidden_closed(
                real, folder=entry.is_dir()
            ):
                continue
            rows.append(self._row(entry))
        return rows, len(entries) > MAX_SCANNED

    @staticmethod
    def _row(entry: os.DirEntry[str]) -> tuple[bool, str, str]:
        try:
            folder = entry.is_dir()
            info = entry.stat(follow_symlinks=False)
        except OSError:
            return False, entry.name, f"- {entry.name} (unreadable)"
        link = " (link)" if entry.is_symlink() else ""
        if folder:
            return True, entry.name, f"- {entry.name}/{link}"
        if link:
            return False, entry.name, f"- {entry.name}{link}"
        size, when = _size(info.st_size), _when(info.st_mtime)
        return False, entry.name, f"- {entry.name}{link}  {size}  {when}"

    # --- searching ----------------------------------------------------------------------------

    def search_files(self, args: dict[str, Any]) -> Result:
        """Find text, or file names, in a folder and below it, within what may be read.

        Every folder and file is walked by name from an open folder, following no link, and judged
        by the same rules as `list_dir` and `read_file` before it is read: outside the read roots,
        private, hidden and shut, or with a second name under home, it is passed over unseen, so
        its name and lines never reach the result.

        Raises:
            FileRefusalError: the folder is not allowed, the filter or the pattern is refused, or
                there is nothing to look for.
        """
        pattern, name_filter = str(args.get("pattern", "")), str(args.get("glob", "")).strip()
        if name_filter and (problem := _glob_problem(name_filter)):
            msg = f"The glob {problem}."
            raise FileRefusalError(msg)
        if not pattern and not name_filter:
            msg = "Give a pattern to look for, a glob for file names, or both."
            raise FileRefusalError(msg)
        regex = args.get("regex") is True
        matcher = (
            _matcher(pattern, regex=regex, fold=args.get("case_insensitive") is True)
            if pattern
            else None
        )
        path = self._boundary.readable(str(args["path"]), folder=True)
        shown = self._boundary.show(path)
        if not path.exists():
            msg = f"There's no folder or file {shown}."
            raise FileRefusalError(msg)
        scan = _Search(
            matcher,
            not regex,
            name_filter,
            str(args.get("mode", "content")),
            int(args.get("context", 0)),
            max(1, min(int(args.get("limit", SEARCH_LIMIT)), MAX_SEARCH_LIMIT)),
            _now() + SEARCH_SECONDS,
        )
        stopped = ""
        try:
            if regex and pattern:
                from jarvis.pc.regexwork import RegexWorker  # ruff: ignore[import-outside-top-level] - starts a program: loaded only for a regular expression

                scan.worker = RegexWorker(pattern, fold=args.get("case_insensitive") is True)
            self._search(scan, path, shown)
        except _StopError as stop:
            stopped = stop.reason
        except OSError as exc:  # the matcher child could not start
            log.warning("the regular expression matcher could not start: %s", exc)
            msg = "a regular expression cannot be searched here."
            raise FileRefusalError(msg) from exc
        finally:
            if scan.worker is not None:
                scan.worker.close()
        text, note = self._found(scan, shown, pattern, stopped)
        return Result(text, Origin.FILE, note=note)

    def _search(self, scan: _Search, path: Path, shown: str) -> None:
        """Walk the folder (or look at the one file) `path`, which may be read.

        Raises:
            FileRefusalError: the folder could not be opened.
        """
        single = not path.is_dir()
        try:
            folder = _open_folder(path.parent if single else path)
        except OSError as exc:
            log.warning("%s could not be searched: %s", shown, exc)
            msg = (
                f"The way to {shown} changed (a folder became a link), so it was not searched."
                if exc.errno in _SWAPPED or isinstance(exc, FileNotFoundError)
                else f"{shown} could not be searched."
            )
            raise FileRefusalError(msg) from exc
        try:
            if single:
                if not self._shut(path, folder=False):
                    self._look(scan, folder, path, path.name)
            else:
                self._walk(scan, folder, path, "", 0)
        finally:
            os.close(folder)

    def _shut(self, path: Path, *, folder: bool) -> bool:
        """Return whether a path found on the way is shut: not even its name may be shown."""
        return (
            not _inside(path, self._boundary.read_roots)
            or self._boundary.secret(path)
            or self._boundary.hidden_closed(path, folder=folder)
        )

    def _walk(self, scan: _Search, fd: int, folder: Path, below: str, depth: int) -> None:
        """Look at what is in the open folder `fd` (`folder` on disk), then at the folders in it.

        A link is passed over whatever it points at, and a folder is opened by name from this one
        without following a link, so one swapped in since the listing is refused by the system.
        """
        try:
            with os.scandir(fd) as found:
                entries = list(itertools.islice(found, MAX_SCANNED + 1))
        except OSError:
            return
        entries = sorted(entries[:MAX_SCANNED], key=lambda entry: entry.name.casefold())
        for entry in entries:
            scan.tick()
            try:  # neither is true of a link: it is passed over whatever it points at
                is_folder, is_file = (
                    entry.is_dir(follow_symlinks=False),
                    entry.is_file(follow_symlinks=False),
                )
            except OSError:
                continue
            child = folder / entry.name
            if not (is_folder or is_file) or self._shut(child, folder=is_folder):
                continue
            if is_file:
                self._look(scan, fd, child, f"{below}{entry.name}")
            elif entry.name not in _SKIPPED_FOLDERS and depth < MAX_SEARCH_DEPTH:
                try:
                    inner = os.open(entry.name, _FOLDER_FLAGS, dir_fd=fd)
                except OSError:
                    continue
                try:
                    self._walk(scan, inner, child, f"{below}{entry.name}/", depth + 1)
                finally:
                    os.close(inner)

    def _look(self, scan: _Search, fd: int, path: Path, below: str) -> None:
        """Look at one file `path`, `below` the search folder, named in the open folder `fd`.

        Raises:
            _StopError: a limit of the search was reached.
        """
        if scan.glob and not _glob_matches(scan.glob, path.name, below):
            return
        scan.files += 1
        if scan.files > MAX_SEARCH_FILES:
            raise _StopError("files")
        shown = self._boundary.show(path)
        matcher = scan.matcher
        if matcher is None:
            self._hit_file(scan, shown, "")
            return
        data = self._slurp(scan, fd, path)
        if data is None:
            return
        lines = data.decode("utf-8", errors="replace").split("\n")
        if lines and not lines[-1]:
            lines.pop()
        matched = self._matching(scan, matcher, lines)
        if not matched:
            return
        if scan.mode == "content":
            self._hit_lines(scan, matcher, shown, lines, matched)
        else:
            self._hit_file(scan, shown, f": {len(matched)}" if scan.mode == "count" else "")

    def _slurp(self, scan: _Search, fd: int, path: Path) -> bytes | None:
        """Return a text file's bytes, or None when it is not to be searched.

        It is opened by name from the open folder without following a link or blocking on a pipe;
        what is opened must be a regular file, with one name when under home (as `read_file`).

        Raises:
            _StopError: reading it would pass the most a search reads.
        """
        try:
            file = os.open(
                path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fd
            )
        except OSError:
            return None
        try:
            info = os.fstat(file)
            if not stat.S_ISREG(info.st_mode) or (
                info.st_nlink > 1 and path.is_relative_to(self._boundary.home)
            ):
                return None
            if info.st_size > MAX_SEARCH_FILE:
                scan.too_big += 1
                return None
            if scan.read + info.st_size > MAX_SEARCH_BYTES:
                raise _StopError("bytes")
            with os.fdopen(os.dup(file), "rb") as handle:
                data = handle.read(MAX_SEARCH_FILE + 1)
        finally:
            os.close(file)
        if len(data) > MAX_SEARCH_FILE:  # it grew since it was measured
            scan.too_big += 1
            return None
        scan.read += len(data)
        return None if b"\x00" in data[:BINARY_PROBE] else data

    @staticmethod
    def _matching(scan: _Search, matcher: re.Pattern[str], lines: list[str]) -> list[int]:
        """Return the numbers (from 0) of the lines that match: all, or enough for the mode.

        A regular expression is matched by the search's worker, which is stopped at the deadline
        however long one line takes; plain text is matched here, in time linear in the line.

        Raises:
            _StopError: the time limit was reached.
        """
        found: list[int] = []
        room = scan.limit - scan.hits + 1 if scan.mode == "content" else 1
        if scan.worker is not None:
            scan.tick()
            try:
                hits = scan.worker.search(
                    [line[:MATCH_WIDTH] for line in lines],
                    len(lines) if scan.mode == "count" else room,
                    scan.deadline,
                )
            except TimeoutError:
                raise _StopError("time") from None
            scan.starts = dict(hits)
            return [index for index, _start in hits]
        for index, line in enumerate(lines):
            if index % 2000 == 0:
                scan.tick()
            if matcher.search(line if scan.literal else line[:MATCH_WIDTH]):
                found.append(index)
                if scan.mode != "count" and len(found) >= room:
                    break
        return found

    @staticmethod
    def _hit_file(scan: _Search, shown: str, count: str) -> None:
        """Add a file to the list of files, or stop when the list is full.

        Raises:
            _StopError: there is no room for it: the limit is reached.
        """
        if scan.hits >= scan.limit:
            raise _StopError("more")
        scan.hits += 1
        scan.matched_files += 1
        scan.out.append(f"{shown}{count}")

    @staticmethod
    def _hit_lines(
        scan: _Search, matcher: re.Pattern[str], shown: str, lines: list[str], matched: list[int]
    ) -> None:
        """Add the matching lines of a file, with the lines around them, up to the limit.

        Raises:
            _StopError: the limit is reached.
        """
        room = scan.limit - scan.hits
        taken, over = matched[:room], len(matched) > room
        if taken:
            marked = set(taken)
            shown_lines = sorted(
                {
                    n
                    for m in taken
                    for n in range(max(0, m - scan.context), min(len(lines), m + scan.context + 1))
                }
            )
            if scan.context and scan.out:
                scan.out.append("--")
            previous = -1
            for n in shown_lines:
                if previous >= 0 and n != previous + 1:
                    scan.out.append("--")
                mark = ":" if n in marked else "-"
                start = _start(scan, matcher, n, lines[n]) if n in marked else 0
                scan.out.append(f"{shown}{mark}{n + 1}{mark} {_snippet(lines[n], start)}")
                previous = n
            scan.hits += len(taken)
            scan.matched_files += 1
        if over:
            raise _StopError("more")

    def _found(self, scan: _Search, shown: str, pattern: str, stopped: str) -> tuple[str, str]:
        """Return the result's data, and Jarvis's own note on what was left out and why."""
        looked = _snippet(pattern, 0)[:60]
        what = f'"{looked}"' if pattern else f"files named {_snippet(scan.glob, 0)}"
        where = f"{what} in {shown}"
        seen = f"looked at {_count(scan.files, 'file')}"
        if not scan.out:
            head = f"No matches for {where} ({seen})."
        elif scan.mode == "content" and pattern:
            head = (
                f"{_count(scan.hits, 'matching line')} in {_count(scan.matched_files, 'file')} "
                f"for {where} ({seen}):"
            )
        else:
            per = " (matching lines of each)" if scan.mode == "count" and pattern else ""
            by = f"for {where}" if pattern else f"named {_snippet(scan.glob, 0)} in {shown}"
            head = f"{_count(scan.hits, 'file')}{per} {by} ({seen}):"
        notes: list[str] = []
        if stopped == "more":
            notes.append("More matches exist: narrow the pattern, glob or folder, or raise limit.")
        elif stopped:
            notes.append(
                f"The search stopped {_stopped_words(stopped)}, so the rest was not searched. "
                "Narrow the folder or glob."
            )
        if scan.too_big:
            notes.append(f"{_count(scan.too_big, 'file')} too big to search passed over.")
        room = max(
            MIN_ROOM,
            self._room(shown) - inert_chars(head) - 60,
        )
        body: list[str] = []
        used = 0
        for line in scan.out:
            if body and used + inert_chars(line) + 1 > room:
                break
            body.append(line)
            used += inert_chars(line) + 1
        if len(body) < len(scan.out):
            notes.insert(
                0, f"{len(scan.out) - len(body)} more lines are not shown; narrow the search."
            )
        return "\n".join([head, *body]), " ".join(notes)

    # --- writing ------------------------------------------------------------------------------

    def bind_write(self, args: dict[str, Any]) -> dict[str, Any]:
        """Resolve the path before the question, so the yes is for that exact file.

        The bound arguments also say how many folders the write would make (`new_folders`) and,
        for `replace`, the old file's size (`old_size`, None when there is none) and which file it
        is (`old_file`: its inode and its change and modification times in nanoseconds), so the
        question names them and the write refuses when they no longer hold.

        Raises:
            FileRefusalError: the path may not be written, `create` meets an existing file, or
                the file is read-only for this user (a replace would get past that, as it
                renames a new file over the old one).
        """
        path = self._boundary.writable(str(args["path"]))
        mode = str(args.get("mode", "create"))
        shown = self._boundary.show(path)
        if path.exists() and not path.is_file():
            msg = f"{shown} is not a regular file, so it was not written."
            raise FileRefusalError(msg)
        if mode == "create" and path.exists():
            msg = f"{shown} already exists."
            raise FileRefusalError(msg, note="Ask the owner whether to replace it or add to it.")
        if path.exists() and not _writable(path.stat(follow_symlinks=False)):
            msg = f"{shown} is read-only, so it was not changed."
            raise FileRefusalError(msg)
        new_folders = 0
        while not path.parents[new_folders].exists():
            new_folders += 1
        if args.get(UNASKED_ARG) == NEW_FILE and os.path.lexists(path):
            msg = f"{shown} appeared just now, so it was not written without asking."
            raise FileRefusalError(msg)
        bound = {**args, "path": str(path), "mode": mode, "new_folders": new_folders}
        if mode in {"replace", "edit"}:
            _bind_old(bound, path, shown, single=path.is_relative_to(self._boundary.home))
        return bound

    def unasked(self, args: dict[str, Any]) -> str:
        """Return why a write needs no question, or "" when it asks as usual (ADR 0025).

        In the workspace a write that makes a new file, or changes one Jarvis made there, is the
        owner's own request done in Jarvis's own folder: nothing of theirs is lost. Replacing or
        adding to a file the owner put there, or one Jarvis made that was swapped, changed or
        given a second name since, asks. So does a hidden name (`.envrc`, `.vscode`: files that
        act on their own) and any write while the workspace is no longer the owner's alone.
        The policy still asks after outside text, whatever this says; the write itself holds to
        what is said here (`bind_write`, `write_file`).
        """
        try:
            path = self._boundary.writable(str(args["path"]))
        except FileRefusalError, KeyError:
            return ""
        if (
            not self._boundary.in_workspace(path)
            or self._boundary.hidden_in_workspace(path)
            or self._boundary.workspace_trouble()
        ):
            return ""
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return NEW_FILE
        except OSError:
            return ""
        return MADE_FILE if self._ours(path, info) else ""

    def _ours(self, path: Path, info: os.stat_result) -> bool:
        """Whether `info` describes a regular file with one name that Jarvis made at `path`."""
        return (
            self._made is not None
            and stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and self._made.made(path, info)
        )

    def _remembered(self, path: Path, folder: int, claim: object) -> bool:
        """Return whether the file at `path`, before a write, is new or one Jarvis made.

        A write that was let through unasked (`claim`) must still find what was judged.

        Raises:
            FileRefusalError: the write was bound as to a file Jarvis made, and that file is not
                the one now there (swapped, changed or given a second name since).
        """
        if not self._boundary.in_workspace(path) or self._made is None:
            return False
        try:
            info = os.stat(path.name, dir_fd=folder, follow_symlinks=False)
        except FileNotFoundError:
            ours = True
        except OSError:
            ours = False
        else:
            ours = self._ours(path, info)
        if claim == MADE_FILE and not ours:
            shown = self._boundary.show(path)
            msg = f"{shown} changed after the owner was asked, so it was not written."
            raise FileRefusalError(msg)
        return ours

    def _remember(self, path: Path, folder: int) -> None:
        """Note that the file just written at `path` is Jarvis's."""
        if self._made is None:
            return
        with contextlib.suppress(OSError):
            self._made.record(path, os.stat(path.name, dir_fd=folder, follow_symlinks=False))

    def _ready_workspace(self, path: Path, shown: str) -> tuple[int, Callable[[int], None]] | None:
        """Before a write into the workspace: judge the folder again, and make it if it is gone.

        Returns the check to run on the workspace folder as `_open_folder` opens it, so the
        folder written through is the one judged here, or None for a path outside it.

        Raises:
            FileRefusalError: the workspace is no longer a folder of the owner's alone, or cannot
                be made.
        """
        boundary, given = self._boundary, self._boundary.workspace_given
        if not boundary.in_workspace(path) or given is None or boundary.workspace is None:
            return None
        problem = boundary.workspace_trouble() or workspace_problem(given, create=True)
        judged = (0, 0)
        if not problem:
            try:
                info = os.lstat(given)
            except OSError as exc:
                log.warning("workspace %s cannot be read: %s", given, exc)
                problem = "cannot be read"
            else:
                judged = (info.st_dev, info.st_ino)
        if problem:
            msg = f"The workspace {problem}, so {shown} was not written."
            raise FileRefusalError(msg)

        def vet(fd: int) -> None:
            """Judge the workspace folder as opened: the one judged just now, still the owner's.

            Raises:
                FileRefusalError: it is another folder than the one judged, or no longer safe.
            """
            info = os.fstat(fd)
            reason = (
                "is not the folder it was a moment ago"
                if (info.st_dev, info.st_ino) != judged
                else folder_problem(info)
            )
            if reason:
                msg = f"The workspace {reason}, so {shown} was not written."
                raise FileRefusalError(msg)

        return len(boundary.workspace.parts) - 2, vet

    def _verifier(self, path: Path, changed: str) -> Callable[[os.stat_result], None]:
        """Return the check that a file opened for a "made by Jarvis" write is still that file."""

        def verify(info: os.stat_result) -> None:
            if not self._ours(path, info):
                raise FileRefusalError(changed)

        return verify

    def write_summary(self, args: dict[str, Any]) -> str:
        """Return the confirmation question's words: how, which file, and what is made.

        It is a sentence the owner can follow by ear: the file by its name and the folder it is
        in, with no path symbols, counts or sizes.
        """
        path = Path(str(args.get("path", "")))
        where = self._said_file(path)
        mode = str(args.get("mode"))
        if mode == "edit":
            return f"change {where}"
        verb = {"replace": "replace", "append": "add to"}.get(mode, "create")
        text = f"{verb} {'the file ' if verb == 'create' else ''}{where}"
        new = int(args.get("new_folders") or 0) if path.is_absolute() else 0
        if new:
            made = [p.name for p in path.parents[:new]]
            noun = "folder" if new == 1 else "folders"
            text += f", making the new {noun} {_listed(made[::-1])}"
        return text

    def _said_file(self, path: Path) -> str:
        """Say a file by its name and the folders it is in: "notes.md in Jarvis in Documents".

        Control characters in a name are shown as marks, so a name cannot add a line.
        """
        if not path.is_absolute():
            names = [path.name, *reversed(path.parent.parts)] if path.name else ["a file"]
            return " in ".join(_printable(name) for name in names)
        folder = self._boundary.show(path.parent).removeprefix("~/")
        if folder == "~":
            return f"{_printable(path.name)} in your home folder"
        names = [path.name, *reversed([part for part in folder.split("/") if part])]
        return " in ".join(_printable(name) for name in names)

    @staticmethod
    def write_preview(args: dict[str, Any]) -> str:
        """Return the first lines of what a write puts in, for a window to show under the question.

        Control characters are shown as marks, so the text cannot steer the terminal.
        """
        lines = str(args.get("content", "")).splitlines()
        shown = [_printable(line) for line in lines[:PREVIEW_LINES]]
        rest = len(lines) - PREVIEW_LINES
        if rest > 0:
            shown.append(f"(and {rest} more line{'' if rest == 1 else 's'})")
        return "\n".join(shown)

    def write_file(self, args: dict[str, Any]) -> Result:
        """Write the confirmed file, if what was asked about still holds.

        Raises:
            FileRefusalError: the path, its folders or the old file changed since the question,
                the file is hard-linked under home (for `append`), or the write failed.
        """
        path = Path(str(args["path"]))
        again = self._boundary.writable(str(path))
        shown = self._boundary.show(path)
        changed = f"{shown} changed after the owner was asked, so it was not written."
        if again != path:
            raise FileRefusalError(changed)
        vet = self._ready_workspace(path, shown)
        claim = args.get(UNASKED_ARG)
        mode, content = _how_written(args, changed)
        try:
            folder = _open_folder(path.parent, create=int(args.get("new_folders") or 0), vet=vet)
        except FileRefusalError:
            raise
        except OSError as exc:
            if exc.errno in _SWAPPED or isinstance(exc, FileNotFoundError):
                raise FileRefusalError(changed) from exc
            log.warning("%s could not be written: %s", shown, exc)
            msg = f"{shown} could not be written."
            raise FileRefusalError(msg) from exc
        target = _Target(
            folder,
            path.name,
            shown,
            single=path.is_relative_to(self._boundary.home),
            old=_named(args.get("old_size"), args.get("old_file")),
            verify=self._verifier(path, changed) if claim == MADE_FILE else None,
        )
        try:
            ours = self._remembered(path, folder, claim)
            content = _in_full(target, path, mode, content, args)
            _write(target, content.encode("utf-8"), "replace" if mode == "edit" else mode)
            if ours:
                self._remember(path, folder)
        except FileExistsError as exc:
            msg = f"{shown} already exists."
            raise FileRefusalError(
                msg, note="Ask the owner whether to replace it or add to it."
            ) from exc
        except FileRefusalError:
            raise
        except OSError as exc:
            log.warning("%s could not be written: %s", shown, exc)
            msg = f"{shown} could not be written."
            raise FileRefusalError(msg) from exc
        finally:
            os.close(folder)
        sentence = _written(mode, shown, content, args)
        # The full path and its link for the model, which otherwise guesses what "~" is.
        where = (
            f"Its full path is {path}; as a link: {path.as_uri()}. "
            "For tools only: never read it out."
        )
        return Result(sentence, spoken=sentence, note=where)

    # --- the operations -----------------------------------------------------------------------

    def operations(self) -> list[Operation]:
        """Return `list_dir`, `read_file`, `search_files` and `write_file`."""
        part = self._part_chars
        path = {
            "type": "string",
            "minLength": 1,
            "maxLength": MAX_PATH,
            "description": "Starts with ~/",
        }
        return [
            Operation(
                "list_dir",
                "List a folder on the owner's PC, with sizes and dates. Never guess a path: list "
                "the likely folder first.",
                {
                    "type": "object",
                    "properties": {
                        "path": path,
                        "pattern": {
                            "type": "string",
                            "maxLength": 100,
                            "description": "Only names like this, such as *.md",
                        },
                        "hidden": {
                            "type": "boolean",
                            "default": False,
                            "description": "Also list hidden (dot) files",
                        },
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                },
                self.list_dir,
                side_effect=False,
                first_note=LIST_NOTE,
                spoken_summary=lambda a: f"list {a.get('path', 'that folder')}",
            ),
            Operation(
                "read_file",
                "Read a text file in parts, or see a picture file.",
                {
                    "type": "object",
                    "properties": {
                        "path": path,
                        "from_line": {"type": "integer", "minimum": 1, "maximum": 10_000_000},
                        "from_char": {"type": "integer", "minimum": 1, "maximum": MAX_READ_BYTES},
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                },
                self.read_file,
                side_effect=False,
                first_note=READ_NOTE,
                spoken_summary=lambda a: f"read {a.get('path', 'that file')}",
            ),
            Operation(
                "search_files",
                "Find which file mentions something, or a file by name, in a folder and below it, "
                "then read_file the one it names. Use it, not a shell command.",
                {
                    "type": "object",
                    "properties": {
                        "path": {**path, "description": "Folder to search, such as ~/Projects"},
                        "pattern": {
                            "type": "string",
                            "maxLength": MAX_PATTERN,
                            "description": "Text to find in files; leave out to find by glob only",
                        },
                        "glob": {
                            "type": "string",
                            "maxLength": 100,
                            "description": "Only files named like this, such as *.py",
                        },
                        "mode": {
                            "type": "string",
                            "enum": ["content", "files", "count"],
                            "default": "content",
                            "description": "Matching lines, just the files, or matches per file",
                        },
                        "regex": {
                            "type": "boolean",
                            "default": False,
                            "description": "Read pattern as a regular expression",
                        },
                        "case_insensitive": {"type": "boolean", "default": False},
                        "context": {
                            "type": "integer",
                            "minimum": 0,
                            "maximum": 3,
                            "default": 0,
                            "description": "Lines to show around each match",
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": MAX_SEARCH_LIMIT,
                            "default": SEARCH_LIMIT,
                        },
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                },
                self.search_files,
                clamped=frozenset({"context", "limit"}),
                side_effect=False,
                first_note=SEARCH_NOTE,
                verbatim=frozenset({"pattern"}),
                spoken_summary=lambda a: f"search {a.get('path', 'those files')}",
            ),
            Operation(
                "write_file",
                "Write a text file: create (the default) makes a new one; to change one, read it "
                "first, then edit (find, exactly as read, becomes content), replace or append. "
                "Past content's limit, write in parts: create, then append.",
                {
                    "type": "object",
                    "properties": {
                        "path": path,
                        "content": {"type": "string", "maxLength": part},
                        "mode": {
                            "type": "string",
                            "enum": ["create", "replace", "append", "edit"],
                        },
                        "find": {"type": "string", "maxLength": part},
                    },
                    "required": ["path", "content"],
                    "additionalProperties": False,
                },
                self.write_file,
                default_class=OpClass.CONFIRM,
                first_note=WRITE_NOTE,
                spoken_summary=self.write_summary,
                prepare=self.bind_write,
                preview=self.write_preview,
                hashed=frozenset({"content", "find"}),
                verbatim=frozenset({"content", "find"}),
                unasked=self.unasked,
            ),
        ]


# What the tool says of itself the first time it works in a conversation (`first_note`).
LIST_NOTE = (
    "Paths start with ~/. Narrow a big folder with pattern, and list a subfolder rather than guess "
    "a path."
)
SEARCH_NOTE = (
    "This finds which file mentions the words: read_file the one it names, not file after file."
)
READ_NOTE = (
    "Keys, tokens, password stores and browser profiles are never read, whatever the path: when "
    "one is refused, say why in a few words and don't try another way."
)
WRITE_NOTE = (
    "To change a file, read it first, then use edit (find exactly as read) or replace; content is "
    "the complete text, never 'rest unchanged'. Text files only."
)


@dataclass(frozen=True, slots=True)
class _Target:
    """The file a confirmed write goes to: its folder's descriptor and what was asked about."""

    folder: int
    name: str
    shown: str
    single: bool  # refuse a file with a second name on disk (under home)
    old: tuple[int, ...] | None  # for `replace`: the file the question named (`_state`), or none
    verify: Callable[[os.stat_result], None] | None = None  # for the file as opened (a made one)


def _identity(info: os.stat_result) -> list[int]:
    """Return what tells one file apart from another of the same size, or from itself rewritten.

    A file swapped in by a rename has another inode; one rewritten in place has a new change
    time, which, unlike the modification time, no one can set back.
    """
    return [info.st_ino, info.st_mtime_ns, info.st_ctime_ns]


def _writable(info: os.stat_result) -> bool:
    """Whether the file's write bit for this user is set, read from its mode, root or not."""
    if info.st_uid == os.geteuid():
        return bool(info.st_mode & stat.S_IWUSR)
    if info.st_gid in {os.getegid(), *os.getgroups()}:
        return bool(info.st_mode & stat.S_IWGRP)
    return bool(info.st_mode & stat.S_IWOTH)


def _state(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_size, *_identity(info))


def _named(size: object, identity: object) -> tuple[int, ...] | None:
    """Return the bound old file as `_state` gives it, None when the question named none."""
    if not isinstance(size, int) or not isinstance(identity, list):
        return None
    return (size, *(int(part) for part in cast("list[int]", identity)))


def _write(target: _Target, data: bytes, mode: str) -> None:
    """Write `data` into the folder's own descriptor, never through a link at the last name.

    `create` makes a new file only; `append` adds to the end; `replace` writes a fresh file
    beside it, with the old file's read and write permissions, and renames it over, so a reader
    sees the old content or the new.

    Raises:
        FileRefusalError: the old file is not the one the question named, or (for `append`) it
            is not a regular file or is hard-linked when `target.single`.
    """
    folder, name = target.folder, target.name
    if mode == "replace":
        old = _check_replaced(target)
        if old is not None and target.verify is not None:
            target.verify(old)
        carried = None if old is None else stat.S_IMODE(old.st_mode) & _CARRIED_MODE
        temp = f".{name}.{secrets.token_hex(6)}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open(temp, flags, FILE_MODE if carried is None else 0o600, dir_fd=folder)
        try:
            _fill(fd, data, mode=carried)
            os.replace(temp, name, src_dir_fd=folder, dst_dir_fd=folder)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temp, dir_fd=folder)
            raise
        return
    extra = os.O_EXCL if mode == "create" else os.O_APPEND
    flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC | extra
    fd = os.open(name, flags, FILE_MODE, dir_fd=folder)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or (target.single and info.st_nlink > 1):
        os.close(fd)
        msg = f"{target.shown} has another name on disk (a hard link), so it was not written."
        if not stat.S_ISREG(info.st_mode):
            msg = f"{target.shown} is not a regular file, so it was not written."
        raise FileRefusalError(msg)
    if mode == "append" and target.verify is not None:
        try:  # the file as opened, not as looked at a moment ago, is what was judged
            target.verify(info)
        except FileRefusalError:
            os.close(fd)
            raise
    _fill(fd, data)


def _how_written(args: dict[str, Any], changed: str) -> tuple[str, str]:
    """Return how a confirmed write writes (its mode) and the text it puts in.

    A write let through as "a new file" makes the file exclusively, whatever its mode: one that
    appeared since is the owner's, and was never asked about. A whole file (`create`, `replace`)
    ends in a line break unless it is empty; an `append` or an edit's text is put in as it is,
    since a file written in parts may be cut anywhere.

    Raises:
        FileRefusalError: an edit was judged as making a new file (there was none to change).
    """
    claim = args.get(UNASKED_ARG)
    asked = str(args.get("mode", "create"))
    if asked == "edit" and claim == NEW_FILE:
        raise FileRefusalError(changed)
    content = str(args["content"])
    if asked in {"create", "replace"} and content and not content.endswith("\n"):
        content += "\n"
    return ("create" if claim == NEW_FILE else asked), content


def _in_full(target: _Target, path: Path, mode: str, content: str, args: dict[str, Any]) -> str:
    """Return the whole new text of the file: `content`, or for an edit the file with it in.

    An edit reads the file through the folder as opened, and only the file the question named;
    one that changed, or no longer holds the passage once, is refused (`FileRefusalError`).
    """
    if mode != "edit":
        return content
    text = _read_text(path, target.shown, target.folder, target.old, single=target.single)
    return _edited(text, args, target.shown)


def _written(mode: str, shown: str, content: str, args: dict[str, Any]) -> str:
    """Return the sentence that says what a write did, the file by its name."""
    del content, args
    name = shown.rsplit("/", 1)[-1]
    done = {"edit": "Changed", "replace": "Replaced", "append": "Added to"}.get(mode, "Created")
    return f"{done} {name}."


def _bind_old(bound: dict[str, Any], path: Path, shown: str, *, single: bool) -> None:
    """Bind the file a `replace` or `edit` changes: its size and identity, None when it is absent.

    Raises:
        FileRefusalError: an `edit` meets no file, or a passage missing or not unique (said now,
            before any question), or the file is hard-linked when `single`.
    """
    try:
        old = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        bound["old_size"] = bound["old_file"] = None
    else:
        if single and old.st_nlink > 1:
            msg = f"{shown} has another name on disk (a hard link), so it was not written."
            raise FileRefusalError(msg)
        bound["old_size"], bound["old_file"] = old.st_size, _identity(old)
    if bound["mode"] != "edit":
        return
    if bound["old_size"] is None:
        msg = f"There is no file at {shown} to change."
        raise FileRefusalError(msg, note="Create it instead.")
    _edited(_read_text(path, shown, single=single), bound, shown)


def _read_text(
    path: Path,
    shown: str,
    folder: int | None = None,
    named: tuple[int, ...] | None = None,
    *,
    single: bool = False,
) -> str:
    """Return the text of the file an `edit` changes, never through a link at its last name.

    With `folder` it is read by name from that open folder, and must be the file `named` (its
    `_state`), the one the question was about.

    Raises:
        FileRefusalError: it is not a regular file, not that file, hard-linked when `single`, too
            long or not UTF-8 text.
    """
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        fd = (
            os.open(path.name, flags, dir_fd=folder) if folder is not None else os.open(path, flags)
        )
    except OSError as exc:
        log.warning("%s could not be read: %s", shown, exc)
        msg = f"{shown} could not be read."
        raise FileRefusalError(msg) from exc
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or (folder is not None and _state(info) != named):
            msg = f"{shown} changed after the owner was asked, so it was not written."
            raise FileRefusalError(msg)
        if single and info.st_nlink > 1:
            msg = f"{shown} has another name on disk (a hard link), so it was not written."
            raise FileRefusalError(msg)
        if info.st_size > MAX_READ_BYTES:
            msg = f"{shown} is too long to edit in place; replace it instead."
            raise FileRefusalError(msg)
        data = handle.read(MAX_READ_BYTES + 1)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        msg = f"{shown} is not UTF-8 text, so it was not edited."
        raise FileRefusalError(msg) from exc


def _edited(text: str, args: dict[str, Any], shown: str) -> str:
    """Return `text` with the one passage `find` names changed to `content`.

    Raises:
        FileRefusalError: `find` is missing, or not found exactly once.
    """
    find, new = str(args.get("find", "")), str(args.get("content", ""))
    if not find:
        msg = "An edit needs find: the exact text to change."
        raise FileRefusalError(msg)
    count = text.count(find)
    if count != 1:
        msg = (
            f"{shown} does not contain that text; read it again and copy the passage exactly."
            if count == 0
            else f"{shown} contains that text {count} times; give more of the lines around it."
        )
        raise FileRefusalError(msg)
    return text.replace(find, new, 1)


def _check_replaced(target: _Target) -> os.stat_result | None:
    """Return the old file of a `replace`, refused unless it is the one the question named.

    Raises:
        FileRefusalError: there is a file where the question named none, none where it named
            one, another file or this one changed (size, inode, times), or something other than
            a regular file.
    """
    try:
        info = os.stat(target.name, dir_fd=target.folder, follow_symlinks=False)
    except FileNotFoundError:
        info = None
    found = None if info is None else _state(info)
    if (info is not None and not stat.S_ISREG(info.st_mode)) or found != target.old:
        msg = f"{target.shown} changed after the owner was asked, so it was not written."
        raise FileRefusalError(msg)
    if target.single and info is not None and info.st_nlink > 1:
        msg = f"{target.shown} has another name on disk (a hard link), so it was not written."
        raise FileRefusalError(msg)
    return info


def _fill(fd: int, data: bytes, *, mode: int | None = None) -> None:
    """Write `data` to the open file and close it, first setting its `mode` when one is given."""
    with os.fdopen(fd, "wb") as handle:
        if mode is not None:
            os.fchmod(handle.fileno(), mode)
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
