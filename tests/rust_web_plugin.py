"""Runs the web tools' own tests with the Rust program at the network (ADR 0072).

`JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/relayed uv run pytest -p rust_web_plugin
tests/test_web_ops.py`. Each client a test makes sends its requests through the program to what the
test answers with. A call the program has no answer for fails the test, where Jarvis would go on in
Python.
"""

import dataclasses
from typing import TYPE_CHECKING, Any, override

import httpx
import pytest
from rust_relay import Canned, Handled, Relay

from jarvis.web.guard import PublicOnlyBackend, public_client
from jarvis.web.page import MAX_BYTES, MAX_PICTURE_BYTES, PageError
from jarvis_host.web.arctic import REQUEST_GAP_S
from jarvis_host.web.ops import Clients
from jarvis_host.web.rustclients import RustArchive, RustPages, RustSearch, RustTools

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    import httpcore
    from rust_relay import Resolver

    from jarvis.web.page import PageReader
    from jarvis_host.web.arctic import ArcticShift
    from jarvis_host.web.openmeteo import OpenMeteo
    from jarvis_host.web.searxng import Searxng

    type _Factory = Callable[[], httpx.Client] | None

# Tests that change or watch Python's own insides, and where the program is held to the same.
_IN_PYTHON = {
    "test_reading_stops_at_the_cap_instead_of_downloading_everything": "web_reads.json",
    "test_a_server_that_trickles_its_headers_is_stopped_at_the_read_deadline": "web_reads.json",
    "test_a_read_offers_http_2_first": "web_reads.json and tls.rs",
    "test_a_site_that_refuses_http_2_is_asked_again_over_http_1_1": "web_reads.json and tls.rs",
    "test_a_site_that_refuses_both_is_reported_as_refusing": "web_reads.json",
    "test_a_service_that_never_finishes_is_stopped_with_its_own_message": "web_reddit.json",
    "test_two_first_uses_at_once_make_one_web_client": "nothing: the program has one client",
    "test_the_weather_service_error_names_no_status_number": "contracts/web.json has the words",
}


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Skip what only Python can be tested with."""
    for item in items:
        name = item.originalname if isinstance(item, pytest.Function) else item.name
        if (elsewhere := _IN_PYTHON.get(name)) is not None:
            item.add_marker(pytest.mark.skip(reason=f"Python's insides; for Rust: {elsewhere}"))


class _Sure(RustTools):
    over = False  # the test: a page that is still read ahead then fails like any other

    @override
    def ask(self, name: str, args: dict[str, Any], **how: Any) -> dict[str, Any]:
        said = super().ask(name, args, **how)
        if not said and self.over:
            raise PageError("over")
        if not said or said.get("no_shared_tls"):
            pytest.fail(f"the program has no answer to {name}")
        return said


class _Swap:
    """The Rust clients of one test, by the `httpx` client each stands for."""

    def __init__(self, folder: Path) -> None:
        super().__init__()
        self._folder = folder
        self._canned: dict[int, Canned] = {}  # by backend, then by the client made from it
        self._tools: dict[int, tuple[object, _Sure]] = {}  # with what its key is the ID of
        self.relays: list[Relay[Any]] = []

    def close(self) -> None:
        for _, tools in self._tools.values():
            tools.over = True
        for relay in self.relays:
            relay.close()

    def backend(self, inner: httpcore.NetworkBackend, resolver: Resolver) -> PublicOnlyBackend:
        backend = PublicOnlyBackend(inner, resolver)
        self._canned[id(backend)] = Canned(inner, resolver)
        return backend

    def client(self, backend: PublicOnlyBackend) -> httpx.Client:
        client = public_client(backend)
        self._canned[id(client)] = self._canned[id(backend)]
        return client

    def tools(self, http: httpx.Client | None, factory: _Factory) -> _Sure:
        http = http or (factory() if factory else httpx.Client())
        if id(http) not in self._tools:
            folder = self._folder / f"program-{len(self.relays)}"
            folder.mkdir()
            canned = self._canned.get(id(http))
            relay = Relay(canned, folder) if canned else Relay(Handled(http), folder)
            self.relays.append(relay)
            self._tools[id(http)] = http, _Sure(relay.program)
        return self._tools[id(http)][1]

    def search(
        self, url: str, http: httpx.Client | None = None, *, factory: _Factory = None
    ) -> RustSearch:
        return RustSearch(url, self.tools(http, factory))

    def archive(
        self,
        http: httpx.Client | None = None,
        *,
        factory: _Factory = None,
        gap: float = REQUEST_GAP_S,
        **clocks: object,
    ) -> RustArchive:
        _own_clock(clocks)
        return RustArchive(self.tools(http, factory), _no_client, gap=gap)

    def pages(
        self,
        http: httpx.Client | None = None,
        *,
        factory: _Factory = None,
        max_bytes: int = MAX_BYTES,
        max_picture_bytes: int = MAX_PICTURE_BYTES,
        **clocks: object,
    ) -> RustPages:
        _own_clock(clocks)
        tools = self.tools(http, factory)
        pages = RustPages(
            tools, _no_client, max_bytes=max_bytes, max_picture_bytes=max_picture_bytes
        )
        self._tools[id(pages)] = pages, tools
        return pages

    def clients(
        self, search: Searxng, weather: OpenMeteo, reddit: ArcticShift, pages: PageReader
    ) -> Clients:
        clients = Clients(search, weather, reddit, pages)
        _, tools = self._tools.get(id(clients.pages), (None, None))
        return dataclasses.replace(clients, tools=tools)


def _own_clock(given: dict[str, object]) -> None:
    if {"clock", "sleep", "wall"} & given.keys():
        pytest.skip("on a clock of its own: contracts/cases/web_*.json times the program")


def _no_client() -> httpx.Client:
    pytest.fail("Python asked by itself")


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - every test runs through it
def _rust_web(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    swap = _Swap(tmp_path_factory.mktemp("rust"))  # a test may look at all of its own folder
    for name, made in (
        ("Searxng", swap.search),
        ("ArcticShift", swap.archive),
        ("PageReader", swap.pages),
        ("Clients", swap.clients),
        ("PublicOnlyBackend", swap.backend),
        ("public_client", swap.client),
    ):
        if hasattr(request.module, name):
            monkeypatch.setattr(request.module, name, made)
    yield
    swap.close()
