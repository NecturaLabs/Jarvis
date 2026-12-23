"""The Rust program on long-term memory beside Python: one file for both, and what a crash leaves.

Runs with the test build of the program: `JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/
relayed`. `contracts/cases/memory.json` holds the two to the same answers; here they share a file.
See ADR 0084.
"""

import contextlib
import logging
import os
import signal
import sqlite3
import threading
from typing import TYPE_CHECKING, Never

import pytest
from rust_relay import RELAYED, Relay

from jarvis import logfiles, logread
from jarvis.longterm.store import ChangedError, MemoryStore, SecretError, StoreError, UnknownError
from jarvis_host.memoryprogram import ProgramStore

if TYPE_CHECKING:
    import socket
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


class _Nothing:
    """A network that no memory needs."""

    @staticmethod
    def resolve(host: str, port: int) -> list[str]:
        raise OSError(host, port)

    @staticmethod
    def connect(address: str, port: int, name: str, offered: str) -> Never:
        raise OSError(address, port, name, offered)

    @staticmethod
    def answer(connection: Never, stream: socket.socket) -> None:
        raise OSError(connection, stream)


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
    relay = Relay(_Nothing(), tmp_path)
    yield relay.program
    relay.close()


def _path(tmp_path: Path) -> Path:
    return tmp_path / "state" / "memory.sqlite"


def test_both_keep_and_find_the_same_in_one_file(tmp_path: Path, program: ToolProgram) -> None:
    here, there = MemoryStore(_path(tmp_path)), ProgramStore(_path(tmp_path), program)
    for number, fact in enumerate(FACTS):
        store = (here, there)[number % 2]
        assert store.save(fact, topics=("home",)).status == "saved"
    assert program.pid
    assert there.count() == here.count() == len(FACTS)
    assert there.newest() == here.newest()
    for words in ("bikes", "the café", "home", "", "peanut"):
        assert there.search(words) == here.search(words)
    asked = "What colour is the red bike of Ann?"
    assert [memory.text for memory in there.recall(asked)] == [FACTS[0]]
    assert there.recall(asked) == here.recall(asked)

    first = here.get(1)
    assert first is not None
    assert first == there.get(1)
    corrected = there.save("The bike of Ann is blue.", replaces=1, stamp=first.stamp).memory
    assert corrected == here.get(1)
    for store in (here, there):
        with pytest.raises(ChangedError):
            store.forget(1, stamp=first.stamp)
        with pytest.raises(LookupError):
            store.forget(99)
    assert corrected is not None
    assert there.forget(1, stamp=corrected.stamp) == corrected
    assert here.get(1) is None


def test_a_file_from_before_is_copied_until_something_is_forgotten(
    tmp_path: Path, program: ToolProgram
) -> None:
    here, there = MemoryStore(_path(tmp_path)), ProgramStore(_path(tmp_path), program)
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
    here, there = MemoryStore(path), ProgramStore(path, program)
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
    here, there = MemoryStore(_path(tmp_path)), ProgramStore(_path(tmp_path), program)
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
    there = ProgramStore(_path(tmp_path), program)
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

    lines = logread.read(logs)
    assert sum(line.get("event") == "tools.call.ended" for line in lines) >= 5
    assert not [line for line in [*said, *map(str, lines)] if "bike" in line or "ghp" in line]
