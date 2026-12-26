"""Previews of an app that a command of the same chat serves, on Jarvis Web.

A background command there has a network of its own, and none of its ports is this computer's. The
engine gives one that names a port a Unix socket, `<id>.<port>.sock`, in a folder that holds only
this chat's, and leads whoever connects to that port inside the command's sandbox. `open_app` gives
the app a browser session of its own whose proxy reaches that one socket and nothing else. It never
dials the port: on this computer, that may be another program's. The socket goes with the command.
"""

import os
import re
import socket
import stat
import time
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote

from jarvis.operations import OperationError
from jarvis_host.web.browser import Browser
from jarvis_host.web.proxy import LOOPBACK, EgressProxy

if TYPE_CHECKING:
    from collections.abc import Callable

FOLDER = Path("/run/apps")  # `host-rs/web/src/engine/toolbox.rs` puts it there
MAX_VISITS = 48  # below what the command's side takes at once
_TASK = re.compile(r"b[0-9]{1,6}")
_PORT = re.compile(r"[1-9][0-9]{3,4}")
_SUFFIX = ".sock"
# How long a server that was just started may take to listen, how often it is looked at, and how
# long a connection has to stay open for it to count as one: nobody listening closes it at once.
READY_S = 15.0
_EVERY_S = 0.2
_STAYS_S = 0.3


def _find(task: str, folder: Path) -> tuple[Path, int]:
    """Return the socket of a command by its ID, and the port behind it.

    Raises:
        OperationError: it is no ID, or that command serves nothing now.
    """
    if _TASK.fullmatch(task):
        for path in folder.iterdir() if folder.is_dir() else ():
            port = path.name.removeprefix(f"{task}.").removesuffix(_SUFFIX)
            if _PORT.fullmatch(port) and path.name == f"{task}.{port}{_SUFFIX}":
                return path, int(port)
        msg = (
            f"No background command {task} serves an app now. Start its server with run_command, "
            "with background and the port that it listens on."
        )
        raise OperationError(msg)
    msg = "A task is the ID of a background command, such as b1."
    raise OperationError(msg)


def _connect(path: Path, timeout: float) -> socket.socket:
    """Connect to the socket at `path` itself, never to what a link there leads to.

    Raises:
        OSError: there is none, it is no socket, or nobody answers.
    """
    at = os.open(path, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        if not stat.S_ISSOCK(os.fstat(at).st_mode):
            msg = "this is no socket"
            raise OSError(msg)
        line = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            line.settimeout(timeout)
            line.connect(f"/proc/self/fd/{at}")
        except BaseException:
            line.close()
            raise
        return line
    finally:
        os.close(at)


def _listens(path: Path) -> bool:
    """Return whether a server is there. Nothing is sent: that would be a request to it."""
    try:
        with _connect(path, _STAYS_S) as line:
            return bool(line.recv(1))
    except TimeoutError:
        return True  # it waits for a request
    except OSError:
        return False


def _wait(path: Path, task: str, port: int, ready_s: float) -> None:
    until = time.monotonic() + ready_s
    while not _listens(path):
        if time.monotonic() >= until or not path.exists():
            msg = (
                f"Nothing answers on port {port} of {task}. See what it printed with "
                "command_output: it may have ended, or listen on another port."
            )
            raise OperationError(msg)
        time.sleep(_EVERY_S)


def open_app(  # ruff: ignore[too-many-parameters] - the same options as a folder's preview
    task: str,
    page: str,
    program: str,
    runtime_dir: Path,
    *,
    idle_close_s: float,
    make: Callable[..., Browser] = Browser,
    folder: Path = FOLDER,
    ready_s: float = READY_S,
) -> tuple[Browser, str]:
    """Return a browser session for the app that background command `task` serves, and its address.

    `page` is the path on that server to begin with, "" for its first page. An `OperationError` says
    that the command serves nothing, or that its server does not answer.
    """
    path, port = _find(task, folder)
    _wait(path, task, port, ready_s)

    def reach(_address: str, _port: int, timeout: float) -> socket.socket:
        return _connect(path, timeout)

    origin = f"http://{LOOPBACK}:{port}"
    session = make(
        program,
        runtime_dir,
        idle_close_s=idle_close_s,
        proxy=lambda: EgressProxy(local_port=port, connect=reach, max_connections=MAX_VISITS),
        origin=origin,
        preview_build=lambda: f"{task}-{port}",  # it always shows what is there now
    )
    return session, f"{origin}/{quote(page.lstrip('/'), safe='/?#=&:+-._~%')}"
