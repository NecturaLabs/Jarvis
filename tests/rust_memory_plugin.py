"""Runs the memory tools' own tests with the Rust program at work (ADR 0084).

`JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/relayed uv run pytest -p rust_memory_plugin
tests/test_longterm_ops.py`. The operations a test builds are the program's, and the store that it
looks into is Python's on the same file. A call the program has no answer for fails the test, where
Jarvis would go on in Python. The number of calls that the program answered is said at the end.
"""

import time
from typing import TYPE_CHECKING, Any, override

import pytest
import test_longterm_ops
from rust_relay import Nowhere, Relay

from jarvis.longterm.store import MAX_ITEMS, MemoryStore
from jarvis_host.rustmemory import RustMemoryOps

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

ANSWERED: list[str] = []


# Tests that count the reads of Python's store. The program's are held by what a request knows of an
# empty store, in every mix of `test_memory_tools_program.py`.
_IN_PYTHON = {
    "test_searches_of_an_empty_store_read_it_once_in_a_request",
    "test_a_search_in_a_new_request_reads_the_store_again",
    "test_searches_of_a_store_with_memories_each_read_it",
}


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Skip what only Python can be tested with."""
    for item in items:
        if item.name in _IN_PYTHON:
            item.add_marker(pytest.mark.skip(reason="counts the reads of Python's store"))


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    """Say how much of it Rust did."""
    terminalreporter.write_line(f"the program answered {len(ANSWERED)} calls")


class Sure(RustMemoryOps):
    """The program's operations, which never go on in Python."""

    @override
    def _call(
        self,
        name: str,
        args: dict[str, Any],
        *,
        stopped: Callable[[], bool] | None = None,
        only_reads: bool = False,
    ) -> dict[str, Any] | None:
        said = super()._call(name, args, stopped=stopped, only_reads=only_reads)
        if not said:
            pytest.fail(f"the program has no answer to {name}")
        ANSWERED.append(name)
        return said


class _Named(MemoryStore):
    """Python's store, which says where it is."""

    def __init__(
        self, path: Path, *, clock: Callable[[], float] = time.time, limit: int = MAX_ITEMS
    ) -> None:
        super().__init__(path, clock=clock, limit=limit)
        self.file, self.most = path, limit


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - every test runs through it
def _rust_memory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    folder = tmp_path / "rust"
    folder.mkdir()
    relay = Relay(Nowhere(), folder)

    def ops(store: _Named, *, web: bool = False, person: str = "", **_zone: object) -> Sure:
        if store.most != MAX_ITEMS:
            pytest.skip("the program's limit is its own: a_full_store_takes_no_more")
        return Sure(store, relay.program, store.file, web=web, person=person)

    monkeypatch.setattr(test_longterm_ops, "MemoryStore", _Named)
    monkeypatch.setattr(test_longterm_ops, "MemoryOps", ops)
    yield
    relay.close()
