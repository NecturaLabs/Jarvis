"""Persistent, independently sized filesystem images for browser profiles."""

import contextlib
import functools
import hashlib
import io
import os
import posixpath
import re
import shutil
import stat
import subprocess
import threading
import time
import unicodedata
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, cast, override
from uuid import uuid4

from jarvis import contract, files
from jarvis.artifacts import ARTIFACTS_DIR
from jarvis.files import alone_in, hold
from jarvis.textfiles import preview_text

if TYPE_CHECKING:
    from collections.abc import Buffer, Callable, Generator, Iterator

WORKSPACE_BYTES = 10_000_000_000
MAX_LIST_ENTRIES = 200
MAX_TOTAL_ENTRIES = 100_000
_total_scans = threading.BoundedSemaphore(2)
MAX_PREVIEW_BYTES = 131_072
MAX_EDIT_BYTES = MAX_PREVIEW_BYTES
MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024
MAX_UPLOAD_BYTES = MAX_DOWNLOAD_BYTES
MAX_ZIP_FILES = 100_000
READ_PIECE = 256 * 1024
_ZIP_TIMES = ((1980, 1, 1, 0, 0, 0), (2107, 12, 31, 23, 59, 58))
_ZIP64_FROM = 1 << 30  # a file this size may not fit a plain zip entry
_ZIP_ENTRY_BYTES = 150  # what an entry adds to a zip beside its content and its name, twice
_MAX_ZIP_NAMES = 16 * 1024 * 1024  # bytes of names in one zip: they are held until its end
MAX_REL_PATH: int = contract.LIMITS["file_path"]["characters"]
MAX_PATH_DEPTH: int = contract.LIMITS["file_path"]["depth"]
MAX_NAME_BYTES = 255
_DEEPEST_HELD = 128  # folders below one another that a delete holds at a time
MAX_RENAME_SIBLINGS = 10_000
_PATH_MARKS = frozenset("/\\\u2044\u2215\u29f8")
_PROFILE_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,127}")
# The workspace's own scratch folder, mounted as /tmp for its commands. It outlasts a command, so a
# build or a download can stage files there across commands, and is swept before a command runs:
# what went unused for a day goes, then the oldest while it holds more than `TMP_MAX_BYTES`.
TMP_DIR = ".tmp"
TMP_IDLE_S = 86_400.0
TMP_MAX_BYTES = 2 * 1024**3
TMP_SWEEP_EVERY_S = 600.0
TMP_MAX_WALK = 200_000  # entries looked at in one sweep; past it, the rest count as in use
_SYSTEM_DIRS = frozenset({"lost+found", TMP_DIR})  # at the image root, never workspace files
_swept: dict[str, float] = {}
_swept_lock = threading.Lock()


class WorkspaceStaleError(Exception):
    """The selected file changed since its preview was opened."""


class WorkspaceTooLargeError(Exception):
    """A workspace download exceeded the size or file count limit."""


_ANYWHERE = Path("/workspace")  # the parts of a path are the same below any folder


def _clean_parts(root: Path, rel: str) -> list[str]:
    """Split and validate a workspace-relative path with no traversal or special segments.

    Raises:
        ValueError: the relative path is malformed or attempts traversal.
    """
    if not rel or rel == ".":
        return []
    if len(rel) > MAX_REL_PATH or rel.startswith("/") or "\\" in rel or "\x00" in rel:
        raise ValueError
    # Reject even traversal that would normalize back into the workspace.
    if any(part in {".", ".."} for part in rel.split("/")):
        raise ValueError
    # Include the separator so a sibling with the same prefix cannot match. This
    # is lexical only. The fd walk below still forbids following any symlink.
    prefix = os.path.normpath(root.absolute()).rstrip("/") + "/"
    candidate = os.path.normpath(prefix + rel)
    if not candidate.startswith(prefix):
        raise ValueError
    parts = candidate[len(prefix) :].split("/")
    if len(parts) > MAX_PATH_DEPTH or parts[0] in _SYSTEM_DIRS:
        raise ValueError
    return parts


def _leaf(name: str) -> str:
    """An fd-relative open must consume exactly one child name.

    Raises:
        ValueError: the name is empty, a dot segment or a multi-part path.
    """
    leaf = posixpath.basename(name)
    if leaf != name or leaf in {"", ".", ".."} or "\\" in leaf or "\x00" in leaf:
        raise ValueError
    return leaf


