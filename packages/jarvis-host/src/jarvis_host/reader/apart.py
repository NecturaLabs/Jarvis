"""The process in a sandbox that turns pages into text: a child of its own for each (ADR 0087).

It has no network, no process but its own and none of the user's files (`pages.command`), so what a
page does to the libraries that read it stays there. Each job is a socket. The child that is forked
for it reads the page from there, answers there and ends with it, within limits of its own. It has
no other socket, and cannot signal this process or its other children or leave anything for them.
This process reads no page itself and holds none.
"""

from __future__ import annotations

import contextlib
import ctypes
import gc
import json
import os
import resource
import select
import signal
import socket
import struct
import sys
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any, Final, NoReturn

from jarvis.web.page import Body, NoTextError, hidden_parts, page_of
from jarvis_host.webchat import seccomp

if TYPE_CHECKING:
    from collections.abc import Callable

# A page of the largest size with the most elements took 10 s and 260 MiB on a busy PC (2026-12-23).
MEMORY: Final = 768 * 1024 * 1024  # bytes of address space of one child
CPU_S: Final = 30
WALL_S: Final = 60  # it ends then, whatever it does
MOST_ASKED: Final = 32 * 1024 * 1024  # bytes of one job, more than a page or a browser's HTML has
MOST_SAID: Final = 32 * 1024 * 1024  # and of its answer
# Of that, bytes of JSON: what is made of it takes twenty times the room. A page's text is no part.
MOST_JSON: Final = 8 * 1024 * 1024
SIZES: Final = struct.Struct("!II")
_PIECE: Final = 256 * 1024
# What the libraries load only once they read a page, so that no child loads it again.
_SAMPLE: Final = (
    b"<html><head><title>Tides</title></head><body><article><h1>Tides</h1>"
    b"<p>High water is at noon today, and the herons wade in the shallows until then.</p>"
    b"<table><tr><td>Noon</td><td>4 m</td></tr></table></article></body></html>"
)


# What a child has no use for, beside what the whole sandbox may not call: a page that takes one
# over could stop the others with it, or leave something behind that outlives it and its limits.
_DENIED: Final = {
    "kill": 62,
    "tkill": 200,
    "tgkill": 234,
    "rt_sigqueueinfo": 129,
    "rt_tgsigqueueinfo": 297,
    "pidfd_open": 434,
    "pidfd_send_signal": 424,
    "setpriority": 141,
    "sched_setparam": 142,
    "sched_setscheduler": 144,
    "sched_setaffinity": 203,
    "sched_setattr": 314,
    "ioprio_set": 251,
    "process_madvise": 440,
    "process_mrelease": 448,
    "shmget": 29,
    "semget": 64,
    "msgget": 68,
    "mq_open": 240,
}
_PR_SET_SECCOMP: Final = 22
_PR_SET_NO_NEW_PRIVS: Final = 38
_SECCOMP_MODE_FILTER: Final = 2
_LIBC: Final = ctypes.CDLL(None, use_errno=True)


class _Rules(ctypes.Structure):
    """`struct sock_fprog`."""

    _fields_ = (("count", ctypes.c_ushort), ("rules", ctypes.c_void_p))


class BrokenError(Exception):
    """The other end is gone, or what came is no message."""


def say(sock: socket.socket, words: dict[str, Any], data: bytes = b"") -> None:
    """Send one message: JSON and raw bytes."""
    told = json.dumps(words, ensure_ascii=False).encode("utf-8", "surrogatepass")
    sock.sendall(SIZES.pack(len(told), len(data)) + told)
    sock.sendall(data)


def hear(
    sock: socket.socket, most: int, wait: Callable[[], None] = lambda: None
) -> tuple[dict[str, Any], bytes]:
    """Return one message of at most `most` bytes. `wait` is called before each read.

    Raises:
        BrokenError: none came whole.
    """
    sizes = SIZES.unpack(_exactly(sock, SIZES.size, wait))
    if sum(sizes) > most or sizes[0] > MOST_JSON:
        raise BrokenError
    told, data = (_exactly(sock, size, wait) for size in sizes)
    try:
        words = json.loads(told)
    except (ValueError, RecursionError) as exc:
        raise BrokenError from exc
    if not isinstance(words, dict):
        raise BrokenError
    return words, data


def _exactly(sock: socket.socket, size: int, wait: Callable[[], None]) -> bytes:
    came = bytearray()
    while len(came) < size:
        wait()
        try:
            piece = sock.recv(min(size - len(came), _PIECE))
        except OSError as exc:
            raise BrokenError from exc
        if not piece:
            raise BrokenError
        came += piece
    return bytes(came)


def answer(asked: dict[str, Any], data: bytes) -> tuple[dict[str, Any], bytes]:
    """Return what one job gives, a page with its text beside it, or what a page's HTML hides."""
    if asked["what"] == "hidden":
        found = hidden_parts(data.decode("utf-8", "surrogatepass"), asked["name_chars"])
        names = None if found.names is None else sorted(found.names)
        return {"keys": found.keys, "names": names}, b""
    try:
        page = page_of(Body(asked["url"], data, asked["kind"], asked["encoding"]))
    except NoTextError:
        return {"no_text": True}, b""
    told = asdict(page)
    text = str(told.pop("text"))
    return {"page": told}, text.encode("utf-8", "surrogatepass")


