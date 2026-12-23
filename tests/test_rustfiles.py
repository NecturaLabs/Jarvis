# SPDX-FileCopyrightText: 2026 Jarvis contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""The file operations with the Rust program behind them, and without it (ADR 0080).

What the program itself does is held to the tests of Python's own by `rust_pc_plugin.py`.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, override

import pytest

from jarvis.config import FilesConfig
from jarvis.config_tools import ToolsConfig
from jarvis.operations import OperationError, UncertainOutcomeError
from jarvis.policy import Origin
from jarvis_host.pc.boundary import Boundary, FileBoundaryError
from jarvis_host.pc.files import FileOps, PassageError
from jarvis_host.pc.rustfiles import RustFiles, file_ops
from jarvis_host.toolprogram import ToolProgram

if TYPE_CHECKING:
    from collections.abc import Callable

    type Answer = dict[str, Any] | TimeoutError | None
    type Make = Callable[[Answer], tuple[RustFiles, _Program]]

DONE = {"text": "t", "note": "n", "spoken": "s", "prose": "p", "report": "/r", "truncated": True}
ENTRY = {"path": "/r", "source": "read_file", "namespace": "/w", "spelling": "r"}


class _Program(ToolProgram):
    """A program that gives one answer, or hangs."""

    def __init__(self, answer: dict[str, Any] | TimeoutError | None) -> None:
        super().__init__(Path("/nonexistent"))
        self.answer = answer
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any] | None]] = []

    @override
    def call(self, name: str, args: dict[str, Any], **given: Any) -> dict[str, Any] | None:
        self.calls.append((name, args, given["setting"]))
        if isinstance(self.answer, TimeoutError):
            raise self.answer
        return self.answer


@pytest.fixture
def files(tmp_path: Path) -> Make:
    (tmp_path / "a.md").write_text("mine\n", encoding="utf-8")
    config = FilesConfig(read_roots=[str(tmp_path)], write_roots=[str(tmp_path)])
    boundary = Boundary.of(config, tmp_path, workspace=False)

    def make(answer: dict[str, Any] | TimeoutError | None) -> tuple[RustFiles, _Program]:
        program = _Program(answer)
        return RustFiles(boundary, program, max_chars=4000, part_chars=1000), program

    return make


def test_what_the_program_read_is_text_that_others_wrote(files: Make, tmp_path: Path) -> None:
    ops, program = files({"done": {**DONE, "entries": [ENTRY]}})

    found = ops.read_file({"path": "~/a.md"})

    assert (found.text, found.note, found.prose, found.truncated) == ("t", "n", "p", True)
    assert found.origin is Origin.FILE
    assert found.file_report == "/r"
    assert [tuple(entry) for entry in found.entries] == [("/r", "", "read_file", "/w", "r")]
    ((name, args, setting),) = program.calls
    assert (name, args) == ("read_file", {"path": "~/a.md"})
    assert setting is not None
    assert setting["boundary"]["home"] == str(tmp_path)


@pytest.mark.parametrize("answer", [None, {}, TimeoutError()], ids=["none", "ended", "hung"])
def test_python_reads_when_the_program_did_not(files: Make, answer: Answer) -> None:
    ops, _ = files(answer)

    assert "mine" in ops.read_file({"path": "~/a.md"}).text
    assert "a.md" in ops.list_dir({"path": "~"}).text
    assert "mine" in ops.search_files({"path": "~", "pattern": "mine"}).text
    assert ops.bind_write({"path": "~/b.md", "content": "x"})["new_folders"] == 0


def test_python_writes_when_there_is_no_program(files: Make, tmp_path: Path) -> None:
    ops, _ = files(None)

    ops.write_file(ops.bind_write({"path": "~/b.md", "content": "x"}))

    assert (tmp_path / "b.md").read_text(encoding="utf-8") == "x\n"


@pytest.mark.parametrize("answer", [{}, TimeoutError()], ids=["ended", "hung"])
def test_a_write_the_program_never_answered_is_not_done_again(
    files: Make, tmp_path: Path, answer: Answer
) -> None:
    ops, program = files(answer)
    bound = ops.bind_write({"path": "~/b.md", "content": "x"})

    with pytest.raises(UncertainOutcomeError, match="may or may not have been done"):
        ops.write_file(bound)

    assert not (tmp_path / "b.md").exists()
    assert [name for name, *_ in program.calls] == ["bind_file", "write_file"]


@pytest.mark.parametrize(
    ("kind", "error"),
    [("failed", OperationError), ("refused", FileBoundaryError), ("passage", PassageError)],
)
def test_a_refusal_is_an_answer_and_python_does_not_try(
    files: Make, kind: str, error: type[OperationError]
) -> None:
    ops, _ = files({"failed": {"kind": kind, "text": "no", "note": "but"}})

    for run in (ops.read_file, ops.list_dir, ops.search_files, ops.bind_write, ops.write_file):
        with pytest.raises(error, match=r"^no$") as refused:
            run({"path": "~/a.md", "pattern": "mine", "content": "x"})
        assert refused.value.note == "but"


def test_the_program_is_the_default(tmp_path: Path) -> None:
    config = FilesConfig(read_roots=[str(tmp_path)])
    boundary = Boundary.of(config, tmp_path, workspace=False)

    made = file_ops(ToolsConfig(pc="python"), boundary, max_chars=4000, part_chars=1000)
    assert type(made) is FileOps
    made = file_ops(ToolsConfig(), boundary, max_chars=4000, part_chars=1000)
    assert type(made) is RustFiles
