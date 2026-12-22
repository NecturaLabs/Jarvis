"""How this process starts Jarvis's own Rust programs, built in `host-rs/` (ADR 0070, ADR 0072).

A program gets nothing of this process but one end of a private pair of sockets, as its standard
input. When either end closes, the other reads its end, so neither outlives the other.
"""

from __future__ import annotations

import contextlib
import socket
import subprocess
from pathlib import Path

type Process = subprocess.Popen[bytes]  # a program that was started

BUILT = Path(__file__).parents[4] / "host-rs" / "target" / "release"
START_S = 10.0  # for a program to say that it is ready, or which version it is
END_S = 5.0  # for a program to end once its socket is closed


def problem(path: Path, name: str, protocol: int) -> str:
    """Return why the program at `path` cannot be used as `name`, or "" when it can."""
    if not path.is_file():
        return f"there is no program at {path}"
    try:
        said = subprocess.run(
            [str(path), "--version"],
            capture_output=True,
            text=True,
            timeout=START_S,
            check=True,
            env={},
        ).stdout.split()
    except OSError, subprocess.SubprocessError, ValueError:
        return f"{path} does not run"
    if said[:1] != [name] or said[-2:] != ["protocol", str(protocol)]:
        return f"{path} was built from another version of Jarvis"
    return ""


def start(path: Path, theirs: socket.socket) -> Process:
    """Start the program at `path` with the socket `theirs`. Its errors go to this process's log."""
    return subprocess.Popen(
        [str(path)], stdin=theirs.fileno(), stdout=subprocess.DEVNULL, env={}, cwd="/"
    )


def hang_up(link: socket.socket) -> None:
    """Close a socket another thread may be reading, which `close` alone leaves open."""
    with contextlib.suppress(OSError):
        link.shutdown(socket.SHUT_RDWR)
    link.close()


def end(process: Process) -> int:
    """Wait for a program whose socket was closed to end, and end it when it does not."""
    try:
        return process.wait(END_S)
    except subprocess.TimeoutExpired:
        process.kill()
        return process.wait()
