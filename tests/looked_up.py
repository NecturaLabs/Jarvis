"""The web tools for tests, with the built program behind them and a test's own network.

`JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/relayed` names the program. What asks it is
skipped without. A test module imports `web_programs` and lists it in its `__all__`, and makes its
tools with `ops_on`: every request of the program then ends at the `httpx` client given there.
"""

import dataclasses
import threading
from typing import TYPE_CHECKING, Any, override
from urllib.parse import urlsplit

import httpx
import pytest
from rust_relay import RELAYED, Handled, Relay

from jarvis import contract
from jarvis.operations import OperationRefusedError, Result, request_scope, validate_args
from jarvis_host.toolprogram import ToolProgram
from jarvis_host.web import online
from jarvis_host.web.found import REMEMBERED
from jarvis_host.web.links import SEARCHES
from jarvis_host.web.ops import WebOps
from jarvis_host.web.outgoing import hides

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from rust_relay import World

    from jarvis.config import Config
    from jarvis.pictures import Picture
    from jarvis_host.web.found import Found, ImageHit, Numbered

needs_program = pytest.mark.skipif(not RELAYED, reason="needs the program's test build")
SERVICE = "http://127.0.0.1:8888"  # where the search service is by default


class Asked(WebOps):
    """The web tools, where a call without the built program skips its test.

    An address is then let in when it was given or holds no secret, as the program has it, so that
    the tests of what comes after it run all the same.
    """

    @property
    def found(self) -> Found:
        """What the look-ups found."""
        return self._found

    @override
    def admit(self, url: str) -> str:
        if RELAYED:
            return super().admit(url)
        self.addresses.listen()
        here = urlsplit(url).hostname in {"localhost", "127.0.0.1"}
        if not here and url not in self._found.given and hides(url, whole=True):
            raise OperationRefusedError(contract.WEB["outgoing"]["said"]["secret"])
        if self.check_sources:
            self._found.admit(url)
        with self._found.lock:
            self._found.urls.append(url)
        return url

    @override
    def _clocked(self, name: str, args: dict[str, Any]) -> Result:
        _built()
        return super()._clocked(name, args)

    @override
    def _said(
        self, name: str, args: dict[str, Any], seen: dict[int, Picture] | None = None
    ) -> dict[str, Any]:
        _built()
        return super()._said(name, args, seen)


def _built() -> None:
    if not RELAYED:
        pytest.skip("needs the program's test build")


@dataclasses.dataclass(slots=True)
class _Programs:
    """The programs of one test, one for each network."""

    folder: Path
    relays: dict[int, tuple[httpx.Client, Relay[Any]]] = dataclasses.field(default_factory=dict)
    lock: threading.Lock = dataclasses.field(default_factory=threading.Lock)

    def of(self, client: httpx.Client, world: World | None) -> ToolProgram:
        if not RELAYED:
            return ToolProgram(self.folder / "none")
        with self.lock:  # requests side by side ask for the same one
            if id(client) not in self.relays:
                folder = self.folder / f"program-{len(self.relays)}"
                folder.mkdir()
                self.relays[id(client)] = client, Relay(Handled(client), folder, world)
            return self.relays[id(client)][1].program


