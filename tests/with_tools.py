"""`jarvis-tools` at work for whatever a test builds, in place of the one the settings name.

It needs the test build: `JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/relayed`.
Without it such a test is skipped.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from rust_relay import RELAYED, Nowhere, Relay

from jarvis_host import toolprogram

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture
def with_tools(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """Have every tool go to one test build, which reaches no network."""
    if not RELAYED:
        pytest.skip("needs the program's test build")
    relay = Relay(Nowhere(), tmp_path_factory.mktemp("tools"))
    monkeypatch.setattr(toolprogram, "shared", lambda _path, _use="": relay.program)
    yield
    relay.close()
