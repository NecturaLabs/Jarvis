"""The sandbox the Rust engine works in for one Jarvis Web request, and that of its commands.

The engine sees the programs of the web chat, the profile's workspace and a private folder of its
own. It has no network and nothing else of the profile. Its commands run in a second sandbox,
which it builds itself from the file written here (ADR 0071): they see the workspace and none of
the engine's private files, sockets or processes.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

import PIL

from jarvis_host.webchat import seccomp
from jarvis_host.webchat.engine_network import NAME as NETWORK
from jarvis_host.webchat.shell import (
    BWRAP,
    GITCONFIG,
    HOSTS,
    ISOLATED,
    OPEN_FILES,
    SYSTEM,
    WORKSPACE,
    command_environment,
    private_tempdir,
)
from jarvis_host.webchat.usrview import HOST_PROC, view
from jarvis_host.webchat.workspaces import WorkspaceError, open_tmp

if TYPE_CHECKING:
    from collections.abc import Generator

SHARED: Final = "/run/jarvis"  # what this server puts there for one request
STATE: Final = "/state"
PROGRAM: Final = "/jarvis/bin/jarvis-engine"
MEDIA: Final = "/opt/media"
SCOPE: Final = (
    "/usr/bin/systemd-run",
    "--user",
    "--scope",
    "--quiet",
    "--collect",
    "--expand-environment=no",
    "-p",
    "MemoryMax=4G",  # as the Python worker has it, with its commands
    "-p",
    "MemorySwapMax=0",
    "-p",
    "TasksMax=1024",
    "--",
)


@dataclass(frozen=True, slots=True)
class Prepared:
    """The command that starts the engine, and what must stay open until it has started."""

    command: list[str]
    keep: tuple[int, ...]
    shared: Path


def commands_file(shared: str = SHARED) -> dict[str, object]:
    """Return what a command may see, in the format of `jarvis-engine --commands`."""
    trust = ("/etc/ssl", "/etc/ca-certificates")
    everywhere = command_environment(WORKSPACE)
    alone = command_environment("/tmp")  # ruff: ignore[hardcoded-temp-file] - as below
    return {
        "mounts": [
            {"from": "/usr", "to": "/usr"},
            {"from": MEDIA, "to": MEDIA},
            *({"from": path, "to": path, "optional": True} for path in trust),
            {"from": "/etc/gitconfig", "to": "/etc/gitconfig"},
            {"from": "/etc/hosts", "to": "/etc/hosts"},
            {"from": "/tmp", "to": "/tmp", "write": True},  # ruff: ignore[hardcoded-temp-file] - the workspace's own scratch folder
        ],
        "links": {"/bin": "usr/bin", "/lib": "usr/lib", "/lib64": "usr/lib"},
        "unreadable": [f"/proc/{name}" for name in HOST_PROC if Path("/proc", name).exists()],
        "environment": everywhere,
        # Kept to one folder, a command has its caches in its own /tmp.
        "one_folder": {k: v for k, v in alone.items() if v != everywhere[k]},
        "filter": f"{shared}/filter",
        "open_files": OPEN_FILES,
        "network": f"{shared}/{NETWORK}",
    }


@contextlib.contextmanager
def held(profile: Path, folder: Path) -> Generator[Path]:
    """Hold a folder of a profile open, made when missing, and give a path that stays that folder.

    The tools' sandbox can write the profile, and this server keeps its records there. Neither a
    link on the way nor one put there later can lead a record somewhere else.

    Raises:
        WorkspaceError: a part of the path is a link, or no folder.
    """
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    at = -1
    try:
        try:
            at = os.open(profile, flags)
            for part in folder.relative_to(profile).parts:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, 0o700, dir_fd=at)
                above, at = at, os.open(part, flags, dir_fd=at)
                os.close(above)
        except OSError as exc:
            raise WorkspaceError from exc
        yield Path(f"/proc/self/fd/{at}")
    finally:
        if at >= 0:
            os.close(at)


def state_folder(profile: Path) -> Path:
    """Return the engine's private folder in a profile, made when missing.

    Raises:
        WorkspaceError: something else is at its place.
    """
    folder = profile / "engine"
    with contextlib.suppress(FileExistsError):
        folder.mkdir(mode=0o700)
    if not stat.S_ISDIR(folder.lstat().st_mode):
        raise WorkspaceError
    return folder


@contextlib.contextmanager
def prepared(program: Path, profile: Path, workspace: Path) -> Generator[Prepared]:
    """Write what one request's engine reads, and remove it afterwards.

    Raises:
        WorkspaceError: a folder or this PC's architecture does not allow the sandbox.
    """
    shared = private_tempdir()
    try:
        try:
            (shared / "filter").write_bytes(seccomp.program())
            (shared / "commands.json").write_text(json.dumps(commands_file()), encoding="utf-8")
            state, tmp = state_folder(profile), open_tmp(workspace)
        except (OSError, seccomp.UnsupportedError) as exc:
            raise WorkspaceError from exc
        try:
            yield Prepared(engine_command(program, state, workspace, shared, tmp), (tmp,), shared)
        finally:
            os.close(tmp)
    finally:
        shutil.rmtree(shared, ignore_errors=True)


def engine_command(
    program: Path, state: Path, workspace: Path, shared: Path, tmp_fd: int
) -> list[str]:
    """Return the command that starts the engine in its own scope and sandbox."""
    pillow = Path(PIL.__file__).parent
    return [
        *SCOPE,
        BWRAP,
        *ISOLATED,  # the network too: the way out of a command leads through this server
        *SYSTEM,
        *view(),
        "--hostname",
        "jarvis-profile",
        "--ro-bind",
        str(program),
        PROGRAM,
        "--ro-bind",
        str(pillow),
        f"{MEDIA}/PIL",
        "--ro-bind-try",
        str(pillow.parent / "pillow.libs"),
        f"{MEDIA}/pillow.libs",
        "--ro-bind-try",
        "/etc/ssl",
        "/etc/ssl",
        "--ro-bind-try",
        "/etc/ca-certificates",
        "/etc/ca-certificates",
        "--ro-bind",
        str(GITCONFIG),
        "/etc/gitconfig",
        "--ro-bind",
        str(HOSTS),
        "/etc/hosts",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--bind-fd",
        str(tmp_fd),
        "/tmp",  # ruff: ignore[hardcoded-temp-file] - the workspace's own scratch folder
        "--tmpfs",
        "/run",
        "--ro-bind",
        str(shared),
        SHARED,
        "--bind",
        str(state),
        STATE,
        "--bind",
        str(workspace),
        WORKSPACE,
        "--chdir",
        WORKSPACE,
        "--setenv",
        "PATH",
        "/usr/bin",
        "--setenv",
        "HOME",
        STATE,
        "--setenv",
        "TMPDIR",
        "/tmp",  # ruff: ignore[hardcoded-temp-file] - as above
        "--setenv",
        "LANG",
        "C.UTF-8",
        PROGRAM,
        "--folder",
        WORKSPACE,
        "--state",
        STATE,
        "--commands",
        f"{SHARED}/commands.json",
    ]
