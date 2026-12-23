"""Runs the tests of `switch_profile` with the Rust program behind them.

`JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/relayed uv run pytest
-p rust_switching_plugin tests/test_sandbox.py tests/test_sandbox_steering.py`. A call the program
has no answer for fails the test, where Jarvis would go on in Python. The number of calls it
answered is said at the end.
"""

from typing import TYPE_CHECKING, Never

import pytest
from rust_relay import Nowhere, Relay

from jarvis import paths
from jarvis.config import ToolsConfig
from jarvis_host import rustswitching

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from jarvis.operations import Result

ANSWERED: list[str] = []
_OF_THE_CLIENT = {
    "test_live_uses_the_folders_it_always_used",
    "test_the_sandbox_has_a_config_folder_and_a_state_folder_of_its_own",
}


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Skip what is about the folders of the terminal client, which the program does not have."""
    for item in items:
        if item.name in _OF_THE_CLIENT:
            item.add_marker(pytest.mark.skip(reason="the client's own folders"))


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    """Say how much of it Rust did."""
    terminalreporter.write_line(f"the program answered {len(ANSWERED)} calls")


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - every test runs through it
def _rust_switching(
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    hermetic: list[str],
) -> Iterator[None]:
    del hermetic  # it chooses the folders first
    paths.select_app(paths.HOST_APP)  # the only ones the program has
    relays: list[Relay[Never]] = []

    def switch(_tools: ToolsConfig | None, to: str) -> Result | None:
        # Each test has folders of its own, which the program is told as it starts.
        folder: Path = tmp_path_factory.mktemp("relay")
        relay = relays[0] if relays else Relay[Never](Nowhere(), folder)
        relays[:] = [relay]
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(rustswitching, "_program", lambda _settings: relay.program)
            ANSWERED.append(to)
            done = in_rust(ToolsConfig(switching="rust"), to)
        if done is None:
            pytest.fail("the program has no answer to switch_profile")
        return done

    in_rust = rustswitching.switch_profile
    monkeypatch.setattr(rustswitching, "switch_profile", switch)
    yield
    for relay in relays:
        relay.close()