def _open_dir(root: Path, parts: list[str]) -> int:
    """Walk `parts` below `root` without following any symlink; caller closes the returned fd."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(root, flags)
    try:
        for part in parts:
            nxt = os.open(_leaf(part), flags, dir_fd=fd)
            os.close(fd)
            fd = nxt
    except BaseException:
        os.close(fd)
        raise
    return fd


def list_dir(root: Path, rel: str = "") -> dict[str, object]:
    """List regular files and subdirectories inside `root` without following symlinks."""
    parts = _clean_parts(root, rel)
    prefix = "/".join(parts)
    dir_fd = _open_dir(root, parts)
    entries: list[dict[str, object]] = []
    truncated = False
    try:
        with os.scandir(dir_fd) as it:
            for entry in it:
                if not parts and entry.name in _SYSTEM_DIRS:
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISDIR(info.st_mode):
                    kind = "dir"
                elif stat.S_ISREG(info.st_mode):
                    kind = "file"
                else:
                    continue
                if len(entries) >= MAX_LIST_ENTRIES:
                    truncated = True
                    break
                entry_path = f"{prefix}/{entry.name}" if prefix else entry.name
                entries.append(
                    {
                        "name": entry.name,
                        "path": entry_path,
                        "kind": kind,
                        "size": info.st_size,
                        "mtime": int(info.st_mtime),
                        **({"revision": file_revision(info)} if kind == "file" else {}),
                    }
                )
    finally:
        os.close(dir_fd)
    entries.sort(key=lambda item: (item["kind"] != "dir", str(item["name"]).lower()))
    return {"path": prefix, "entries": entries, "truncated": truncated}


def _count_tree(parent: int, name: str, depth: int, budget: list[int]) -> tuple[int, int]:
    """Count regular file entries and logical bytes. Never open their contents.

    Raises:
        WorkspaceTooLargeError: the tree exceeds the depth or entry budget.
    """
    if depth > MAX_PATH_DEPTH:
        raise WorkspaceTooLargeError
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
    count = size = 0
    try:
        with os.scandir(fd) as entries:
            for entry in entries:
                budget[0] -= 1
                if budget[0] < 0:
                    raise WorkspaceTooLargeError
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISREG(info.st_mode):
                    count += 1
                    size += info.st_size
                elif stat.S_ISDIR(info.st_mode):
                    files, total = _count_tree(fd, entry.name, depth + 1, budget)
                    count += files
                    size += total
    finally:
        os.close(fd)
    return count, size


def folder_totals(root: Path, rel: str) -> dict[str, dict[str, int]]:
    """Summarize the child folders of one listing, omitting incomplete totals."""
    totals: dict[str, dict[str, int]] = {}
    if not _total_scans.acquire(blocking=False):
        return totals
    try:
        rows = cast("list[dict[str, object]]", list_dir(root, rel)["entries"])
        parent = _open_dir(root, _clean_parts(root, rel))
        budget = [MAX_TOTAL_ENTRIES]
        try:
            for row in rows:
                if row["kind"] != "dir" or budget[0] < 0:
                    continue
                try:
                    count, size = _count_tree(parent, str(row["name"]), 1, budget)
                except OSError, WorkspaceTooLargeError:
                    continue
                totals[str(row["path"])] = {"files": count, "bytes": size}
        finally:
            os.close(parent)
    finally:
        _total_scans.release()
    return totals


def read_preview(root: Path, rel: str, *, limit: int = MAX_PREVIEW_BYTES) -> dict[str, object]:
    """Read up to `limit` bytes of a regular file inside `root` without following symlinks.

    Raises:
        ValueError: `rel` is malformed or points to the root directory.
        OSError: the file is missing, not a regular file, or traverses a symlink.
    """
    parts = _clean_parts(root, rel)
    if not parts:
        raise ValueError
    parent_fd = _open_dir(root, parts[:-1])
    leaf = parts[-1]
    file_fd = -1
    try:
        file_fd = os.open(
            _leaf(leaf),
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
            dir_fd=parent_fd,
        )
        info = os.fstat(file_fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError
        chunks: list[bytes] = []
        remaining = limit + 1
        while remaining > 0:
            chunk = os.read(file_fd, min(remaining, 32768))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        if info.st_nlink != 1 or file_revision(os.fstat(file_fd)) != file_revision(info):
            raise OSError
    finally:
        if file_fd >= 0:
            os.close(file_fd)
        os.close(parent_fd)
    truncated = len(raw) > limit
    data = raw[:limit]
    content = preview_text(data, truncated=truncated)
    binary = content is None
    return {
        "revision": file_revision(info),
        "path": "/".join(parts),
        "name": leaf,
        "size": info.st_size,
        "binary": binary,
        "truncated": truncated and not binary,
        "content": content or "",
    }


def file_revision(info: os.stat_result) -> str:
    """Hash file identity and metadata, including change time, for optimistic writes."""
    fields = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    return hashlib.sha256(":".join(map(str, fields)).encode()).hexdigest()


def _rename_name(raw: str) -> str:
    """Normalize a visible filename, rejecting disguised path characters and controls.

    Raises:
        ValueError: the name is empty, hidden, too long or otherwise unsafe.
    """
    name = unicodedata.normalize("NFC", raw)
    checked = unicodedata.normalize("NFKC", name)
    pathlike = not checked or checked.startswith(".") or any(c in _PATH_MARKS for c in checked)
    hidden_text = any(unicodedata.category(c) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for c in name)
    if pathlike or hidden_text or checked != checked.strip() or len(name.encode()) > MAX_NAME_BYTES:
        msg = "Use a visible filename with no slashes, control characters or edge spaces."
        raise ValueError(msg)
    return name


def _same_entry(parent_fd: int, name: str, expected: os.stat_result) -> bool:
    return os.path.samestat(expected, os.stat(name, dir_fd=parent_fd, follow_symlinks=False))


def _unlink_renamed(parent_fd: int, source: str, name: str, expected: os.stat_result) -> None:
    if not _same_entry(parent_fd, source, expected) or not _same_entry(parent_fd, name, expected):
        raise OSError
    os.unlink(source, dir_fd=parent_fd)


def _check_rename_siblings(parent_fd: int, source: str, name: str) -> None:
    """Refuse collisions with older, non-normalized names without an unbounded scan.

    Raises:
        FileExistsError: an equivalent name is already present.
        OSError: there are too many sibling entries to check.
    """
    with os.scandir(parent_fd) as entries:
        for index, entry in enumerate(entries):
            if index >= MAX_RENAME_SIBLINGS:
                raise OSError
            if entry.name != source and unicodedata.normalize("NFC", entry.name) == name:
                raise FileExistsError


def _rename_link(parent_fd: int, source: str, name: str, revision: str) -> None:
    """Change a single file entry without following links or replacing a destination.

    fuse2fs does not always implement renameat2 flags. The destination link is created
    exclusively, then the old entry is removed. If that fails, remove our new entry only
    when the source and destination still refer to the same file.

    Raises:
        OSError: the source is not a single regular file or could not be renamed.
        WorkspaceStaleError: the selected file changed after previewing it.
    """
    before = os.stat(source, dir_fd=parent_fd, follow_symlinks=False)
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise OSError
    if file_revision(before) != revision:
        raise WorkspaceStaleError
    if name == source:
        return
    _check_rename_siblings(parent_fd, source, name)
    with alone_in(parent_fd):
        current = os.stat(source, dir_fd=parent_fd, follow_symlinks=False)
        if file_revision(current) != revision:
            raise WorkspaceStaleError
        os.link(source, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd, follow_symlinks=False)
        try:
            _unlink_renamed(parent_fd, source, name, before)
        except OSError:
            with contextlib.suppress(OSError):
                if _same_entry(parent_fd, source, before) and _same_entry(parent_fd, name, before):
                    os.unlink(name, dir_fd=parent_fd)
            raise


def renamed_path(rel: str, raw_name: str) -> str:
    """Return the path that a file at `rel` gets with a new name.

    Raises:
        ValueError: the path or name is invalid.
    """
    parts = _clean_parts(_ANYWHERE, rel)
    target = "/".join([*parts[:-1], _rename_name(raw_name)])
    if target == ARTIFACTS_DIR:
        raise ValueError("The Artifacts folder is reserved.")
    if not parts or parts[0] in _SYSTEM_DIRS or len(target) > MAX_REL_PATH:
        raise ValueError
    return target


def rename_file(root: Path, rel: str, raw_name: str, revision: str) -> str:
    """Rename one regular file in its own workspace directory and return its new path.

    Raises:
        ValueError: the path or name is invalid.
    """
    parts = _clean_parts(root, rel)
    target = renamed_path(rel, raw_name)
    if not re.fullmatch(r"[0-9a-f]{64}", revision):
        raise ValueError
    parent_fd = _open_dir(root, parts[:-1])
    try:
        _rename_link(parent_fd, parts[-1], target.rpartition("/")[2], revision)
    finally:
        os.close(parent_fd)
    return target


@contextlib.contextmanager
def _staged(parent_fd: int, mode: int, data: bytes) -> Generator[str]:
    """Own the temporary entry only after exclusive creation, including on failed writes."""
    name = f".jarvis-update-{uuid4().hex}.tmp"
    fd = os.open(
        name,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        mode,
        dir_fd=parent_fd,
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fchmod(fd, mode & 0o777)
            os.fsync(handle.fileno())
        yield name
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name, dir_fd=parent_fd)


def write_file(
    root: Path, rel: str, content: str, revision: str, *, limit: int = MAX_EDIT_BYTES
) -> dict[str, object]:
    """Atomically save UTF-8 text to an existing regular workspace file if its revision matches.

    Raises:
        ValueError: the path, revision, or text content (e.g. NUL bytes) is invalid.
        WorkspaceTooLargeError: the UTF-8 content exceeds `limit` bytes.
    """
    parts = _clean_parts(root, rel)
    if (
        not parts
        or parts[0] in _SYSTEM_DIRS
        or not re.fullmatch(r"[0-9a-f]{64}", revision)
        or "\x00" in content
    ):
        raise ValueError
    data = content.encode("utf-8")
    if len(data) > limit:
        raise WorkspaceTooLargeError
    parent_fd = _open_dir(root, parts[:-1])
    saved = functools.partial(read_preview, root, "/".join(parts), limit=limit)
    try:
        return _replace_regular(parent_fd, parts[-1], data, revision, saved)
    finally:
        os.close(parent_fd)


def _clean_segment(raw: str) -> str:
    """Validate one path segment for workspace creation: no controls, slashes or edge spaces.

    Raises:
        ValueError: the segment is empty, dot-relative, too long or holds unsafe characters.
    """
    name = unicodedata.normalize("NFC", raw)
    checked = unicodedata.normalize("NFKC", name)
    bad = not checked or checked in {".", ".."} or any(c in _PATH_MARKS for c in checked)
    hidden_text = any(unicodedata.category(c) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for c in name)
    if bad or hidden_text or checked != checked.strip() or len(name.encode()) > MAX_NAME_BYTES:
        raise ValueError
    return name


def _clean_write_parts(root: Path, rel: str) -> list[str]:
    """Validate a workspace-relative path for create/update/delete, rejecting system folders.

    Raises:
        ValueError: the path is empty, too long, or targets a system folder.
    """
    parts = [_clean_segment(part) for part in _clean_parts(root, rel)]
    if parts == [ARTIFACTS_DIR]:
        raise ValueError("The Artifacts folder is reserved.")
    if not parts or parts[0] in _SYSTEM_DIRS or len("/".join(parts)) > MAX_REL_PATH:
        raise ValueError
    return parts


def saved_path(rel: str) -> str:
    """Return where a file written to `rel` is kept, which alone says what it is.

    A path where no file can be kept is a `ValueError`.
    """
    return "/".join(_clean_write_parts(_ANYWHERE, rel))


def _ensure_dir(root: Path, parts: list[str]) -> int:
    """Walk or create `parts` below `root` without following any symlink; caller closes the fd."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(root, flags)
    try:
        for part in parts:
            with contextlib.suppress(FileExistsError):
                os.mkdir(part, 0o700, dir_fd=fd)
            nxt = os.open(_leaf(part), flags, dir_fd=fd)
            os.close(fd)
            fd = nxt
    except BaseException:
        os.close(fd)
        raise
    return fd


