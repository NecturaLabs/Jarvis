"""A web for look-ups that asks nobody: made-up results, and pages that behave as their names say.

What would have left goes to whoever `use` names. As a program this is `jarvis-reader` with that
web, which tells a test over loopback and waits for its word: `Heard` is the test's side.
"""

from __future__ import annotations

import json
import socket
import socketserver
import sys
import threading
from contextlib import contextmanager
from typing import TYPE_CHECKING, Protocol, cast, override

from jarvis.web.page import Body, PageError, PageReader
from jarvis_host.reader.__main__ import main as reader
from jarvis_host.web.arctic import ArcticShift, Comment, Post, RedditBusyError
from jarvis_host.web.searxng import Hit, Searched, SearchUnavailableError, Searxng

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

LISTED = "https://tides.example/today"


class Web(Protocol):
    """What hears of all that would have left."""

    def leaves(self, what: str) -> None:
        """Hear of it, and return once it may be answered."""
        ...


_now: list[Web] = []


def use(web: Web) -> None:
    """Have `web` hear of what leaves from now on."""
    _now[:] = [web]


def _web() -> Web:
    return _now[0]


def _find(_self: Searxng, query: str, **_more: object) -> Searched:
    _web().leaves(query)
    if query == "down":
        raise SearchUnavailableError("http://127.0.0.1:8888 is down", outside=True)
    if query == "nothing":
        return Searched([], [])
    return Searched([Hit("Tides “today”", LISTED, "High \U0001f30a at noon")], ["Noon"])


def _threads(_self: Searxng, query: str, *, limit: int, site: str) -> list[Hit]:
    _web().leaves(f"{query} {limit} {site}")
    return [Hit("Roasting", "https://www.reddit.com/r/Coffee/comments/abc123/beans/", "Beans")]


def _posts(_self: ArcticShift, ids: list[str]) -> dict[str, Post]:
    _web().leaves(f"posts {ids}")
    if ids == ["busy1"]:
        raise RedditBusyError(40)
    return (
        {"abc123": Post("abc123", "Coffee", "Roasting", 7, 1, "Light")} if "abc123" in ids else {}
    )


def _html(title: str, text: str) -> bytes:
    title = f"<title>{title}</title>"
    return (
        f"<html><head>{title}</head><body><article><p>{text}</p></article></body></html>".encode()
    )


def _fetched(
    _self: PageReader, url: str, *, refuse: Callable[[str], bool] | None, **_more: object
) -> Body:
    web = _web()
    web.leaves(url)
    said = _html("Tides", "High water is at noon.")
    match url.rpartition("/")[2]:
        case "onward":
            for onward in (f"{url}/more", "https://gulls.example/", "https://bad.example/"):
                if refuse is None or refuse(onward):
                    raise PageError("no", status=403)
                web.leaves(onward)
        case "gone":
            raise PageError("a private address of the owner's network", status=410)
        case "screen":
            text = "A required part couldn't load. Disable any ad blockers."
            said = _html("Client Challenge", text)
        case "long":
            said = _html("Long", "“Herons” wade. \U0001f426 " * 4000)
        case "empty":
            said = _html("Empty", "")
        case "fails":
            raise RuntimeError
        case _:
            pass  # any other page is a good one
    return Body(url, said, "text/html", "utf-8")


def patches() -> list[tuple[type, str, object]]:
    """What to put in the place of the real clients."""
    return [
        (Searxng, "find", _find),
        (Searxng, "search", _threads),
        (PageReader, "_fetched", _fetched),
        (ArcticShift, "posts", _posts),
        (ArcticShift, "top_comments", lambda *_: [Comment(4, "Good beans")]),
    ]


class Heard(socketserver.ThreadingTCPServer):
    """Hears what leaves a reader of its own, and lets it go on."""

    daemon_threads = True

    def __init__(self, web: Callable[[], Web]) -> None:
        """Pass it to the web that `web` returns."""
        self.web = web
        super().__init__(("127.0.0.1", 0), _Told)

    @contextmanager
    def listening(self) -> Generator[tuple[str, ...]]:
        """Return the command of a reader that tells this one."""
        thread = threading.Thread(target=self.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield (sys.executable, "-I", __file__, str(self.server_address[1]))
        finally:
            self.shutdown()
            thread.join()
            self.server_close()


class _Told(socketserver.StreamRequestHandler):
    @override
    def handle(self) -> None:
        what = json.loads(self.rfile.readline())
        cast("Heard", self.server).web().leaves(what)
        self.wfile.write(b"\n")


class _Tells:
    def __init__(self, port: int) -> None:
        self._port = port

    def leaves(self, what: str) -> None:
        with socket.create_connection(("127.0.0.1", self._port)) as told:
            told.sendall(json.dumps(what).encode() + b"\n")
            told.recv(1)


def main() -> int:
    """Be the reader, with this web."""
    for kind, name, stand_in in patches():
        setattr(kind, name, stand_in)
    use(_Tells(int(sys.argv[1])))
    return reader()


if __name__ == "__main__":
    sys.exit(main())
