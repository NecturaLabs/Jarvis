"""The reader's side of the process that turns pages into text (`apart`): its start and its jobs."""

from __future__ import annotations

import contextlib
import logging
import os
import select
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, cast

import jarvis
import jarvis_host
from jarvis import contract
from jarvis.operations import OperationStoppedError
from jarvis.web.page import (
    MAX_PAGE_IMAGES,
    MAX_TITLE,
    NO_TEXT,
    Hidden,
    NoTextError,
    Page,
    PageError,
    check_url,
)
from jarvis_host.reader.apart import MOST_SAID, WALL_S, BrokenError, hear, say
from jarvis_host.webchat import seccomp
from jarvis_host.webchat.shell import BWRAP

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from jarvis.web.page import Body

LOG = logging.getLogger(__name__)
_SAID: Final[dict[str, str]] = contract.WEB["said"]["page"]
_STOPPED: Final[str] = contract.MEDIA["said"]["watch"]["stopped"]
PATIENCE_S: Final = WALL_S + 10.0  # for one page, whose child ends by itself before
CHECK_S: Final = 0.25  # how often it is asked whether somebody still waits
END_S: Final = 5.0
# Beside what no command of the web chat may call (`seccomp`): sockets, and other processes' memory.
_DENIED: Final = {
    "socket": 41,
    "connect": 42,
    "ptrace": 101,
    "process_vm_readv": 310,
    "process_vm_writev": 311,
    "pidfd_getfd": 438,
}


def command(filter_fd: int) -> list[str]:
    """Return what starts `apart` in a sandbox that shows the programs' own files alone."""
    shown = {
        Path(sys.prefix),
        *(Path(one.__file__).resolve().parents[1] for one in (jarvis, jarvis_host)),
        contract.FOLDER,
    }
    if not (base := Path(sys.base_prefix)).resolve().is_relative_to("/usr"):
        shown |= {base, base.resolve(), *_names_of(base.resolve())}
    binds = (part for path in sorted(shown) for part in ("--ro-bind", str(path), str(path)))
    links = (one for one in map(Path, ("/bin", "/lib", "/lib64")) if one.is_symlink())
    return [
        BWRAP,
        "--unshare-all",  # the network, too
        "--new-session",
        "--clearenv",
        "--cap-drop",
        "ALL",
        "--ro-bind",
        "/usr",
        "/usr",
        *(part for one in links for part in ("--symlink", str(one.readlink()), str(one))),
        *binds,
        "--dev",
        "/dev",
        "--remount-ro",
        "/",
        "--chdir",
        "/",
        "--seccomp",
        str(filter_fd),
        sys.executable,
        "-I",
        "-m",
        "jarvis_host.reader.apart",
    ]


def _names_of(base: Path) -> Iterator[Path]:
    """Yield the names of the folder `base` on the way of links from this environment to it."""
    program = Path(sys.executable)
    while program.is_symlink():
        program = program.parent / program.readlink()
        if (folder := program.parents[1]).resolve() == base:  # another one can be the home folder
            yield folder


