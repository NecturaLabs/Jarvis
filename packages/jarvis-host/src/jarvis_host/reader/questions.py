"""What the Rust program asks for the requests of this PC: pages and a browser (ADR 0087).

It fetches a page itself and hands over its bytes, and decides by itself what may be opened. Its
answers and questions can be longer than a line, so each is said whole (`say_whole`): the sizes of
its words and of its raw bytes first, then the pieces of both.
"""

from __future__ import annotations

import functools
import json
import logging
import re
import select
import time
import traceback
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, cast

from jarvis import logfiles
from jarvis.config import FilesConfig
from jarvis.operations import OperationError, OperationRefusedError, OperationStoppedError
from jarvis.web.guard import public_client
from jarvis.web.page import NoTextError, PageError, PageReader, fetched
from jarvis_host.pc.boundary import Boundary
from jarvis_host.pc.workspace import sandbox_files
from jarvis_host.reader.sites import may_reach
from jarvis_host.speechproc import wire
from jarvis_host.web.browser import BrowserError, Element, UncertainActionError
from jarvis_host.web.liveapp import open_app
from jarvis_host.web.preview import open_preview

if TYPE_CHECKING:
    import socket
    from collections.abc import Callable

    from jarvis.web.page import Page
    from jarvis_host.reader.lookups import LookUps
    from jarvis_host.web.browser import Browser, View

LOG = logging.getLogger(__name__)
LARGEST: Final = 32 * 1024 * 1024  # bytes of one whole message
HEARD_S: Final = 30.0  # for the bytes of a page, which the program has already
_HALF: Final = re.compile(r"[\ud800-\udfff]")  # half a character, which no message can hold
_NO_BROWSER: Final = "there is no browser here"


def raised(error: Exception) -> str:
    """Return what kind of error it is and which line raised it: its words may repeat a request."""
    last = traceback.extract_tb(error.__traceback__)[-1]
    return f"{type(error).__name__} at {Path(last.filename).name}:{last.lineno}"


def say_whole(line: wire.Wire, words: dict[str, Any], data: bytes = b"") -> None:
    """Send words that may be longer than a line, and raw bytes."""
    told = _HALF.sub("\ufffd", json.dumps(words, ensure_ascii=False)).encode()
    line.send({"sizes": [len(told), len(data)]})
    for part in (told, data):
        for at in range(0, len(part), wire.MAX_BYTES):
            line.send({}, part[at : at + wire.MAX_BYTES])


def hear_whole(line: wire.Wire, timeout: float | None) -> tuple[dict[str, Any], bytes]:
    """Return what the program sent as `say_whole` does.

    Raises:
        GarbledError: it is no whole message.
    """
    said, _ = line.receive(timeout)
    sizes = said.get("sizes")
    if not isinstance(sizes, list) or [type(one) for one in sizes] != [int, int]:
        raise wire.GarbledError
    first, second = cast("list[int]", sizes)
    if min(first, second) < 0 or first + second > LARGEST:
        raise wire.GarbledError
    came = bytearray()
    while len(came) < first + second:
        _, piece = line.receive(timeout)
        if not piece:
            raise wire.GarbledError
        came += piece
    if len(came) != first + second:
        raise wire.GarbledError
    return json.loads(came[:first]), bytes(came[first:])


def has_left(held: socket.socket) -> bool:
    """Say whether nobody waits at the other end of a question's socket any more.

    The parts of a look-up ask this side by side, and a poll object serves one thread at a time.
    """
    if held.fileno() < 0:  # answered already
        return True
    left = select.poll()
    left.register(held, select.POLLRDHUP)
    return bool(left.poll(0))


class _Talk:
    """The socket of one question, and whether somebody still waits at its other end."""

    def __init__(self, held: socket.socket) -> None:
        super().__init__()
        self.line = wire.Wire(held)
        self._held = held

    def stopped(self) -> bool:
        return has_left(self._held)


def answers(
    answer: Callable[[LookUps, dict[str, Any], _Talk], None],
) -> Callable[[LookUps, dict[str, Any], socket.socket], None]:
    """Return `answer` as a thread runs it, with its request's labels and its socket closed."""

    @functools.wraps(answer)
    def run(ups: LookUps, question: dict[str, Any], held: socket.socket) -> None:
        talk = _Talk(held)
        with logfiles.request_labels(channel="", source="", request=str(question["request"])):
            try:
                answer(ups, question, talk)
            except wire.WireError, OperationStoppedError:
                pass  # the program is gone, or no longer wants it
            except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - its words may repeat what was asked
                LOG.error("A question for the reader broke off: %s", raised(exc))  # ruff: ignore[logging-error-instead-of-exception] - as above
            finally:
                talk.line.close()

    return run


def _told(read: Callable[[], Page]) -> dict[str, Any]:
    """Return a page, or why it was not read, as `jarvis_toolbox::lookups` takes either."""
    try:
        page = read()
    except PageError as exc:
        kind = "no_text" if isinstance(exc, NoTextError) else ""
        return {"unread": {"words": str(exc), "status": exc.status, "url": exc.url, "kind": kind}}
    told = {name: getattr(page, name) for name in ("url", "title", "text", "image", "images")}
    return {"page": told}


@answers
def page(ups: LookUps, question: dict[str, Any], talk: _Talk) -> None:
    """Make text of a page that the program fetched."""
    _, data = hear_whole(talk.line, HEARD_S)
    body = fetched(question["url"], data, question["kind"], question["content_type"])
    say_whole(talk.line, _told(lambda: ups.pages.page(body, talk.stopped)))


