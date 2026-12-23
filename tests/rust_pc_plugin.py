"""Runs the tests of the file operations with the Rust program at work (ADR 0080).

`JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/relayed uv run pytest -p rust_pc_plugin
tests/test_pc_files.py tests/test_workspace.py`. The program works on the files a test makes. A call
that it has no answer for fails the test, where Jarvis would go on in Python: only pictures are
Python's.
"""

import itertools
import socket
from typing import TYPE_CHECKING, Any, override

import pytest
import test_pc_files
import test_workspace
from rust_relay import Relay

from jarvis_host.pc.files import MAX_CONTENT
from jarvis_host.pc.rustfiles import RustFiles

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from jarvis_host.pc.boundary import Boundary

# Tests that reach into Python's own parts, and where the program is held to the same.
_IN_PYTHON: dict[str, tuple[str, ...]] = {
    "tools-pc/src/files.rs": (
        "test_a_folder_too_big_to_read_whole_is_listed_from_what_was_read",
        "test_a_folder_swapped_for_a_link_after_the_check_is_not_read_through",
        "test_a_folder_swapped_for_a_link_after_the_check_is_not_listed",
        "test_a_folder_that_cannot_be_entered_is_said_as_such_not_as_a_change",
    ),
    "tools-pc/src/write.rs": (
        "test_a_folder_swapped_for_a_link_after_the_check_is_not_written_through",
        "test_the_replacement_is_private_until_it_has_the_old_mode",
        "test_a_replace_that_fails_partway_keeps_the_old_file_and_leaves_no_temp_file",
        "test_append_refuses_utf16_beyond_validation_limit",
        "test_replacement_rechecks_after_filling_temporary_file",
        "test_a_workspace_made_writable_between_judging_and_opening_is_refused",
        "test_a_workspace_swapped_for_another_folder_between_judging_and_opening_is_refused",
    ),
    "tools-pc/src/search.rs": (
        "test_a_folder_swapped_for_a_link_during_the_search_is_not_followed",
        "test_a_file_swapped_for_a_link_during_the_search_is_not_followed",
        "test_a_search_stops_after_the_most_files_it_looks_at",
        "test_a_search_stops_at_its_time_limit",
        "test_a_slow_regular_expression_is_stopped_at_the_time_limit",
        "test_a_file_too_big_to_search_is_passed_over_and_said",
        "test_a_search_stops_after_the_most_bytes_it_reads",
    ),
}


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Skip what only Python can be tested with."""
    for item in items:
        name = item.originalname if isinstance(item, pytest.Function) else item.name
        for elsewhere, tests in _IN_PYTHON.items():
            if name in tests:
                item.add_marker(pytest.mark.skip(reason=f"Python's insides; for Rust: {elsewhere}"))


class _Nowhere:
    """No network: the file operations ask for none."""

    @staticmethod
    def resolve(host: str, port: int) -> list[str]:
        """Find nothing.

        Raises:
            socket.gaierror: always.
        """
        raise socket.gaierror(host, port)

    @staticmethod
    def connect(address: str, port: int, name: str, offered: str) -> None:
        """Refuse every connection.

        Raises:
            ConnectionRefusedError: always.
        """
        raise ConnectionRefusedError(address, port, name, offered)

    @staticmethod
    def answer(connection: None, stream: socket.socket) -> None:
        """Say nothing."""


class _Files(RustFiles):
    """The program's file operations. Python does none but show a picture."""

    @override
    def _ask[T](
        self,
        name: str,
        args: dict[str, Any],
        made: Callable[[dict[str, Any]], T],
        *,
        writes: bool = False,
    ) -> T | None:
        done = super()._ask(name, args, made, writes=writes)
        if done is None and not (name == "read_file" and self._is_picture(args)):
            pytest.fail(f"the program gave no answer to {name} {args}")
        return done

    def _is_picture(self, args: dict[str, Any]) -> bool:
        path = self._boundary.readable(str(args["path"]))
        return path.suffix.lower() in {".png", ".gif"} or path.read_bytes()[:2] in {b"\x89P", b"BM"}


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - every test runs through it
def _rust_files(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    made: list[Relay[None]] = []
    folder = tmp_path_factory.mktemp("rust")
    count = itertools.count()

    def files(boundary: Boundary, *, max_chars: int, part_chars: int = MAX_CONTENT) -> _Files:
        """Return `FileOps(...)` with the program behind it."""
        if not made:
            within: Path = folder / f"program-{next(count)}"
            within.mkdir()
            made.append(Relay(_Nowhere(), within))
        return _Files(boundary, made[0].program, max_chars=max_chars, part_chars=part_chars)

    monkeypatch.setattr(test_pc_files, "FileOps", files)
    monkeypatch.setattr(test_workspace, "FileOps", files)
    yield
    for relay in made:
        relay.close()
