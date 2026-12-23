"""The artifact tools with the Rust program behind them, and without it (ADR 0085).

What the program itself does is in `test_artifact_tool_cases.py`, `test_artifacts.py` and
`test_artifact_reports.py`, which run for both sides.
"""

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, override

import pytest
import rust_reports
from rust_reports import MadeReports

from jarvis.config_tools import ToolsConfig
from jarvis.operations import (
    OperationError,
    OperationNudgeError,
    UncertainOutcomeError,
    inert,
    request_scope,
)
from jarvis_host import toolprogram
from jarvis_host.rustartifacts import RustArtifacts, artifact_operations
from jarvis_host.toolprogram import ToolProgram

if TYPE_CHECKING:
    from jarvis.operations import Operation, Result

    type Answer = dict[str, Any] | TimeoutError | None

NOTE: dict[str, Any] = {
    "title": "Tides",
    "category": "notes",
    "kind": "markdown",
    "content": "High at noon.\n",
}
PATH = "artifacts/notes/tides.md"
REPORT = {
    "title": "Tides",
    "category": "notes",
    "kind": "report",
    "sections": [{"name": "Answer", "icon": "summary", "content": "High at noon."}],
}
PAGE = "artifacts/notes/tides.html"


class _Program(ToolProgram):
    """A program that gives one answer to every call, or hangs."""

    def __init__(self, answer: Answer) -> None:
        super().__init__(Path("/nonexistent"))
        self.answer = answer
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    @override
    def call(self, name: str, args: dict[str, Any], **given: Any) -> dict[str, Any] | None:
        self.calls.append((name, args, given["setting"]))
        if isinstance(self.answer, TimeoutError):
            raise self.answer
        return self.answer


def _ops(root: Path, answer: Answer) -> tuple[RustArtifacts, _Program]:
    program = _Program(answer)
    return RustArtifacts(root, MadeReports(), program, 5000), program


def test_python_does_it_when_there_is_no_program(tmp_path: Path) -> None:
    ops, program = _ops(tmp_path, None)
    assert ops.made(NOTE) == NOTE
    assert "Saved" in ops.create(NOTE).text
    assert "High" in ops.listed({"path": PATH}).text
    assert PATH in ops.listed({}).text
    assert "Updated" in ops.update({"path": PATH, "content": "x"}).text
    assert "Deleted" in ops.delete({"path": PATH}).text
    assert ops.create(ops.made(REPORT)).text
    assert ops.changed({"path": PAGE, "status": "x"})["built"]
    assert len(program.calls) == 9


@pytest.mark.parametrize("answer", [{}, TimeoutError()], ids=["ended", "hung"])
def test_a_write_without_an_answer_is_not_made_again(tmp_path: Path, answer: Answer) -> None:
    (tmp_path / PATH).parent.mkdir(parents=True)
    (tmp_path / PATH).write_text("old")
    ops, _ = _ops(tmp_path, answer)
    for write in (
        lambda: ops.create({**NOTE, "title": "New"}),
        lambda: ops.update({"path": PATH, "content": "x"}),
        lambda: ops.delete({"path": PATH}),
    ):
        with pytest.raises(UncertainOutcomeError):
            write()
    assert [path.name for path in (tmp_path / PATH).parent.iterdir()] == ["tides.md"]
    assert ops.listed({"path": PATH}).text == "old"  # what only reads is done again


def test_what_the_model_writes_is_never_what_it_was_shown(tmp_path: Path) -> None:
    ops, program = _ops(tmp_path, {"failed": {"kind": "incomplete", "text": "Show it first."}})
    given = {"path": PAGE, "status": "x", "known": {"version": "a", "parts": [["", 0]]}}
    with pytest.raises(OperationNudgeError, match="Show it first") as refused:
        ops.changed(given)
    assert refused.value.category == "incomplete"
    ((_, _, setting),) = program.calls
    assert "known" not in setting
    assert setting["workspace"] == str(tmp_path)


def test_a_result_that_was_lost_was_not_shown(tmp_path: Path) -> None:
    got = {"text": "ab", "note": "", "version": "v1", "got": [["", 0], ["A", 1]]}
    ops, program = _ops(tmp_path, {"done": {**got, "counts": [["", 1], ["A", 2]]}})
    args = {"path": PAGE}

    def known() -> object:
        """Return what the next call says that the model was shown."""
        ops.listed(args)
        return program.calls[-1][2].get("known")

    shown = ops.listed(args)
    assert shown.delivered
    assert known() is None  # stopped, or the program crashed: nobody said that it arrived
    assert not shown.delivered("a")  # cut off by the limit of the results
    assert known() is None
    assert shown.delivered("ab") is False  # it arrived, but section A has another part
    assert known() == {"version": "v1", "parts": [("", 0), ("A", 1)]}
    program.answer = None
    with pytest.raises(OperationError):  # it is gone, and what was shown of it stays as it was
        ops.listed(args)
    program.answer = {"done": {**got, "version": "v2", "got": [["A", 2]], "counts": [["A", 2]]}}
    newer = ops.listed(args)
    assert newer.delivered
    newer.delivered("ab")
    assert known() == {"version": "v2", "parts": [("A", 2)]}  # nothing of the one before


@pytest.mark.skipif(not rust_reports.PROGRAM, reason="needs the program")
def test_a_program_that_crashed_after_its_result_changes_nothing_of_it(tmp_path: Path) -> None:
    program = ToolProgram(Path(rust_reports.PROGRAM))
    ops = RustArtifacts(tmp_path, rust_reports.reports(), program, 5000)
    ops.create(ops.made(REPORT))
    later = RustArtifacts(tmp_path, rust_reports.reports(), program, 5000)
    shown = later.listed({"path": PAGE})
    program.close()
    with pytest.raises(OperationNudgeError):  # a new one is started, and knows nothing else
        later.changed({"path": PAGE, "status": "x"})
    assert shown.delivered
    assert shown.delivered(inert(shown.text))
    program.close()
    assert later.changed({"path": PAGE, "status": "x"})["built"]


def test_the_setting_chooses_the_side(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    program = _Program({"done": {"text": "From Rust.", "of_files": False}})
    monkeypatch.setattr(toolprogram, "shared", lambda _: program)

    def says(side: str) -> str:
        tools = ToolsConfig.model_validate({"artifacts": side})
        ops: dict[str, Operation] = {
            op.name: op for op in artifact_operations(tools, tmp_path, 5000)
        }
        with request_scope(foreign=False, words="x"):
            listed: Result = ops["artifact_list"].run({})
        return listed.text

    assert says("rust") == "From Rust."
    assert says("python") == "No saved artifacts."
    assert artifact_operations(ToolsConfig(artifacts="rust"), None, 5000) == []
    assert json.dumps(program.calls[0][1]) == "{}"
