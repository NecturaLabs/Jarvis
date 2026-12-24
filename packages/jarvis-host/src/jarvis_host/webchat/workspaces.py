"""Persistent, independently sized filesystem images for browser profiles."""

import contextlib
import os
import re
import subprocess
import threading
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

WORKSPACE_BYTES = 10_000_000_000
_PROFILE_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,127}")


class WorkspaceError(Exception):
    """A profile's disk could not be mounted."""


@contextlib.contextmanager
def meter_written(
    workspaces: Workspaces | None, profile: str, on_written: Callable[[int], object]
) -> Generator[None]:
    """Measure workspace growth during a sandbox turn and report positive deltas."""
    if workspaces is None:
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
            on_written(after - before)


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