def _file_meta(parent_fd: int, parts: list[str]) -> dict[str, object]:
    """Return metadata for a regular file in `parent_fd` without following symlinks.

    Raises:
        OSError: the entry is not a regular file.
    """
    leaf = parts[-1]
    info = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode):
        raise OSError
    return {
        "path": "/".join(parts),
        "name": leaf,
        "size": info.st_size,
        "mtime": int(info.st_mtime),
        "revision": file_revision(info),
    }


def create_file(root: Path, rel: str, data: bytes, *, overwrite: bool = False) -> dict[str, object]:
    """Create a regular file inside `root` (creating missing folders), never following symlinks.

    Raises:
        WorkspaceTooLargeError: `data` exceeds `MAX_UPLOAD_BYTES`.
    """
    parts = _clean_write_parts(root, rel)
    if len(data) > MAX_UPLOAD_BYTES:
        raise WorkspaceTooLargeError
    parent_fd = _ensure_dir(root, parts[:-1])
    leaf = parts[-1]
    made = functools.partial(_file_meta, parent_fd, parts)
    try:
        if overwrite:
            try:
                before = _expect_regular_file(parent_fd, leaf, None)
            except FileNotFoundError:
                pass
            else:
                return _replace_regular(parent_fd, leaf, data, file_revision(before), made)
        with _staged(parent_fd, 0o600, data) as temporary, alone_in(parent_fd):
            os.link(
                temporary, leaf, src_dir_fd=parent_fd, dst_dir_fd=parent_fd, follow_symlinks=False
            )
            os.unlink(temporary, dir_fd=parent_fd)  # which the revision would tell
            return made()
    finally:
        os.close(parent_fd)