class Pages:
    """Has pages turned into text in the sandbox, which starts when it is needed."""

    def __init__(self) -> None:
        """Start nothing yet."""
        super().__init__()
        self._lock = threading.Lock()  # over the two below
        self.process: subprocess.Popen[bytes] | None = None
        self._control: socket.socket | None = None

    def start(self) -> None:
        """Start the sandbox if it does not run, and do not wait for it."""
        with contextlib.suppress(OSError), self._lock:  # whoever needs it hears of it
            self._running()

    def page(self, body: Body, stopped: Callable[[], bool]) -> Page:
        """Return what `page_of` does. A `PageError` says that it took too much or broke off.

        Raises:
            NoTextError: the page has no readable text.
        """
        asked = {"what": "page", "url": body.url, "kind": body.kind, "encoding": body.encoding}
        said = self._ask(asked, body.data, stopped)
        if said.get("no_text") is True:
            raise NoTextError(NO_TEXT)
        return _checked(said.get("page"), body.url)

    def hidden(self, html: str, name_chars: int, stopped: Callable[[], bool]) -> Hidden:
        """Return what `hidden_parts` does.

        Raises:
            PageError: the page could not be read, or not within its limits.
        """
        asked = {"what": "hidden", "name_chars": name_chars}
        said = self._ask(asked, html.encode("utf-8", "surrogatepass"), stopped)
        keys, names = said.get("keys"), said.get("names")
        if not _are_words(keys) or not (names is None or _are_words(names)):
            raise PageError(_SAID["unread"])
        kept = None if names is None else frozenset(cast("list[str]", names))
        return Hidden(tuple(cast("list[str]", keys)), kept)

    def close(self) -> None:
        """End the sandbox, and with it whatever it does."""
        with self._lock:
            process, self.process = self.process, None
            control, self._control = self._control, None
        if control is not None:
            control.close()
        if process is not None:
            _end(process)

    def _ask(
        self, asked: dict[str, Any], data: bytes, stopped: Callable[[], bool]
    ) -> dict[str, Any]:
        """Return the answer of a child to one job.

        Raises:
            PageError: it gave none, or not in time.
        """
        ours, theirs = socket.socketpair()
        until = time.monotonic() + PATIENCE_S
        with ours:
            try:
                with theirs:
                    self._hand_over(theirs)
                ours.settimeout(PATIENCE_S)
                say(ours, asked, data)
                said, _ = hear(ours, MOST_SAID, lambda: _wait(ours, until, stopped))
            except TimeoutError as exc:
                raise PageError(_SAID["slow"]) from exc
            except (OSError, BrokenError) as exc:
                LOG.warning("A page was not turned into text: %s", type(exc).__name__)
                raise PageError(_SAID["unread"]) from exc
        if (failed := said.get("failed")) is not None:
            kind = failed if isinstance(failed, str) and failed.isidentifier() else "unknown"
            LOG.warning("A page was not turned into text: %s", kind[:60])
            raise PageError(_SAID["unread"])
        return said

    def _hand_over(self, job: socket.socket) -> None:
        with self._lock:
            try:
                socket.send_fds(self._running(), [b"p"], [job.fileno()])
            except BrokenPipeError, ConnectionResetError:  # it ends, and has let go of its socket
                if self.process is not None:
                    _end(self.process)
                socket.send_fds(self._running(), [b"p"], [job.fileno()])

    def _running(self) -> socket.socket:
        """Return the socket to the sandbox, started if it does not run; the lock is held.

        Raises:
            OSError: it cannot be started.
        """
        process, control = self.process, self._control
        if control is not None and process is not None and process.poll() is None:
            return control
        if control is not None and process is not None:
            control.close()
            LOG.warning("The sandbox for pages ended by itself: %s", _end(process))
        ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        with theirs:
            try:
                self.process = start_sandbox(theirs)
            except OSError as exc:
                ours.close()
                self.process = self._control = None
                LOG.error("The sandbox for pages did not start: %s", exc.strerror)  # ruff: ignore[logging-error-instead-of-exception] - that says it all
                raise
        self._control = ours
        return ours


def start_sandbox(theirs: socket.socket) -> subprocess.Popen[bytes]:
    """Start `apart` in its sandbox, with `theirs` as the socket that its jobs come from."""
    # Not `--die-with-parent`: that is the thread, which ends with its look-up. It ends when this
    # process's end of the socket is closed, however that comes.
    kept = os.memfd_create("filter")
    try:
        os.write(kept, seccomp.program(_DENIED.values()))
        os.lseek(kept, 0, os.SEEK_SET)
        return subprocess.Popen(
            command(kept),
            stdin=theirs.fileno(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            pass_fds=(kept,),
        )
    finally:
        os.close(kept)


def _end(process: subprocess.Popen[bytes]) -> int:
    try:
        return process.wait(END_S)
    except subprocess.TimeoutExpired:
        process.kill()
        return process.wait()


def _wait(sock: socket.socket, until: float, stopped: Callable[[], bool]) -> None:
    """Wait until something can be read.

    Raises:
        OperationStoppedError: nobody waits for it any more.
        TimeoutError: it takes too long.
    """
    ready = select.poll()
    ready.register(sock, select.POLLIN)
    while not ready.poll(CHECK_S * 1000):
        if stopped():
            raise OperationStoppedError(_STOPPED)
        if time.monotonic() > until:
            raise TimeoutError


def _are_words(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(one, str) for one in value)


def _checked(said: object, url: str) -> Page:
    """Return the page a child told of: a hostile one may have told it.

    Raises:
        PageError: it is none.
    """
    told = cast("dict[str, Any]", said if isinstance(said, dict) else {})
    title, text, image, images = (told.get(key) for key in ("title", "text", "image", "images"))
    if not _are_words([title, text, image]) or not isinstance(images, list):
        raise PageError(_SAID["unread"])
    shown: list[tuple[str, str]] = []
    for one in images[:MAX_PAGE_IMAGES]:
        if not _are_words(one) or len(one) != 2:  # ruff: ignore[magic-value-comparison] - an address and its words
            raise PageError(_SAID["unread"])
        shown.append((check_url(one[0]), one[1]))
    own = check_url(str(image)) if image else ""
    return Page(url, str(title)[:MAX_TITLE], str(text), own, tuple(shown))
