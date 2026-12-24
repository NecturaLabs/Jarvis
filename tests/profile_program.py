"""`switch_profile` by the program, for tests of who may switch the profile."""

import os
from typing import TYPE_CHECKING, Never

import pytest
from rust_relay import RELAYED, Nowhere, Relay

from jarvis import paths
from jarvis_host import switching

if TYPE_CHECKING:
    from collections.abc import Iterator

    from jarvis.config import ToolsConfig
    from jarvis_host.toolprogram import ToolProgram


@pytest.fixture
def profile_program(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch, hermetic: list[str]
) -> Iterator[None]:
    """Have `switch_profile` done by the test build of `jarvis-tools`; skip without one."""
    del hermetic  # it chooses the folders first
    if not RELAYED:
        assert not os.environ.get("JARVIS_TOOLS_PROGRAM"), "JARVIS_TOOLS_RELAYED is missing"
        pytest.skip("needs the test build of jarvis-tools")
    paths.select_app(paths.HOST_APP)  # the only folders the program has
    relays: list[Relay[Never]] = []

    def program(_tools: ToolsConfig) -> ToolProgram:
        # Begun at the first call: it is told the folders of the test as it starts.
        if not relays:
            relays.append(Relay(Nowhere(), tmp_path_factory.mktemp("relay")))
        return relays[0].program

    monkeypatch.setattr(switching, "_program", program)
    yield
    for relay in relays:
        relay.close()