_NOW: list[_Programs] = []


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - each test of the module asks one
def web_programs(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Keep the programs of a test, and end them after it."""
    made = _Programs(tmp_path_factory.mktemp("web"))  # a test may look at all of its own folder
    _NOW.append(made)
    yield
    _NOW.remove(made)
    for _, relay in made.relays.values():
        relay.close()


def program_on(client: httpx.Client, world: World | None = None) -> ToolProgram:
    """Return this test's program whose requests end at `client`."""
    return _NOW[-1].of(client, world)


def ops_on(
    client: httpx.Client,
    config: Config,
    *,
    world: World | None = None,
    **more: Any,  # ruff: ignore[any-type] - `WebOps`' own
) -> Asked:
    """Return the web tools of `config` whose requests end at `client`."""
    return Asked(config, program_on(client, world), **more)


def wire(monkeypatch: pytest.MonkeyPatch, client: httpx.Client) -> None:
    """Have the web tools of every channel that is built from now on ask `client`."""

    def ops(config: Config, _program: ToolProgram, **more: Any) -> WebOps:  # ruff: ignore[any-type] - `WebOps`' own
        return ops_on(client, config, **more)

    monkeypatch.setattr(online, "WebOps", ops)


@dataclasses.dataclass(slots=True)
class Made:
    """A made-up web: what a search finds, and pages, pictures and threads by what names them."""

    results: list[dict[str, str]] = dataclasses.field(default_factory=list)
    pictures: list[dict[str, str]] = dataclasses.field(default_factory=list)
    pages: dict[str, httpx.Response | str] = dataclasses.field(default_factory=dict)
    posts: dict[str, dict[str, Any]] = dataclasses.field(default_factory=dict)
    comments: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    busy: int = 0  # seconds for which the archive wants to be left alone
    asked: list[httpx.Request] = dataclasses.field(default_factory=list)

    def client(self) -> httpx.Client:
        """Return a client that asks this web."""
        return httpx.Client(transport=httpx.MockTransport(self.answer))

    def searched(self) -> list[str]:
        """Return what was searched for."""
        return [one.url.params["q"] for one in self.asked if one.url.host == "127.0.0.1"]

    def read(self) -> list[str]:
        """Return the addresses asked for, without those of a search."""
        return [str(one.url) for one in self.asked if one.url.host != "127.0.0.1"]

    def answer(self, request: httpx.Request) -> httpx.Response:
        """Answer one request. A page that nobody made up is not there."""
        self.asked.append(request)
        url, found = str(request.url), self.results
        if request.url.host == "127.0.0.1":
            if request.url.params.get("categories") == "images":
                found = self.pictures
            return httpx.Response(200, json={"results": found})
        if url.startswith(contract.WEB["services"]["reddit"]):
            if self.busy:
                return httpx.Response(429, headers={"x-ratelimit-reset": str(self.busy)})
            if url.partition("?")[0].endswith("/comments/tree"):
                data: list[Any] = [{"kind": "t1", "data": one} for one in self.comments]
            else:
                ids = request.url.params["ids"].split(",")
                data = [self.posts[one] for one in ids if one in self.posts]
            return httpx.Response(200, json={"data": data})
        page = self.pages.get(url, httpx.Response(404))
        if isinstance(page, httpx.Response):
            return page
        body = httpx.ByteStream(page.encode())
        return httpx.Response(200, headers={"content-type": "text/html"}, stream=body)


def html(title: str, text: str) -> str:
    """Return a page with this title and text."""
    return (
        f"<html><head><title>{title}</title></head><body><article><p>{text}</p></article>"
        "</body></html>"
    )


def number(listed: Numbered, *items: str) -> int:
    """Give `items` the next numbers, as a search does, and return the first one."""
    first = listed.last + 1
    listed.last += len(items)
    kept = [*listed.items.items(), *enumerate(items, first)]
    listed.items = dict(kept[-REMEMBERED:])
    return first


def picture(found: Found, hit: ImageHit) -> str:
    """List a picture as an image search does, and return the id it is shown by."""
    found.image_number += 1
    name = f"i{found.image_number}"
    found.images[name] = hit
    found.searched.add(name)
    return name


def look_up(ops: WebOps, name: str, **args: object) -> Result:
    """Run one call in a request of the user's, as the agent does."""
    op = next(op for op in ops.operations() if op.name == name)
    with request_scope(foreign=False, words="How do I descale it?"):
        return op.run(validate_args(op, args))


def read_ahead() -> None:
    """Wait until every page is read that a search still reads ahead."""
    for thread in threading.enumerate():
        if thread.name == SEARCHES:
            thread.join(5)
