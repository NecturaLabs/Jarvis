"""Runs Spotify's own tests with the Rust program at work (ADR 0075).

`JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/relayed uv run pytest -p rust_spotify_plugin
tests/test_spotify_ops.py`. The operations a test builds are the program's, its requests end at the
test's own fake of Spotify, and the test's clock and chance are the program's, too. A call the
program has no answer for fails the test, where Jarvis would go on in Python.
"""

import itertools
import random
import time
from typing import TYPE_CHECKING, Any, override

import pytest
import test_spotify_ops
from rust_relay import Handled, Relay, World

from jarvis_host.spotify.api import SpotifyApi
from jarvis_host.spotify.auth import TokenStore
from jarvis_host.spotify.rustspotify import RustSpotifyOps

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    import httpx

    from jarvis.config import SpotifyConfig
    from jarvis.operations import Result

# Tests that make Python's own client fail, and where the program is held to the same.
_IN_PYTHON: dict[str, str] = dict.fromkeys(
    (
        "test_a_failed_refresh_is_tried_again_after_a_minute_not_a_period",
        "test_a_failed_refresh_keeps_the_previous_names_and_raises_nothing",
        "test_a_library_that_keeps_failing_is_tried_less_and_less_often",
        "test_a_lost_login_is_logged_as_a_warning_that_names_the_login_command",
        "test_an_expired_login_is_not_retried_every_minute",
        "test_a_refresh_makes_sure_the_login_is_valid_first",
        "test_the_refresh_thread_survives_a_surprise",
    ),
    "test_rustspotify.py and spotify_requests.json",
)


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Skip what only Python can be tested with."""
    for item in items:
        name = item.originalname if isinstance(item, pytest.Function) else item.name
        if (elsewhere := _IN_PYTHON.get(name)) is not None:
            item.add_marker(pytest.mark.skip(reason=f"Python's insides; for Rust: {elsewhere}"))


class _Tokens(TokenStore):
    """A token store that says whose login it holds."""

    def __init__(self, client_id: str, path: Path) -> None:
        super().__init__(client_id, path)
        self.login = client_id, path


class _Api(SpotifyApi):
    """A client that says what it was made with."""

    def __init__(
        self,
        tokens: _Tokens,
        http: httpx.Client,
        *,
        sleep: Callable[[float], None],
        clock: Callable[[], float],
        library_ttl_s: float,
    ) -> None:
        super().__init__(tokens, http, sleep=sleep, clock=clock, library_ttl_s=library_ttl_s)
        self.login, self.http = tokens.login, http


class _Sure(RustSpotifyOps):
    """The program's operations, also when a test calls one by its method."""

    def _run(self, name: str, args: dict[str, Any]) -> Result:
        return next(op for op in self.operations() if op.name == name).run(args)

    @override
    def play(self, args: dict[str, Any]) -> Result:
        return self._run("spotify_play", args)

    @override
    def queue(self, args: dict[str, Any]) -> Result:
        return self._run("spotify_queue", args)

    @override
    def playlists(self, _args: dict[str, Any]) -> Result:
        return self._run("spotify_playlists", {})

    @override
    def _ask(
        self,
        name: str,
        step: str,
        args: dict[str, Any],
        *,
        reads: bool,
        may_save: Callable[[], bool] = lambda: False,
    ) -> dict[str, Any]:
        said = super()._ask(name, step, args, reads=reads, may_save=may_save)
        if said is None:
            pytest.fail(f"the program has no answer to {name}")
        return said


class _Swap:
    """The operations of one test, each with a program of its own."""

    def __init__(self, folder: Path) -> None:
        super().__init__()
        self._folder = folder
        self._count = itertools.count()
        self.relays: list[Relay[Any]] = []

    def ops(
        self,
        api: _Api,
        settings: SpotifyConfig,
        rng: random.Random | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> _Sure:
        folder = self._folder / f"program-{next(self._count)}"
        folder.mkdir()
        world = World(clock, sleep, rng or random.SystemRandom())
        relay = Relay(Handled(api.http), folder, world)
        self.relays.append(relay)
        return _Sure(api, settings, api.login, relay.program, rng=rng, clock=clock, sleep=sleep)


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - every test runs through it
def _rust_spotify(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    folder = tmp_path / "rust"
    folder.mkdir()
    swap = _Swap(folder)
    monkeypatch.setattr(test_spotify_ops, "TokenStore", _Tokens)
    monkeypatch.setattr(test_spotify_ops, "SpotifyApi", _Api)
    monkeypatch.setattr(test_spotify_ops, "SpotifyOps", swap.ops)
    yield
    for relay in swap.relays:
        relay.close()