def _expect_regular_file(parent_fd: int, leaf: str, revision: str | None) -> os.stat_result:
    """Stat `leaf`, ensuring a single-link regular file matching `revision` when given.

    Raises:
        OSError: the entry is not a single-link regular file.
        WorkspaceStaleError: `revision` no longer matches the file.
    """
    info = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError
    if revision is not None and file_revision(info) != revision:
        raise WorkspaceStaleError
    return info


def _replace_regular(
    parent_fd: int,
    leaf: str,
    data: bytes,
    revision: str | None,
    saved: Callable[[], dict[str, object]],
) -> dict[str, object]:
    """Write `data` to a temp file and atomically replace `leaf` after checking `revision`.

    What `saved` tells of the file is read before another change can come.

    Raises:
        PermissionError: the original file is read-only.
    """
    before = _expect_regular_file(parent_fd, leaf, revision)
    revision = file_revision(before)  # legacy writes must also preserve a concurrent change
    if not before.st_mode & stat.S_IWUSR:
        raise PermissionError
    rights = stat.S_IMODE(before.st_mode)
    with _staged(parent_fd, rights, data) as temporary, alone_in(parent_fd):
        _expect_regular_file(parent_fd, leaf, revision)
        os.replace(temporary, leaf, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        return saved()


def update_file(
    root: Path, rel: str, data: bytes, *, revision: str | None = None
) -> dict[str, object]:
    """Atomically replace an existing regular workspace file without following symlinks.

    Raises:
        ValueError: the revision format is invalid.
        WorkspaceTooLargeError: `data` exceeds `MAX_UPLOAD_BYTES`.
    """
    parts = _clean_write_parts(root, rel)
    if revision is not None and not re.fullmatch(r"[0-9a-f]{64}", revision):
        raise ValueError
    if len(data) > MAX_UPLOAD_BYTES:
        raise WorkspaceTooLargeError
    parent_fd = _open_dir(root, parts[:-1])
    try:
        saved = functools.partial(_file_meta, parent_fd, parts)
        return _replace_regular(parent_fd, parts[-1], data, revision, saved)
    finally:
        os.close(parent_fd)


def _delete_entry(parent_fd: int, leaf: str, *, recursive: bool) -> None:
    """Remove `leaf` in `parent_fd`: a regular file or folder, never a symlink.

    Raises:
        OSError: the entry is not a regular file or removable folder.
    """
    info = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
    if stat.S_ISREG(info.st_mode):
        with alone_in(parent_fd):
            os.unlink(leaf, dir_fd=parent_fd)
    elif stat.S_ISDIR(info.st_mode):
        if recursive:
            _remove_whole(parent_fd, leaf, _DEEPEST_HELD, files.FOLDER_WAIT_S)
        else:
            os.rmdir(leaf, dir_fd=parent_fd)
    else:
        raise OSError


def _remove_whole(parent_fd: int, name: str, left: int, wait_s: float) -> float:
    """Delete a folder with all below it, each folder while no other change is at work in it.

    The folder above is held first, as everywhere. One that others hold ends it, with the rest
    still there. How many are held at a time is limited, as each takes a descriptor. All of them
    together are waited for no longer than `wait_s`. It returns what is left of that.

    What another deleted or moved away meanwhile is not there to delete.

    Raises:
        OSError: something could not be deleted.
    """
    if not left:
        if not _remove(parent_fd, name):
            raise OSError
        return wait_s
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    folder = os.open(name, flags, dir_fd=parent_fd)
    try:
        wait_s = hold(folder, wait_s)
        if not _same_entry(parent_fd, name, os.fstat(folder)):
            raise OSError
        with os.scandir(folder) as entries:
            below = [(entry.name, entry.is_dir(follow_symlinks=False)) for entry in entries]
        for inside, is_folder in below:
            with contextlib.suppress(FileNotFoundError):
                if is_folder:
                    wait_s = _remove_whole(folder, inside, left - 1, wait_s)
                else:
                    os.unlink(inside, dir_fd=folder)
        os.rmdir(name, dir_fd=parent_fd)
    finally:
        os.close(folder)
    return wait_s


def _delete_checked(parent_fd: int, leaf: str, revision: str, *, recursive: bool) -> None:
    """A conditional delete never enters the directory or recursive removal path.

    Raises:
        ValueError: the request was for a directory or an invalid revision.
    """
    if recursive or not re.fullmatch(r"[0-9a-f]{64}", revision):
        raise ValueError
    with alone_in(parent_fd):
        _expect_regular_file(parent_fd, leaf, revision)
        os.unlink(leaf, dir_fd=parent_fd)


def delete_file(
    root: Path, rel: str, *, recursive: bool = False, revision: str | None = None
) -> dict[str, object]:
    """Delete an entry without following links. A revision limits deletion to one regular file."""
    parts = _clean_write_parts(root, rel)
    parent_fd = _open_dir(root, parts[:-1])
    try:
        if revision is None:
            _delete_entry(parent_fd, parts[-1], recursive=recursive)
        else:
            _delete_checked(parent_fd, parts[-1], revision, recursive=recursive)
    finally:
        os.close(parent_fd)
    return {"deleted": "/".join(parts)}


def _read_regular_fd(
    parent_fd: int, name: str, limit: int, *, single_link: bool = False, revision: str | None = None
) -> bytes:
    """Read one regular file inside `parent_fd` without following symlinks, up to `limit` bytes.

    Raises:
        OSError: the entry is not a regular file or cannot be read.
        WorkspaceStaleError: the reviewed revision changed.
        WorkspaceTooLargeError: the file exceeds `limit` bytes.
    """
    file_fd = os.open(
        _leaf(name),
        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
        dir_fd=parent_fd,
    )
    try:
        info = os.fstat(file_fd)
        if not stat.S_ISREG(info.st_mode) or (single_link and info.st_nlink != 1):
            raise OSError
        if info.st_size > limit:
            raise WorkspaceTooLargeError
        chunks: list[bytes] = []
        remaining = limit + 1
        while remaining > 0:
            chunk = os.read(file_fd, min(remaining, 65536))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        if revision is not None and (
            file_revision(info) != revision or file_revision(os.fstat(file_fd)) != revision
        ):
            raise WorkspaceStaleError
        raw = b"".join(chunks)
    finally:
        os.close(file_fd)
    if len(raw) > limit:
        raise WorkspaceTooLargeError
    return raw


def download_file(
    root: Path,
    rel: str,
    *,
    max_bytes: int = MAX_DOWNLOAD_BYTES,
    single_link: bool = False,
    revision: str | None = None,
) -> tuple[str, bytes]:
    """Read a single regular file inside `root` for download without following symlinks.

    Raises:
        ValueError: `rel` is empty or invalid.
    """
    parts = _clean_parts(root, rel)
    if not parts:
        raise ValueError
    parent_fd = _open_dir(root, parts[:-1])
    try:
        return parts[-1], _read_regular_fd(
            parent_fd, parts[-1], max_bytes, single_link=single_link, revision=revision
        )
    finally:
        os.close(parent_fd)


@dataclass(frozen=True, slots=True)
class Download:
    """What a download sends: its name, the bytes and files read, and the pieces when started."""

    name: str
    size: int
    files: int
    pieces: Callable[[], Iterator[bytes]]


def changed_at(root: Path, rel: str) -> float:
    """Give when a regular file inside `root` last changed in any way, which nobody can set.

    Raises:
        ValueError: `rel` is empty or invalid.
    """
    parts = _clean_parts(root, rel)
    if not parts:
        raise ValueError
    fd, info = _open_regular(root, parts)
    os.close(fd)
    return info.st_ctime


def open_download(root: Path, rel: str) -> Download:
    """Offer one regular file inside `root`, read as it is sent, without following symlinks.

    Raises:
        ValueError: `rel` is empty or invalid.
        WorkspaceTooLargeError: the file says it is larger than the whole workspace.
    """
    parts = _clean_parts(root, rel)
    if not parts:
        raise ValueError
    fd, info = _open_regular(root, parts)
    os.close(fd)
    if info.st_size > WORKSPACE_BYTES:
        raise WorkspaceTooLargeError
    revision = file_revision(info)

    def pieces() -> Iterator[bytes]:
        fd, now = _open_regular(root, parts)
        try:
            if file_revision(now) != revision:
                raise WorkspaceStaleError
            yield from _read_pieces(fd, info.st_size)
        finally:
            os.close(fd)

    return Download(parts[-1], info.st_size, 1, pieces)


def _open_regular(root: Path, parts: list[str]) -> tuple[int, os.stat_result]:
    """Open one regular file and its facts; the caller closes the descriptor.

    Raises:
        OSError: the entry is missing, a symlink or no regular file.
    """
    parent_fd = _open_dir(root, parts[:-1])
    try:
        fd = os.open(
            _leaf(parts[-1]),
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
            dir_fd=parent_fd,
        )
    finally:
        os.close(parent_fd)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        os.close(fd)
        raise OSError
    return fd, info


def _read_pieces(fd: int, size: int) -> Iterator[bytes]:
    """Read up to `size` bytes of an open file, a piece at a time."""
    while size > 0 and (piece := os.read(fd, min(size, READ_PIECE))):
        size -= len(piece)
        yield piece


def _zip_name(name: str) -> bool:
    """Tell whether a zip can hold this file name and every system can unpack it."""
    try:
        name.encode()
    except UnicodeEncodeError:  # bytes that are no UTF-8, as an old archive leaves behind
        return False
    return "\\" not in name and ":" not in name


def _list_zip(
    dir_fd: int, parts: tuple[str, ...], found: list[tuple[tuple[str, ...], int]], *, is_root: bool
) -> None:
    """Collect the regular files under `dir_fd` with their sizes, skipping symlinks.

    Raises:
        WorkspaceTooLargeError: the tree holds more files than one archive takes.
    """
    if len(parts) > MAX_PATH_DEPTH:
        return
    with os.scandir(dir_fd) as it:
        entries = sorted(it, key=lambda item: item.name)
    for entry in entries:
        # The sandbox can create POSIX names that become paths or alternate data
        # streams on Windows. Keep those and internal folders out of the archive.
        if (is_root and entry.name in _SYSTEM_DIRS) or not _zip_name(entry.name):
            continue
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISDIR(info.st_mode):
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
            try:
                sub_fd = os.open(entry.name, flags, dir_fd=dir_fd)
            except OSError:
                continue
            try:
                _list_zip(sub_fd, (*parts, entry.name), found, is_root=False)
            finally:
                os.close(sub_fd)
        elif stat.S_ISREG(info.st_mode):
            if len(found) >= MAX_ZIP_FILES:
                raise WorkspaceTooLargeError
            found.append(((*parts, entry.name), info.st_size))


class _Outbox(io.RawIOBase):
    """What a zip writes, held only until it is sent. It cannot seek, so sizes follow each file."""

    def __init__(self) -> None:
        super().__init__()
        self._held = bytearray()

    @override
    def writable(self) -> bool:
        return True

    @override
    def write(self, data: Buffer, /) -> int:
        view = memoryview(data)
        self._held += view
        return view.nbytes

    def take(self) -> Iterator[bytes]:
        """Hand over what was written since the last call, if anything was."""
        if self._held:
            data = bytes(self._held)
            self._held.clear()
            yield data


def _zip_time(changed: float) -> tuple[int, int, int, int, int, int]:
    """When a file was changed, held to the years a zip can name."""
    try:
        when = time.gmtime(changed)[:6]
    except OverflowError, ValueError, OSError:
        return _ZIP_TIMES[0]
    return min(max(when, _ZIP_TIMES[0]), _ZIP_TIMES[1])


def _zip_pieces(
    root: Path, base: list[str], found: list[tuple[tuple[str, ...], int]]
) -> Iterator[bytes]:
    """Write the listed files into a zip as it is read, never holding more than a piece or two."""
    out = _Outbox()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for parts, size in found:
            try:
                fd, info = _open_regular(root, [*base, *parts])
            except OSError:  # deleted or replaced since it was listed
                continue
            entry = zipfile.ZipInfo("/".join(parts), _zip_time(info.st_mtime))
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.external_attr = (stat.S_IFREG | 0o644) << 16
            try:
                with archive.open(entry, "w", force_zip64=size >= _ZIP64_FROM) as target:
                    for piece in _read_pieces(fd, size):
                        target.write(piece)
                        yield from out.take()
            finally:
                os.close(fd)
            yield from out.take()
    yield from out.take()


def zip_download(root: Path, rel: str = "") -> Download:
    """Offer a workspace directory (or the whole workspace) as a zip, without following symlinks.

    The files are listed first, so what the archive will hold is known before a byte is sent.

    Raises:
        WorkspaceTooLargeError: more files or names than one archive takes, or files that say
            they are larger than the workspace.
    """
    base = _clean_parts(root, rel)
    found: list[tuple[tuple[str, ...], int]] = []
    dir_fd = _open_dir(root, base)
    try:
        _list_zip(dir_fd, (), found, is_root=not base)
    finally:
        os.close(dir_fd)
    content = sum(size for _, size in found)
    names = sum(len("/".join(parts).encode()) for parts, _ in found)
    if content > WORKSPACE_BYTES or names > _MAX_ZIP_NAMES:
        raise WorkspaceTooLargeError
    total = content + 2 * names + _ZIP_ENTRY_BYTES * len(found)
    name = f"{base[-1]}.zip" if base else "workspace.zip"
    return Download(name, total, len(found), lambda: _zip_pieces(root, base, found))


class WorkspaceError(Exception):
    """A profile's disk could not be mounted."""


@contextlib.contextmanager
def meter_written(
    workspaces: Workspaces | None, profile: str, on_written: Callable[[str, int], object] | None
) -> Generator[None]:
    """Measure workspace growth during a sandbox turn and report positive deltas."""
    if on_written is None or workspaces is None:
        yield
        return
    before = workspaces.used(profile)
    if before is None:
        with contextlib.suppress(WorkspaceError):
            workspaces.mount(profile)
            before = workspaces.used(profile)
    try:
        yield
    finally:
        after = workspaces.used(profile)
        if before is not None and after is not None and after > before:
            on_written(profile, after - before)


class Workspaces:
    """Mount private profile images on demand using the operator's FUSE driver."""

    def __init__(self, root: Path, fuse: Path) -> None:
        """Use a private root and the operator-selected FUSE driver."""
        self.root = root
        self.fuse = fuse
        self.lock = threading.Lock()
        self.mounts: dict[str, subprocess.Popen[bytes]] = {}

    def mount(self, profile: str) -> Path:
        """Return the profile's mounted ext4 directory.

        Raises:
            WorkspaceError: the workspace could not be mounted at the requested limit.
        """
        if not _PROFILE_NAME.fullmatch(profile):
            raise WorkspaceError
        with self.lock:
            stored = self.root / profile
            stored.mkdir(parents=True, mode=0o700, exist_ok=True)
            mount = stored / "workspace"
            mount.mkdir(mode=0o700, exist_ok=True)
            if mount.is_mount():
                return mount
            image = stored / "workspace.ext4"
            if not image.exists():
                self._create(image)
            if image.stat().st_size != WORKSPACE_BYTES:
                raise WorkspaceError
            process = subprocess.Popen(
                [
                    str(self.fuse),
                    str(image),
                    str(mount),
                    "-f",
                    "-o",
                    "rw,auto_unmount,nosuid,nodev",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self.mounts[profile] = process
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline and process.poll() is None:
                if mount.is_mount():
                    return mount
                time.sleep(0.05)
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=3)
            raise WorkspaceError

    def used(self, profile: str) -> int | None:
        """Return the bytes in use on a mounted workspace, None while it is not mounted."""
        if not _PROFILE_NAME.fullmatch(profile):
            return None
        mount = self.root / profile / "workspace"
        try:
            if not mount.is_mount():
                return None
            disk = os.statvfs(mount)
        except OSError:
            return None
        return (disk.f_blocks - disk.f_bfree) * disk.f_frsize

    @staticmethod
    def _create(image: Path) -> None:
        temporary = image.with_suffix(".creating")
        with temporary.open("wb") as disk:
            disk.truncate(WORKSPACE_BYTES)
        try:
            subprocess.run(
                [
                    "/usr/bin/mkfs.ext4",
                    "-q",
                    "-F",
                    "-m",
                    "0",
                    "-O",
                    "^has_journal",
                    "-E",
                    f"root_owner={os.getuid()}:{os.getgid()},nodiscard",
                    str(temporary),
                ],
                check=True,
                timeout=15,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            temporary.replace(image)
        finally:
            temporary.unlink(missing_ok=True)

    def close(self) -> None:
        """Stop the FUSE processes this site started."""
        with self.lock:
            for process in self.mounts.values():
                if process.poll() is None:
                    process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            self.mounts.clear()


def open_tmp(root: Path) -> int:
    """Open the workspace's scratch folder, made when missing and swept when one is due.

    Returns a handle the caller closes; a command is given that folder by its handle, so a link
    put at its name later is never what it gets. Anything at the name that is not a folder (a
    link a command left there) is replaced, never followed. A sweep runs at most once in
    `TMP_SWEEP_EVERY_S` per workspace.

    Raises:
        OSError: the folder cannot be made or opened.
    """
    key = str(root)
    now = time.monotonic()
    with _swept_lock:
        due = now - _swept.get(key, -TMP_SWEEP_EVERY_S) >= TMP_SWEEP_EVERY_S
        if due:
            _swept[key] = now
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        tmp_fd = _open_tmp(root_fd)
    finally:
        os.close(root_fd)
    if due:
        try:
            _sweep(tmp_fd, time.time())
        except OSError:
            os.close(tmp_fd)
            raise
    return tmp_fd


def sweep_tmp(root: Path, *, now: float) -> int:
    """Clear the scratch folder of what went unused for a day, then its oldest while over its cap.

    An entry at its top is one unit: a folder is kept while anything in it changed within
    `TMP_IDLE_S`. No link is followed: a link is removed as itself. Returns how many went.
    """
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        tmp_fd = _open_tmp(root_fd)
    finally:
        os.close(root_fd)
    try:
        return _sweep(tmp_fd, now)
    finally:
        os.close(tmp_fd)


def _sweep(tmp_fd: int, now: float) -> int:
    """Remove from the open scratch folder what `sweep_tmp` says; return how many went."""
    budget = [TMP_MAX_WALK]
    units: list[tuple[float, int, str]] = []
    with os.scandir(tmp_fd) as it:
        names = [entry.name for entry in it]
    for name in names:
        newest, size = _usage(tmp_fd, name, budget, now)
        units.append((newest, size, name))
    removed = 0
    kept: list[tuple[float, int, str]] = []
    for newest, size, name in units:
        if newest < now - TMP_IDLE_S and _remove(tmp_fd, name):
            removed += 1
        else:
            kept.append((newest, size, name))
    total = sum(size for _, size, _ in kept)
    for _newest, size, name in sorted(kept):
        if total <= TMP_MAX_BYTES:
            break
        if _remove(tmp_fd, name):
            removed += 1
            total -= size
    return removed


def _open_tmp(root_fd: int) -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        return os.open(TMP_DIR, flags, dir_fd=root_fd)
    except FileNotFoundError:
        pass
    except PermissionError:  # a folder a command locked: a link would have failed as a loop
        os.chmod(TMP_DIR, 0o700, dir_fd=root_fd)
        return os.open(TMP_DIR, flags, dir_fd=root_fd)
    except OSError:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(TMP_DIR, dir_fd=root_fd)  # a link or a file, never what it points to
    with contextlib.suppress(FileExistsError):
        os.mkdir(TMP_DIR, 0o700, dir_fd=root_fd)
    return os.open(TMP_DIR, flags, dir_fd=root_fd)


def _usage(dir_fd: int, name: str, budget: list[int], now: float) -> tuple[float, int]:
    """Return the newest change time and the bytes used of `name` and all below it, unfollowed.

    Past the walk's budget, an entry counts as changed `now`, so nothing unread is removed.
    """
    budget[0] -= 1
    if budget[0] < 0:
        return now, 0
    try:
        info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except OSError:
        return now, 0
    newest, size = info.st_mtime, info.st_blocks * 512
    if not stat.S_ISDIR(info.st_mode):
        return newest, size
    try:
        sub_fd = os.open(
            name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd
        )
    except OSError:
        return now, size
    try:
        with os.scandir(sub_fd) as it:
            children = [entry.name for entry in it]
        for child in children:
            child_newest, child_size = _usage(sub_fd, child, budget, now)
            newest = max(newest, child_newest)
            size += child_size
    finally:
        os.close(sub_fd)
    return newest, size


def _remove(dir_fd: int, name: str) -> bool:
    """Remove `name` in `dir_fd`: a folder with all below it, anything else as itself."""
    try:
        if stat.S_ISDIR(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode):
            shutil.rmtree(name, dir_fd=dir_fd)
        else:
            os.unlink(name, dir_fd=dir_fd)
    except OSError:
        return False
    return True