@dataclass(frozen=True, slots=True)
class _Child:
    pid: int
    ended: int  # a handle of the process, readable once it has ended
    job: socket.socket


class _Children:
    """The children at work. One whose job nobody waits for any more is killed."""

    def __init__(self) -> None:
        self._all: dict[int, _Child] = {}  # by both of its handles
        self.poll = select.poll()

    def fork(self, job: socket.socket) -> None:
        """Have a new child do `job`."""
        try:
            pid = os.fork()
        except OSError:  # its socket closes without an answer
            job.close()
            return
        if pid == 0:
            _live(job.detach())
        child = _Child(pid, os.pidfd_open(pid), job)
        for handle in (child.ended, job.fileno()):
            self._all[handle] = child
        self.poll.register(child.ended, select.POLLIN)
        self.poll.register(job, 0)  # that says when the other end is closed

    def heard(self, handle: int) -> None:
        """Bury the child that ended, or kill the one nobody waits for."""
        child = self._all.pop(handle, None)
        if child is None:
            return
        self.poll.unregister(handle)
        if handle == child.ended:
            os.waitpid(child.pid, 0)
            os.close(child.ended)
            if self._all.pop(child.job.fileno(), None) is not None:
                self.poll.unregister(child.job)
            child.job.close()
        else:  # its number stays taken until it is buried
            with contextlib.suppress(ProcessLookupError):
                signal.pidfd_send_signal(child.ended, signal.SIGKILL)


def _live(handle: int) -> NoReturn:
    """Do the job of one socket in this child, and end."""
    try:
        job = _only(handle)
        _limit()
        _shut()
        say(job, *_tried(job))
    except BaseException:  # ruff: ignore[catch-exception-or-base-exception, try-except-pass] - nobody hears, and it ends without an answer
        pass
    finally:
        os._exit(0)


def _only(handle: int) -> socket.socket:
    """Return the socket `handle`, as the one thing that this process still holds."""
    os.dup2(handle, 0)  # in the place of the socket that the jobs come from
    os.closerange(3, os.sysconf("SC_OPEN_MAX"))  # and those of the other children
    return socket.socket(fileno=0)


def _limit() -> None:
    signal.alarm(WALL_S)  # nothing handles it, so it ends this process also within a library
    for limit, most in (
        (resource.RLIMIT_AS, MEMORY),
        (resource.RLIMIT_CPU, CPU_S),
        (resource.RLIMIT_NPROC, 0),
        (resource.RLIMIT_FSIZE, 0),
        (resource.RLIMIT_CORE, 0),
    ):
        resource.setrlimit(limit, (most, most))


def _shut() -> None:
    """Have the calls of `_DENIED` fail from now on, and any limit but its own stay as it is.

    Raises:
        OSError: they would not.
    """
    rules = seccomp.program(_DENIED.values(), only_own_limits=True)
    kept = ctypes.create_string_buffer(rules, len(rules))
    told = _Rules(len(rules) // seccomp.RULE_BYTES, ctypes.addressof(kept))
    for option, value, beside in (
        (_PR_SET_NO_NEW_PRIVS, 1, None),
        (_PR_SET_SECCOMP, _SECCOMP_MODE_FILTER, ctypes.byref(told)),
    ):
        nothing = ctypes.c_ulong(0)
        if _LIBC.prctl(option, ctypes.c_ulong(value), beside, nothing, nothing):
            raise OSError(ctypes.get_errno(), "no filter")


def _tried(job: socket.socket) -> tuple[dict[str, Any], bytes]:
    try:
        return answer(*hear(job, MOST_ASKED))
    except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - told by its kind alone: its words may be the page's
        return {"failed": type(exc).__name__}, b""


def serve(control: socket.socket) -> None:
    """Fork a child for each socket that comes, until the other end closes."""
    children = _Children()
    children.poll.register(control, select.POLLIN)
    while True:
        for handle, _ in children.poll.poll():
            if handle != control.fileno():
                children.heard(handle)
                continue
            said, jobs, _, _ = socket.recv_fds(control, 1, 1, socket.MSG_CMSG_CLOEXEC)
            if not said:
                return
            for job in jobs:
                children.fork(socket.socket(fileno=job))


def main() -> int:
    """Serve the socket given as standard input."""
    control = socket.socket(fileno=os.dup(0))
    page_of(Body("http://127.0.0.1/", _SAMPLE, "text/html", ""))
    gc.collect()
    gc.freeze()  # what is there now is no garbage: a child leaves it, and with it the shared pages
    serve(control)
    return 0  # and with this process the sandbox ends, and every child


if __name__ == "__main__":
    sys.exit(main())
