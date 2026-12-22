"""The stores of Jarvis Web when their first requests come at once."""

import threading
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

import pytest

from jarvis_host.webchat.artifact_store import ArtifactStore
from jarvis_host.webchat.auth import AuthStore
from jarvis_host.webchat.devices import DeviceStore
from jarvis_host.webchat.site_store import SiteStore
from jarvis_host.webchat.terms import Consent
from jarvis_host.webchat.usage import UsageStore

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

# Without the lock about one round in twelve fails, so this many never all pass.
ROUNDS = 100
OPENS: dict[str, Callable[[Path], object]] = {
    "artifacts": lambda file: ArtifactStore(file).for_profile("p1"),
    "accounts": lambda file: AuthStore(file).is_owner("p1"),
    "computers": lambda file: DeviceStore(file).computers("p1"),
    "sites": lambda file: SiteStore(file).list_for("p1"),
    "terms": lambda file: Consent(file).accepted("p1"),
    "usage": lambda file: UsageStore(file).paused("p1"),
}


@pytest.mark.parametrize("name", OPENS)
def test_a_new_store_takes_its_first_requests_at_once(name: str, tmp_path: Path) -> None:
    for number in range(ROUNDS):
        go = threading.Barrier(8)

        def ask(file: Path, go: threading.Barrier = go) -> object:
            go.wait()
            return OPENS[name](file)

        with ThreadPoolExecutor(8) as pool:
            asked = [pool.submit(ask, tmp_path / f"{number}.sqlite3") for _ in range(8)]
        assert not any(one.result() for one in asked)
