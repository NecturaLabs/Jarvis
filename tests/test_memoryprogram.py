"""Long-term memory with the Rust program at work: what Python makes of each of its answers.

A stand-in takes the program's place here. `tests/test_memory_program.py` asks the real one, where
it is built.
"""

import logging
from typing import TYPE_CHECKING, Any, cast

import pytest

from jarvis import contract, logfiles
from jarvis.longterm.store import (
    ChangedError,
    FullError,
    SecretError,
    StoreError,
    UnknownError,
)
from jarvis_host import memoryprogram
from jarvis_host.memoryprogram import ProgramStore

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from jarvis_host.toolprogram import ToolProgram

ROW = [7, "The bike is red.", ["cycling"], 5.0, 6.0, False, ["2026-01-02"], 2]


class Program:
    """Answers each call as a test says, and keeps what it was asked."""

    def __init__(self, answer: Callable[[], dict[str, Any] | None]) -> None:
        super().__init__()
        self.answer = answer
        self.asked: list[dict[str, Any]] = []
        self.requests: list[object] = []

    def call(
        self,
        name: str,
        args: dict[str, Any],
        *,
        session: str,
        within: float,
    ) -> dict[str, Any] | None:
        assert name == session == "memory"
        assert within > 1  # one that hangs is ended, and with it every download it has
        self.asked.append(args)
        self.requests.append(logfiles.current().get("request"))
        return self.answer()


def _store(path: Path, answer: Callable[[], dict[str, Any] | None]) -> tuple[ProgramStore, Program]:
    program = Program(answer)
    store = ProgramStore(path / "state" / "memory.sqlite", cast("ToolProgram", program))
    return store, program


def _hangs() -> dict[str, Any] | None:
    raise TimeoutError


@pytest.mark.parametrize(
    ("kind", "error"),
    [
        ("secret", SecretError),
        ("text", ValueError),
        ("full", FullError),
        ("missing", LookupError),
        ("changed", ChangedError),
        ("file", StoreError),
    ],
)
def test_what_cannot_be_done_is_told_as_the_store_tells_it(
    tmp_path: Path, kind: str, error: type[Exception]
) -> None:
    store, _program = _store(tmp_path, lambda: {"error": kind, "says": "because"})
    with pytest.raises(error) as caught:
        store.forget(1)
    assert type(caught.value) is error


def test_what_the_page_asks_is_answered(tmp_path: Path) -> None:
    store, program = _store(tmp_path, lambda: {"memories": [ROW, ROW], "count": 3})
    path = {"path": str(tmp_path / "state" / "memory.sqlite"), "language": ""}

    assert [memory.id for memory in store.search("bike", 5, 10)] == [7, 7]
    assert [memory.topics for memory in store.newest()] == [("cycling",)] * 2
    assert store.count() == 3
    program.answer = lambda: {"memory": ROW}
    assert store.forget(7, stamp="s").text == "The bike is red."
    assert program.asked == [
        {"do": "search", "words": "bike", "limit": 5, "offset": 10, **path},
        {"do": "newest", "limit": 8, "offset": 0, **path},
        {"do": "count", **path},
        {"do": "forget", "id": 7, "revision": None, "stamp": "s", **path},
    ]


def test_nothing_is_done_when_the_program_does_not_take_a_call(tmp_path: Path) -> None:
    store, _program = _store(tmp_path, lambda: None)
    for do in (store.count, store.newest, lambda: store.forget(1)):
        with pytest.raises(StoreError) as caught:
            do()
        assert type(caught.value) is StoreError  # it is known that nothing was changed


@pytest.mark.parametrize("answer", [dict, _hangs, lambda: {"count": "x"}], ids=str)
def test_what_became_of_a_change_without_an_answer_is_not_known(
    tmp_path: Path, answer: Callable[[], dict[str, Any]]
) -> None:
    store, program = _store(tmp_path, answer)
    with pytest.raises(UnknownError):
        store.forget(1)
    assert len(program.asked) == 1  # it is not sent again
    with pytest.raises(StoreError) as caught:
        store.count()
    assert not isinstance(caught.value, UnknownError)  # nothing was to be changed


def test_an_answer_that_cannot_be_read_says_no_word_of_a_memory(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store, _program = _store(tmp_path, lambda: {"memories": [["The bike is red."]]})
    with caplog.at_level(logging.DEBUG), pytest.raises(StoreError) as caught:
        store.newest()
    assert "cannot be read" in caplog.text
    assert "bike" not in caplog.text + str(caught.value)


def test_a_recall_is_given_at_most_a_quarter_of_a_second() -> None:
    assert pytest.approx(250) == memoryprogram.RECALL_S * 1000
    assert contract.MEMORY_TOOLS["recall_s"] == memoryprogram.RECALL_S  # the program's own limit
