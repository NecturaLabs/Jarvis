"""What the Rust program knows of the requests it keeps, for this process.

`jarvis-web` holds the line for the model, what waits in each chat and the life of a request
(`host-rs/web/src/runs/`). This process still answers some pages and computers itself, and does the
work of a request. What those need of the line they ask here: `host-rs/web/src/runs/asked.rs` is the
other side. While the program is away an account counts as busy, so nothing starts twice.
"""

import contextlib
import json
import socket
from typing import TYPE_CHECKING, Any, Final, cast

from jarvis_host.webchat.chaterrors import ChatBusyError, ChatDrainingError, ChatStoppedError

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

ANSWER_S: Final = 30.0  # the program answers from its memory, and waits a few seconds at most
LOOK_S: Final = 1.0  # how often a call that waits for the model looks whether it is still wanted
_NOBODY: Final[dict[str, object]] = {
    "slots": 1, "running": 0, "waiting": 0, "place": 0, "mine_running": False, "last": {},
}  # fmt: skip


def _wait_for(held: socket.socket, gone: Callable[[], bool]) -> None:
    """Return once the program holds for this process what `held` was opened for.

    Raises:
        ChatBusyError: it is another's, or the program is gone.
        ChatDrainingError: the service is restarting.
        ChatStoppedError: it is not wanted any more (`gone`).
    """
    held.settimeout(LOOK_S)
    said = b""
    while not said.endswith(b"\n"):
        try:
            piece = held.recv(4096)
        except TimeoutError:
            if gone():
                raise ChatStoppedError from None
            continue
        except OSError:
            piece = b""
        if not piece:
            raise ChatBusyError
        said += piece
    match json.loads(said).get("why"):
        case None:
            return
        case "stopped":
            raise ChatStoppedError
        case "restarting":
            raise ChatDrainingError
        case _:
            raise ChatBusyError


class ProgramLine:
    """The questions for one running program, over the pair of sockets it was started with."""

    def __init__(self, link: socket.socket) -> None:
        """Ask over `link`, whose other end the program reads."""
        self._link = link

    def _open(self, what: str, **values: object) -> socket.socket:
        """Ask a question. Its answer comes on the socket returned.

        Raises:
            OSError: the program is gone.
        """
        ours, theirs = socket.socketpair()
        with theirs:
            try:
                question = json.dumps({"what": what, **values}).encode()
                socket.send_fds(self._link, [question], [theirs.fileno()])
            except OSError:
                ours.close()
                raise
        return ours

    def _ask(self, what: str, *, wait_s: float = ANSWER_S, **values: object) -> object:
        """Return the answer to a question, or None when the program is gone."""
        with contextlib.suppress(OSError, ValueError), self._open(what, **values) as held:
            held.settimeout(wait_s)
            with held.makefile("rb") as lines:
                return json.loads(lines.readline())
        return None

    @contextlib.contextmanager
    def _hold(self, what: str, gone: Callable[[], bool], **values: object) -> Generator[None]:
        """Hold what is asked for until the block ends.

        Raises:
            ChatBusyError: the program is gone.
        """
        try:
            held = self._open(what, **values)
        except OSError:
            raise ChatBusyError from None
        with held:
            _wait_for(held, gone)
            try:
                yield
            finally:
                with contextlib.suppress(OSError):  # until the program has it back
                    held.shutdown(socket.SHUT_WR)
                    held.settimeout(ANSWER_S)
                    held.recv(1)

    def claim(
        self, profile: str, gone: Callable[[], bool]
    ) -> contextlib.AbstractContextManager[None]:
        """Hold a turn of the model for a call that no page follows."""
        return self._hold("claim", gone, profile=profile)

    def edit(self, profile: str) -> contextlib.AbstractContextManager[None]:
        """Keep the profile's requests away while its files are changed."""
        return self._hold("edit", lambda: False, profile=profile)

    def line(self, profile: str) -> dict[str, object]:
        """Return the line as this profile may see it."""
        return cast("dict[str, object]", self._ask("line", profile=profile) or _NOBODY)

    def holds(self, profile: str) -> bool:
        """Return whether the profile has a request in line or running, or changes its files."""
        return self._ask("holds", profile=profile) is not False

    def stop_profile(self, profile: str, *, clears: bool = False) -> None:
        """End what the profile runs, and with `clears` forget what waits."""
        self._ask("stop_profile", profile=profile, clears=clears)

    def end_session(self, profile: str, session: str) -> None:
        """End what a browser session runs and forget what it queued."""
        self._ask("end_session", profile=profile, session=session)

    def run(self, profile: str) -> dict[str, object] | None:
        """Return the profile's running request as a page that opens is told of it."""
        return cast("dict[str, object] | None", self._ask("run", profile=profile))

    def chats(self, profile: str) -> dict[str, object]:
        """Return the profile's chats that are not kept yet (`run_control.unsaved_chats`)."""
        known = self._ask("chats", profile=profile) or {"waiting": [], "running": None}
        return cast("dict[str, object]", known)

    def chat(self, profile: str, chat: str) -> dict[str, Any]:
        """Return what runs and waits in a chat (`run_control.going_on`)."""
        nothing = {"running": None, "steers": [], "queue": {"items": [], "held": False}}
        return cast("dict[str, Any]", self._ask("chat", profile=profile, chat=chat) or nothing)

    def drain(self, wait_s: float) -> int:
        """Have everything set aside for a restart, and return how many requests that were."""
        return cast("int", self._ask("drain", wait_s=wait_s + 5) or 0)
