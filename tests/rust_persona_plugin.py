"""Runs the tests of `set_persona` and `set_owner_details` with the Rust program (ADR 0084).

`JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/relayed uv run pytest -p rust_persona_plugin
tests/test_persona.py tests/test_owner.py`. A call the program has no answer for fails the test,
where Jarvis would go on in Python. How many it answered is said at the end.
"""

from typing import TYPE_CHECKING, Any, override

import pytest
import test_owner
import test_persona
from rust_relay import Nowhere, Relay

from jarvis_host.rustpersona import RustOwnerDetails, RustPersonaStore

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

ANSWERED: list[str] = []
_IN_PYTHON = {
    "test_two_changes_at_once_are_both_kept",
    "test_a_change_waits_for_another_program_and_gives_up_without_writing",
    "test_a_change_loses_nothing_when_a_reading_fails_for_a_moment",
    "test_a_change_that_the_settings_cannot_take_says_so_and_saves_nothing",
}


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Skip what only Python can be tested with."""
    for item in items:
        if item.name.partition("[")[0] in _IN_PYTHON:
            reason = "sets what only Python has: the program has tests of its own"
            item.add_marker(pytest.mark.skip(reason=reason))


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    """Say how much of it Rust did."""
    terminalreporter.write_line(f"the program answered {len(ANSWERED)} calls")


def _sure(done: dict[str, Any] | None, what: str) -> dict[str, Any]:
    if not done:
        pytest.fail(f"the program has no answer to {what}")
    ANSWERED.append(what)
    return done


class SureStore(RustPersonaStore):
    """The style of the program, which never goes on in Python."""

    @override
    def _ask(self, args: dict[str, Any], words: str) -> dict[str, Any] | None:
        return _sure(super()._ask(args, words), "a style")


class SureDetails(RustOwnerDetails):
    """The details of the program, which never go on in Python."""

    @override
    def _ask(self, args: dict[str, Any]) -> dict[str, Any] | None:
        return _sure(super()._ask(args), "a detail")


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - every test runs through it
def _rust_persona(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    folder = tmp_path / "rust"
    folder.mkdir()
    relay = Relay(Nowhere(), folder)

    def store(path: Path) -> SureStore:
        return SureStore(path, relay.program)

    def details(path: Path, *, person: str = "owner", web: bool = False) -> SureDetails:
        return SureDetails(relay.program, path, person=person, web=web)

    monkeypatch.setattr(test_persona, "PersonaStore", store)
    monkeypatch.setattr(test_owner, "OwnerDetails", details)
    yield
    relay.close()
