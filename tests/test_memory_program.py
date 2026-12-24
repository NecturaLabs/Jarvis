"""The Rust program on long-term memory: what `jarvisctl memory` in Python finds in its file, and
what a crash leaves.

Runs with the test build of the program: `JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/
relayed`. See ADR 0084.
"""

import contextlib
import logging
import os
import signal
import sqlite3
import threading
import time
from typing import TYPE_CHECKING

import log_lines
import pytest
from rust_relay import RELAYED, Nowhere, Relay

from jarvis import logfiles
from jarvis.longterm.store import Memory, MemoryStore, SecretError, StoreError, UnknownError
from jarvis_host.memoryprogram import ProgramStore, answer_by

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from jarvis_host.toolprogram import ToolProgram

pytestmark = pytest.mark.skipif(not RELAYED, reason="needs the program's test build")

FACTS = (
    "The bike of Ann is red.",
    "Ben is allergic to peanuts.",
    "The café on the corner opens at seven.",
    "The key of the shed hangs behind the door.",
)


@pytest.fixture(name="logs")
def _logs(tmp_path: Path) -> Iterator[Path]:
    logger = logging.getLogger()
    before = logger.level
    logger.setLevel(logging.INFO)  # which the program is told
    root = tmp_path / "logs"
    logfiles.install(root, "web", level=logging.INFO, max_bytes=1 << 20, keep_days=7)
    yield root
    logfiles.uninstall()
    logger.setLevel(before)


@pytest.fixture(name="program")
def _program(tmp_path: Path, logs: Path) -> Iterator[ToolProgram]:
    assert logs
    relay = Relay(Nowhere(), tmp_path)
    yield relay.program
    relay.close()


class Store(ProgramStore):
    """The page's store, with the calls that other programs make."""

    def save(self, text: str) -> None:
        """Keep a fact."""
        rest = dict.fromkeys(("topics", "replaces", "revision", "stamp"))
        self._ask("save", changes=True, text=text, separate=True, outside=False, **rest)

    def clear(self) -> int:
        """Forget all of them."""
        return self._ask("clear", changes=True).count

    def recall(self, words: str) -> list[Memory]:
        """Return what bears on `words`."""
        until = answer_by(time.monotonic() + 5)
        return self._ask("recall", words=words, outside=True, until=until).found()


def _path(tmp_path: Path) -> Path:
    return tmp_path / "state" / "memory.sqlite"


def test_a_file_from_before_is_copied_until_something_is_forgotten(
    tmp_path: Path, program: ToolProgram
) -> None:
    here, there = MemoryStore(_path(tmp_path)), Store(_path(tmp_path), program)
    here.save(FACTS[0])
    copy = _path(tmp_path).with_name("memory.sqlite.jarvis-before-first-change")
    there.save(FACTS[1])
    assert [memory.text for memory in MemoryStore(copy).newest()] == [FACTS[0]]
    assert copy.stat().st_mode & 0o777 == 0o600
    here.forget(1)
    assert not copy.exists()


def test_the_folder_may_be_reached_by_a_link(tmp_path: Path, program: ToolProgram) -> None:
    """The user's state may lie on another drive: both use the file there, and its copy goes too."""
    (tmp_path / "drive").mkdir()
    (tmp_path / "state").symlink_to(tmp_path / "drive")
    path = _path(tmp_path).parent / "jarvis" / "memory.sqlite"
    here, there = MemoryStore(path), Store(path, program)
    here.save(FACTS[0])
    there.save(FACTS[1])
    assert there.newest() == here.newest()
    assert len(there.newest()) == 2
    copy = tmp_path / "drive" / "jarvis" / "memory.sqlite.jarvis-before-first-change"
    assert copy.is_file()
    there.forget(1)
    assert not copy.exists()
    assert here.count() == there.clear() == 1


def test_a_change_that_a_crash_cut_off_is_not_made_again(
    tmp_path: Path, program: ToolProgram
) -> None:
    here, there = MemoryStore(_path(tmp_path)), Store(_path(tmp_path), program)
    here.save(FACTS[0])
    assert there.count() == 1
    failed: list[Exception] = []

    def keep() -> None:
        try:
            there.save(FACTS[1])
        except StoreError as exc:
            failed.append(exc)

    with contextlib.closing(sqlite3.connect(_path(tmp_path), isolation_level=None)) as busy:
        busy.execute("BEGIN IMMEDIATE")  # the program waits for this
        work = threading.Thread(target=keep)
        work.start()
        work.join(0.3)
        assert work.is_alive()
        os.kill(program.pid, signal.SIGKILL)
        work.join(10)
        busy.execute("ROLLBACK")
    assert [type(error) for error in failed] == [UnknownError]
    assert there.count() == 1  # and the next call starts another program


def test_no_log_line_or_error_holds_a_word_of_a_memory(
    tmp_path: Path, program: ToolProgram, logs: Path
) -> None:
    there = Store(_path(tmp_path), program)
    there.save(FACTS[0])
    there.recall("What colour is the red bike of Ann?")
    said = []
    for text in ("The bike opens with ghp_abcdefghijklmnopqrstuvwxyz0123.", "bike " * 90):
        with pytest.raises(ValueError, match=r"\w") as caught:
            there.save(text)
        said.append(str(caught.value))
    assert isinstance(caught.value, ValueError)
    assert not isinstance(caught.value, SecretError)
    _path(tmp_path).write_text("bike " * 400, encoding="utf-8")
    with pytest.raises(StoreError) as damaged:
        there.count()
    said.append(str(damaged.value))
    program.close()

    lines = log_lines.read(logs)
    assert sum(line.get("event") == "tools.call.ended" for line in lines) >= 5
    assert not [line for line in [*said, *map(str, lines)] if "bike" in line or "ghp" in line]