@answers
def fetch(ups: LookUps, question: dict[str, Any], talk: _Talk) -> None:
    """Read a page, or fetch a picture, whose site speaks no TLS that the program knows."""

    def refused(address: str) -> bool:
        return bool(may_reach(talk.line, [address])[0])

    reader = PageReader(factory=public_client)
    reader.turn = functools.partial(ups.pages.page, stopped=talk.stopped)
    url: str = question["url"]
    if not question["picture"]:
        say_whole(talk.line, _told(lambda: reader.read(url, refuse=refused)))
        return
    try:
        data = reader.picture(url, refuse=refused)
    except PageError as exc:
        say_whole(talk.line, {"why": str(exc)})
    else:
        say_whole(talk.line, {}, data)


@answers
def browse(ups: LookUps, question: dict[str, Any], talk: _Talk) -> None:
    """Read a page in a browser that is gone after it."""
    until = time.monotonic() + question["left"]

    def read() -> Page:
        if ups.browsing is None:
            raise PageError(_NO_BROWSER)
        left = functools.partial(_left, until)
        return ups.browsing.reads(None, talk.stopped, left)(question["url"])

    say_whole(talk.line, _told(read))


def _left(until: float) -> float:
    return until - time.monotonic()


class _Session:
    """A browser that stays open for as long as its talk, and does what is said there."""

    def __init__(self, ups: LookUps, question: dict[str, Any], stopped: Callable[[], bool]) -> None:
        super().__init__()
        if ups.browsing is None:
            raise OperationError(_NO_BROWSER)
        self._until = 0.0
        self.address = ""
        make = ups.browsing.maker(stopped, lambda: _left(self._until))
        asked = question["preview"]
        if asked is None:
            root = ups.browsing.root
            self.browser = make(ups.browsing.program, root, idle_close_s=question["idle"])
            return
        if asked.get("task"):  # without one, a folder is meant
            self.browser, self.address = open_app(
                asked["task"],
                asked["path"],
                ups.browsing.program,
                Path(asked["root"]),
                idle_close_s=question["idle"],
                make=make,
            )
            return
        files = FilesConfig.model_validate(asked["files"])
        self.browser, self.address = open_preview(
            asked["path"],
            Boundary.of(
                sandbox_files(files) if asked["sandbox"] else files,
                Path(asked["home"]),
                protected=map(Path, asked["protected"]),
                workspace=asked["workspace"],
            ),
            ups.browsing.program,
            Path(asked["root"]),
            idle_close_s=question["idle"],
            allow_workspace_root=asked["whole"],
            make=make,
        )

    def do(self, said: dict[str, Any]) -> tuple[dict[str, Any], bytes]:
        """Do one thing, within the seconds that its request still has."""
        self._until = time.monotonic() + said["left"]
        browser, data = self.browser, b""
        told: dict[str, Any]
        match said["do"]:
            case "view":
                shown = browser.view
                told = {"view": None if shown is None else _view(shown)}
            case "open":
                told = {"view": _view(browser.open(said["url"]))}
            case "link":
                told = {"address": browser.link(said["ref"])}
            case "href":
                told = {"address": browser.href(said["ref"])}
            case "input_type":
                told = {"type": browser.input_type(said["ref"])}
            case "click":
                view = browser.click(Element(*said["expect"]), said["page"], said["goes_to"])
                told = {"view": _view(view)}
            case "fill":
                view = browser.fill(
                    Element(*said["expect"]),
                    said["page"],
                    said["text"],
                    submit=said["submit"],
                    password=said["password"],
                )
                told = {"view": _view(view)}
            case "screenshot":
                shot = browser.screenshot(said["part"])
                told, data = {"title": shot.title, "urls": shot.urls}, shot.data
            case _:
                told = _tried(browser, said)
        return told, data


def _tried(browser: Browser, said: dict[str, Any]) -> dict[str, Any]:
    """Try or measure what the user builds, as the program put it together.

    Raises:
        GarbledError: it is nothing that can be done.
    """
    match said["do"]:
        case "act":
            return {"view": _view(browser.preview_action(said["commands"], said["page"]))}
        case "observe":
            state, build = browser.observe(), browser.preview_build
            return {"state": state, "build": "" if build is None else build()}
        case _:
            raise wire.GarbledError


def _view(view: View) -> dict[str, Any]:
    return {
        "url": view.url,
        "title": view.title,
        "text": view.text,
        "elements": [(one.ref, one.role, one.name) for one in view.elements],
        "withheld": view.withheld,
    }


def _failed(exc: BrowserError | OperationError) -> dict[str, Any]:
    """Return why something was not done, and of what kind that is."""
    match exc:
        case UncertainActionError():
            kind = "uncertain"
        case OperationRefusedError():
            kind = "refused"
        case _:
            kind = "failed"
    said = {"failed": str(exc), "kind": kind}
    if isinstance(exc, OperationError):  # it says more than why: whose words these are
        said |= {"origin": exc.origin, "note": exc.note}
    return said


@answers
def browser(ups: LookUps, question: dict[str, Any], talk: _Talk) -> None:
    """Keep a browser open for a conversation, and do in it what the program says."""
    try:
        session = _Session(ups, question, talk.stopped)
    except OperationError as exc:
        say_whole(talk.line, _failed(exc))
        return
    try:
        say_whole(talk.line, {"address": session.address})
        while True:
            said, _ = hear_whole(talk.line, None)
            try:
                told, data = session.do(said)
            except BrowserError as exc:
                told, data = _failed(exc), b""
            say_whole(talk.line, told, data)
    finally:
        session.browser.close()
