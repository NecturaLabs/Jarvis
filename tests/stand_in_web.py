"""A web for look-ups that asks nobody: made-up results, and pages that behave as their names say.

`web_of` serves it to the test build of `jarvis-tools`, and what would have left goes to the test,
which may have it wait. The server and `jarvis-reader` start that build by its path in `[tools]`:
both are the real ones.
"""

import contextlib
from typing import TYPE_CHECKING

import httpx
from looked_up import SERVICE, html
from rust_relay import Handled, Relay

from jarvis import contract
from jarvis.config import ToolsConfig
from jarvis_host import toolprogram

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

LISTED = "https://tides.example/today"
_REDDIT = contract.WEB["services"]["reddit"]
_POST = {
    "id": "abc123",
    "subreddit": "Coffee",
    "title": "Roasting",
    "score": 7,
    "num_comments": 1,
    "selftext": "Light",
}
_COMMENT = {"kind": "t1", "data": {"score": 4, "body": "Good beans"}}


def _found(query: str) -> httpx.Response:
    if query == "down":
        return httpx.Response(503)
    hit = {"title": "Tides “today”", "url": LISTED, "content": "High \U0001f30a at noon"}
    if "site:" in query:  # a search of one site, which only a thread search makes
        address = "https://www.reddit.com/r/Coffee/comments/abc123/beans/"
        hit = {"title": "Roasting", "url": address, "content": "Beans"}
    said = {"results": [hit], "answers": [{"answer": "Noon"}]}
    return httpx.Response(200, json={"results": []} if query == "nothing" else said)


def _archive(url: httpx.URL) -> httpx.Response:
    asked = url.params.get("ids") or url.params.get("link_id") or ""
    if "busy1" in asked:
        return httpx.Response(429, headers={"x-ratelimit-reset": "40"})
    kept = [_COMMENT if "comments" in url.path else _POST] if "abc123" in asked else []
    return httpx.Response(200, json={"data": kept})


_ONWARD = {
    "onward": "/onward/more",
    "more": "https://gulls.example/",
    "": "https://bad.example/",
}


def _page(url: httpx.URL) -> httpx.Response:
    said = html("Tides", "High water is at noon.")
    match url.path.rpartition("/")[2]:
        case "onward" | "more":
            onward = _ONWARD[url.path.rpartition("/")[2]]
            return httpx.Response(302, headers={"location": onward})
        case "" if url.host == "gulls.example":
            return httpx.Response(302, headers={"location": _ONWARD[""]})
        case "gone":
            return httpx.Response(410)
        case "screen":
            text = "A required part couldn't load. Disable any ad blockers."
            said = html("Client Challenge", text)
        case "long":
            said = html("Long", "“Herons” wade. \U0001f426 " * 4000)
        case "empty":
            said = html("Empty", "")
        case _:
            pass  # any other page is a good one
    body = httpx.ByteStream(said.encode())
    return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"}, stream=body)


@contextlib.contextmanager
def web_of(folder: Path, leaves: Callable[[str], object]) -> Generator[ToolsConfig]:
    """Return the settings of tools that ask this web.

    `leaves` hears of each search by its words and of anything else by its address, and what left is
    answered once it returns.
    """

    def answer(request: httpx.Request) -> httpx.Response:
        if searched := str(request.url).startswith(SERVICE):
            leaves(request.url.params["q"])
        else:
            leaves(str(request.url))
        if searched:
            return _found(request.url.params["q"])
        if str(request.url).startswith(_REDDIT):
            return _archive(request.url)
        return _page(request.url)

    folder.mkdir()
    client = httpx.Client(transport=httpx.MockTransport(answer))
    relay = Relay(Handled(client), folder)
    try:
        yield ToolsConfig(program=str(relay.path))
    finally:
        toolprogram.shared(relay.path).close()  # what a server in this process started
        relay.close()
