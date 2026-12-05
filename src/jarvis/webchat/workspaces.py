"""Persistent, independently sized filesystem images for browser profiles."""

import io
import os
import re
import stat
import subprocess
import threading
import time
import zipfile
from typing import TYPE_CHECKING

from jarvis.textfiles import preview_text

if TYPE_CHECKING:
    from pathlib import Path

WORKSPACE_BYTES = 10_000_000_000
MAX_LIST_ENTRIES = 200
MAX_PREVIEW_BYTES = 131_072
MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024
MAX_ZIP_FILES = 1000
MAX_REL_PATH = 512
MAX_PATH_DEPTH = 16
_PROFILE_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,127}")


class WorkspaceTooLargeError(Exception):
    """A workspace download exceeded the size or file count limit."""


def _clean_parts(rel: str) -> list[str]:
    """Split and validate a workspace-relative path with no traversal or special segments.

    Raises:
        ValueError: the relative path is malformed or attempts traversal.
    """
    if not rel or rel == ".":
        return []
    if len(rel) > MAX_REL_PATH or rel.startswith("/") or "\\" in rel or "\x00" in rel:
        raise ValueError
    parts = [part for part in rel.split("/") if part]
    if len(parts) > MAX_PATH_DEPTH or any(part in {".", ".."} for part in parts):
        raise ValueError
    return parts


def _open_dir(root: Path, parts: list[str]) -> int:
    """Walk `parts` below `root` without following any symlink; caller closes the returned fd."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(root, flags)
    try:
        for part in parts:
            nxt = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = nxt
    except BaseException:
        os.close(fd)
        raise
    return fd


def list_dir(root: Path, rel: str = "") -> dict[str, object]:
    """List regular files and subdirectories inside `root` without following symlinks."""
    parts = _clean_parts(rel)
    prefix = "/".join(parts)
    dir_fd = _open_dir(root, parts)
    entries: list[dict[str, object]] = []
    truncated = False
    try:
        with os.scandir(dir_fd) as it:
            for entry in it:
                if not parts and entry.name == "lost+found":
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
                    }
                )
    finally:
        os.close(dir_fd)
    entries.sort(key=lambda item: (item["kind"] != "dir", str(item["name"]).lower()))
    return {"path": prefix, "entries": entries, "truncated": truncated}


def read_preview(root: Path, rel: str) -> dict[str, object]:
    """Read up to `MAX_PREVIEW_BYTES` of a regular file inside `root` without following symlinks.

    Raises:
        ValueError: `rel` is malformed or points to the root directory.
        OSError: the file is missing, not a regular file, or traverses a symlink.
    """
    parts = _clean_parts(rel)
    if not parts:
        raise ValueError
    parent_fd = _open_dir(root, parts[:-1])
    leaf = parts[-1]
    file_fd = -1
    try:
        file_fd = os.open(
            leaf,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
            dir_fd=parent_fd,
        )
        info = os.fstat(file_fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError
        chunks: list[bytes] = []
        remaining = MAX_PREVIEW_BYTES + 1
        while remaining > 0:
            chunk = os.read(file_fd, min(remaining, 32768))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
    finally:
        if file_fd >= 0:
            os.close(file_fd)
        os.close(parent_fd)
    truncated = len(raw) > MAX_PREVIEW_BYTES
    data = raw[:MAX_PREVIEW_BYTES]
    content = preview_text(data, truncated=truncated)
    binary = content is None
    return {
        "path": "/".join(parts),
        "name": leaf,
        "size": info.st_size,
        "binary": binary,
        "truncated": truncated and not binary,
        "content": content or "",
    }


def _read_regular_fd(parent_fd: int, name: str, limit: int) -> bytes:
    """Read one regular file inside `parent_fd` without following symlinks, up to `limit` bytes.

    Raises:
        OSError: the entry is not a regular file or cannot be read.
        WorkspaceTooLargeError: the file exceeds `limit` bytes.
    """
    file_fd = os.open(
        name,
        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
        dir_fd=parent_fd,
    )
    try:
        info = os.fstat(file_fd)
        if not stat.S_ISREG(info.st_mode):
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
        raw = b"".join(chunks)
    finally:
        os.close(file_fd)
    if len(raw) > limit:
        raise WorkspaceTooLargeError
    return raw


def download_file(
    root: Path, rel: str, *, max_bytes: int = MAX_DOWNLOAD_BYTES
) -> tuple[str, bytes]:
    """Read a single regular file inside `root` for download without following symlinks.

    Raises:
        ValueError: `rel` is empty or invalid.
    """
    parts = _clean_parts(rel)
    if not parts:
        raise ValueError
    parent_fd = _open_dir(root, parts[:-1])
    try:
        return parts[-1], _read_regular_fd(parent_fd, parts[-1], max_bytes)
    finally:
        os.close(parent_fd)


def _walk_zip(  # ruff: ignore[too-many-arguments] - bounded recursive directory zip helper
    archive: zipfile.ZipFile,
    dir_fd: int,
    prefix: str,
    depth: int,
    budget: list[int],
    *,
    is_root: bool,
) -> None:
    """Pack regular files under `dir_fd` into `archive`, skipping symlinks and enforcing caps.

    `budget` holds `[remaining_bytes, remaining_files]`.

    Raises:
        WorkspaceTooLargeError: the archive exceeds the byte or file count cap.
    """
    if depth > MAX_PATH_DEPTH:
        return
    with os.scandir(dir_fd) as it:
        entries = sorted(it, key=lambda item: item.name)
    for entry in entries:
        if is_root and entry.name == "lost+found":
            continue
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        arcname = f"{prefix}/{entry.name}" if prefix else entry.name
        if stat.S_ISDIR(info.st_mode):
            sub_fd = -1
            try:
                sub_fd = os.open(
                    entry.name,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=dir_fd,
                )
                _walk_zip(archive, sub_fd, arcname, depth + 1, budget, is_root=False)
            except OSError:
                continue
            finally:
                if sub_fd >= 0:
                    os.close(sub_fd)
        elif stat.S_ISREG(info.st_mode):
            if budget[1] <= 0:
                raise WorkspaceTooLargeError
            data = _read_regular_fd(dir_fd, entry.name, budget[0])
            budget[0] -= len(data)
            budget[1] -= 1
            archive.writestr(arcname, data)


def download_zip(
    root: Path,
    rel: str = "",
    *,
    max_bytes: int = MAX_DOWNLOAD_BYTES,
    max_files: int = MAX_ZIP_FILES,
) -> tuple[str, bytes]:
    """Zip a workspace directory (or the whole workspace) without following any symlinks."""
    parts = _clean_parts(rel)
    dir_fd = _open_dir(root, parts)
    buf = io.BytesIO()
    try:
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            _walk_zip(archive, dir_fd, "", 0, [max_bytes, max_files], is_root=not parts)
    finally:
        os.close(dir_fd)
    label = f"{parts[-1]}.zip" if parts else "workspace.zip"
    return label, buf.getvalue()


class WorkspaceError(Exception):
    """A profile's disk could not be mounted."""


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
