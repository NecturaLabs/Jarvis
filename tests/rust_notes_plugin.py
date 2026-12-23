"""Runs the notes tool's own tests with the Rust program at work (ADR 0084).

`JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/relayed uv run pytest -p rust_notes_plugin
tests/test_notes.py`. A call the program has no answer for fails the test, where Jarvis would go on
in Python. How many it answered is said at the end.
"""

from typing import TYPE_CHECKING, Any, override

import pytest
import test_notes
from rust_relay import Nowhere, Relay

from jarvis_host.rustnotes import RustNotesStore

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

ANSWERED: list[str] = []
_IN_PYTHON = {
    "test_a_change_waits_for_the_other_process_and_gives_up_without_writing": "wait",
    "test_a_change_loses_no_note_when_a_reading_fails_for_a_moment": "reading",
}


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Skip what only Python can be tested with."""
    for item in items:
        if what := _IN_PYTHON.get(item.name.partition("[")[0]):
            reason = f"sets Python's own {what}: the program has tests of its own for that"
            item.add_marker(pytest.mark.skip(reason=reason))


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    """Say how much of it Rust did."""
    terminalreporter.write_line(f"the program answered {len(ANSWERED)} calls")


class Sure(RustNotesStore):
    """The notes of the program, which never go on in Python."""

    @override
    def _ask(self, step: str, args: dict[str, Any]) -> dict[str, Any] | None:
        done = super()._ask(step, args)
        if not done:
            pytest.fail(f"the program has no answer to {step}")
        ANSWERED.append(step)
        return done


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - every test runs through it
def _rust_notes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    folder = tmp_path / "rust"
    folder.mkdir()
    relay = Relay(Nowhere(), folder)
    monkeypatch.setattr(test_notes, "NotesStore", lambda path: Sure(path, relay.program))
    yield
    relay.close()
