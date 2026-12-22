"""Where Jarvis may read and write files: the roots, the workspace and what is never touched.

`Boundary` resolves every path through its links before it is judged, so a link inside a root
cannot lead out of it, and a link to a secret is refused as the secret. Some things are never
read or written whatever the roots say: keys, tokens, password stores, browser profiles and
Jarvis's own state (`SECRET_NAMES`, `SECRET_PATHS`, plus the owner's `files.deny`). Hidden files
and folders under home stay shut unless `files.hidden_allow` opens them; inside the workspace a
hidden name is no bar (only secrets and version-control folders are). In a web chat's sandbox no
name is (`Boundary.opens_every_name`). Opening a path, one name at a time, is
`jarvis_host.pc.files`'s.
"""

import fnmatch
import glob
import os
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from jarvis.config import SYSTEM_FOLDER_NAMES, ConfigError, deny_pattern, workspace_refusal
from jarvis.operations import OperationError, OperationRefusedError
from jarvis.policy import Origin
from jarvis_host.pc.workspace import workspace_path, workspace_problem

if TYPE_CHECKING:
    from collections.abc import Iterable

    from jarvis.config import FilesConfig

# Files that hold a key, a token or a login, by names nothing else uses (shell-style, matched
# case-blind). Never served to others, even from a workspace whose every name opens.
CREDENTIAL_NAMES = (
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
    "credentials.json",
    "client_secret*.json",
    "*.token",
    ".*history",
    ".histfile",
    "cookies.sqlite*",
    "login data*",
)
# Data files that hold logins by their usual names. A page or a script may well be called that, so
# only what is served to others is measured against these.
_DATA = ("cfg", "conf", "csv", "db", "env", "ini", "json", "sqlite", "toml", "txt", "yaml", "yml")
_CREDENTIAL_DATA = (
    # `secrets.yaml`, `app-secrets.json` and `secrets.local.yaml`, not `password-reset.json`.
    *(
        f"{before}{name}{between}{ending}"
        for name in ("secrets", "passwords", "credentials", "service[-_]account", "serviceaccount")
        for before in ("", "*[-_.]")
        for between in (".", ".*.")
        for ending in _DATA
    ),
    # One of them alone also names a dialog, a translation or an animation (`reset-password.json`).
    *(f"{name}.{ending}" for name in ("secret", "password", "credential") for ending in _DATA),
    "*client[-_]secret*.json",
    "*.tfstate",
    "*.tfstate.*",
)
# Names never read, listed or written, wherever they are. The patterns below also match ordinary
# project files (`password-reset.tsx`), which open where `Boundary.opens_every_name` is set.
SECRET_NAMES = (
    *CREDENTIAL_NAMES,
    "*credential*",
    "*secret*",
    "*password*",
    "*_history",
    "cookies",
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
# Folders whose contents run programs (hooks): never written, even in the workspace on the PC.
VERSION_CONTROL = frozenset({".git", ".hg", ".svn"})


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


def inside_roots(path: Path, roots: Iterable[Path]) -> bool:
    """Return whether a resolved path is one of the roots, or inside one."""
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


def _named(names: Iterable[str], patterns: Iterable[str]) -> bool:
    """Return whether one of the names matches one of the patterns, case-blind."""
    folded = [name.casefold() for name in names]
    return any(fnmatch.fnmatchcase(name, p.casefold()) for p in patterns for name in folded)


def credential_file(parts: Iterable[str]) -> bool:
    """Return whether a path, given by its parts, is a credential file or version-control data."""
    return _named(parts, (*CREDENTIAL_NAMES, *_CREDENTIAL_DATA, *VERSION_CONTROL))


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
    # A web chat's sandbox holds only its user's own files: every name there opens but `deny`'s
    # (ADR 0067). What is served to others leaves credential files out all the same (`unserved`).
    opens_every_name: bool = False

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
            opens_every_name=config.opens_every_name,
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
        if inside_roots(path, self.protected):
            return True
        base = self._base(path)
        below = path.relative_to(base).parts if base is not None else path.parts
        if _named(below, self.deny) or (not self.opens_every_name and _named(below, SECRET_NAMES)):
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

    def unserved(self, path: Path) -> bool:
        """Return whether a preview or a site must leave a resolved path out."""
        base = self._base(path)
        below = path.relative_to(base).parts if base is not None else path.parts
        return self.secret(path) or credential_file(below)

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

    def _tool_result_path(self, raw: str) -> Path | None:
        """Map `/tmp/tool-results/<session>/<file>` to `<workspace>/.tmp/tool-results/...`.

        Refuses any symlink along `.tmp`, `tool-results`, or the child components and requires
        the resolved path to stay inside both the canonical workspace and `read_roots`.
        """
        max_depth = 2
        cleaned = raw.strip()
        prefix = "/tmp/tool-results/"  # ruff: ignore[hardcoded-temp-file] - sandboxed scratch path
        if self.workspace is None or not cleaned.startswith(prefix):
            return None
        rel = cleaned[len(prefix) :]
        parts = [part for part in rel.split("/") if part]
        if (
            not parts
            or len(parts) > max_depth
            or any(
                part in {".", ".."}
                or part.startswith(".")
                or not all(ch.isalnum() or ch in "._-" for ch in part)
                for part in parts
            )
        ):
            return None
        ws = Path(os.path.realpath(self.workspace))
        cur = ws
        for segment in (".tmp", "tool-results", *parts):
            cur /= segment
            if cur.is_symlink():
                return None
        base = ws / ".tmp" / "tool-results"
        target = Path(os.path.realpath(cur))
        if (
            target != cur
            or not target.is_relative_to(base)
            or target == base
            or not inside_roots(target, self.read_roots)
        ):
            return None
        return target

    def readable(self, raw: str, *, folder: bool = False) -> Path:
        """Return the resolved path to read, or to list when `folder`.

        Raises:
            FileBoundaryError: it is outside the read roots, private, or hidden and not opened.
        """
        if not folder and (persisted := self._tool_result_path(raw)) is not None:
            if self.secret(persisted):
                msg = (
                    f"{self.show(persisted)} is private (keys, tokens or logins), "
                    "so it was not read."
                )
                raise FileBoundaryError(msg)
            return persisted
        path = self._resolve(raw)
        if not inside_roots(path, self.read_roots):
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
        if self.workspace is not None and path.is_relative_to(self.workspace / ".tmp"):
            msg = f"{self.show(path)} is internal scratch storage, so it cannot be written."
            raise FileBoundaryError(msg)
        roots = [root for root in self.write_roots if path.is_relative_to(root) and path != root]
        if not roots:
            msg = f"{self.show(path)} is outside the folders that may be written to."
            raise FileBoundaryError(msg)
        root = max(roots, key=lambda root: len(root.parts))
        below = path.relative_to(root).parts
        if root == self.workspace:
            if not self.opens_every_name and _named(below, VERSION_CONTROL):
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
