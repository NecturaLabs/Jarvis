"""Persistent, independently sized filesystem images for browser profiles."""

import os
import subprocess
import threading
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

WORKSPACE_BYTES = 10_000_000_000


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
