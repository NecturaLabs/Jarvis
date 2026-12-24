"""What the program is asked for the artifact tools, and what is said without its answer (ADR 0085).

What it does is in `test_artifact_tool_cases.py`, `test_artifacts.py` and
`test_artifact_reports.py`.
"""

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, override

import pytest
import rust_reports

from jarvis.config_tools import ToolsConfig
from jarvis.operations import (
    OperationError,
    OperationNudgeError,
    UncertainOutcomeError,
    inert,
    request_scope,
)
from jarvis_host import toolprogram
from jarvis_host.rustartifacts import ArtifactOps, artifact_operations
from jarvis_host.toolprogram import ToolProgram

if TYPE_CHECKING:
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


def _ops(root: Path, answer: Answer) -> tuple[ArtifactOps, _Program]:
    program = _Program(answer)
    return ArtifactOps(root, program, 5000), program


def test_nothing_is_done_without_the_program(tmp_path: Path) -> None:
    ops, _ = _ops(tmp_path, None)
    for asked in (
        lambda: ops.made(NOTE),
        lambda: ops.changed({"path": PAGE, "status": "x"}),
        lambda: ops.listed({"path": PATH}),
        lambda: ops.listed({}),
    ):
        with pytest.raises(OperationError, match="could not be opened"):
            asked()
    for write in (
        lambda: ops.create(NOTE),
        lambda: ops.update({"path": PATH, "content": "x"}),
        lambda: ops.delete({"path": PATH}),
    ):
        with pytest.raises(OperationError) as failed:
            write()
        assert not isinstance(failed.value, UncertainOutcomeError)  # it was never asked
        assert "could not be written" in str(failed.value)
    assert not list(tmp_path.iterdir())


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
    with pytest.raises(OperationError, match="could not be opened"):
        ops.listed({"path": PATH})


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
    ops = ArtifactOps(tmp_path, program, 5000)
    ops.create(ops.made(REPORT))
    later = ArtifactOps(tmp_path, program, 5000)
    shown = later.listed({"path": PAGE})
    program.close()
    with pytest.raises(OperationNudgeError):  # a new one is started, and knows nothing else
        later.changed({"path": PAGE, "status": "x"})
    assert shown.delivered
    assert shown.delivered(inert(shown.text))
    program.close()
    assert later.changed({"path": PAGE, "status": "x"})["built"]


def test_only_a_workspace_has_artifacts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    program = _Program({"done": {"text": "None yet.", "of_files": False}})
    monkeypatch.setattr(toolprogram, "shared", lambda _: program)
    ops = {op.name: op for op in artifact_operations(ToolsConfig(), tmp_path, 5000)}

    with request_scope(foreign=False, words="x"):
        assert ops["artifact_list"].run({}).text == "None yet."

    assert artifact_operations(ToolsConfig(), None, 5000) == []
    assert json.dumps(program.calls[0][1]) == "{}"
