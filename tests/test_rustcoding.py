# SPDX-FileCopyrightText: 2026 Jarvis contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""`run_command` with the Rust program behind it, and without it (ADR 0080).

What the program itself does is tested in `test_pc_coding_shell.py` and `host-rs/tools-pc`.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, override

import pytest

from jarvis.config import CodingShellConfig, FilesConfig
from jarvis.config_tools import ToolsConfig
from jarvis.operations import (
    OperationError,
    OperationRefusedError,
    OperationStoppedError,
    UncertainOutcomeError,
    request_scope,
)
from jarvis.policy import Origin
from jarvis_host import toolprogram
from jarvis_host.pc import shell
from jarvis_host.pc.coding_shell import CodingShell, coding_shell
from jarvis_host.pc.files import Boundary
from jarvis_host.pc.shell import command_program
from jarvis_host.toolprogram import ToolProgram

if TYPE_CHECKING:
    type Answer = dict[str, Any] | TimeoutError | None

DONE = {"text": "Failed: x.\nout", "spoken": "Aloud.", "ok": False, "acted": False}


class _Program(ToolProgram):
    """A program that gives one answer to each tool, or hangs."""

    def __init__(self, **answers: Answer) -> None:
        super().__init__(Path("/nonexistent"))
        self.answers = answers
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    @override
    def call(self, name: str, args: dict[str, Any], **given: Any) -> dict[str, Any] | None:
        self.calls.append((name, args, given))
        answer = self.answers.get(name)
        if isinstance(answer, TimeoutError):
            raise answer
        return answer


@pytest.fixture
def ended(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Return the scopes that Python ends itself, none of them real."""
    units: list[str] = []
    monkeypatch.setattr(shell, "end_scope", units.append)
    return units


@pytest.fixture
def project(tmp_path: Path) -> Path:
    made = tmp_path / "me" / "Projects" / "game"
    made.mkdir(parents=True)
    return made


def _made(project: Path, **answers: Answer) -> tuple[CodingShell, _Program]:
    program = _Program(**answers)
    config = CodingShellConfig(tool_paths=["~/tools"], timeout_s=20)
    made = CodingShell(config, _boundary(project), program, max_chars=4000, author="Ada")
    return made, program


def _boundary(project: Path) -> Boundary:
    home = project.parent.parent
    files = FilesConfig(read_roots=[str(home)], write_roots=[str(project.parent)])
    return Boundary.of(files, home, workspace=False)


def test_the_program_is_given_the_boundary_and_the_limits(project: Path) -> None:
    ops, program = _made(project, run_command={"done": DONE})

    with request_scope(foreign=False):
        result = ops.run({"command": "ls", "folder": str(project)})

    assert (result.text, result.spoken, result.ok) == ("Failed: x.\nout", "Aloud.", False)
    assert result.origin is Origin.SHELL
    assert not result.acted
    ((name, args, given),) = program.calls
    assert name == "run_command"
    assert (args["command"], args["folder"]) == ("ls", str(project))
    assert args["unit"].startswith("jarvis-coding-")
    setting = given["setting"]
    assert setting["boundary"]["write_roots"] == [str(project.parent)]
    assert setting["tools"] == [str(Path("~/tools").expanduser())]
    assert (setting["author"], setting["timeout_s"], setting["room"]) == ("Ada", 20.0, 4000)


def test_looking_up_the_folder_ends_with_the_request(project: Path) -> None:
    ops, program = _made(project, bind_project={"done": str(project)})

    with request_scope(foreign=False, cancelled=lambda: True) as request:
        ops.folder(str(project))
    ops.stop({"id": "abc"})

    looked, stopped = (given for _, _, given in program.calls)
    assert (looked["stopped"], looked["only_reads"]) == (request.cancelled, True)
    assert (stopped["stopped"], stopped["only_reads"]) == (None, False)


@pytest.mark.parametrize("answer", [None, {}, TimeoutError()], ids=["none", "ended", "hung"])
def test_without_an_answer_no_folder_is_bound(project: Path, answer: Answer) -> None:
    ops, _ = _made(project, bind_project=answer)

    with request_scope(foreign=False), pytest.raises(OperationError, match="could not be started"):
        ops.folder(str(project))


def test_without_a_program_nothing_runs(project: Path, ended: list[str]) -> None:
    ops, _ = _made(project)

    with request_scope(foreign=False), pytest.raises(OperationError, match="could not be started"):
        ops.run({"command": "ls", "folder": str(project)})

    assert ended == []


@pytest.mark.parametrize("answer", [{}, TimeoutError()], ids=["ended", "hung"])
def test_a_command_the_program_never_answered_is_ended_and_not_run_again(
    project: Path, ended: list[str], answer: Answer
) -> None:
    ops, program = _made(project, run_command=answer)

    with request_scope(foreign=False), pytest.raises(UncertainOutcomeError, match="not known"):
        ops.run({"command": "rm notes", "folder": str(project)})

    assert ended == [program.calls[-1][1]["unit"]]


def test_a_refused_folder_keeps_its_kind_and_where_its_words_come_from(project: Path) -> None:
    words = {"text": "~/x is outside", "note": "a note"}
    ops, _ = _made(
        project, bind_project={"failed": {"kind": "refused", "names_paths": True, **words}}
    )
    with pytest.raises(OperationRefusedError, match="outside") as refused:
        ops.folder("x")
    assert (refused.value.origin, refused.value.note) == (Origin.FILE, "a note")

    ops, _ = _made(project, bind_project={"failed": {"kind": "failed", **words}})
    with pytest.raises(OperationError) as failed:
        ops.folder("x")
    assert not isinstance(failed.value, OperationRefusedError)
    assert failed.value.origin is OperationError("x").origin


STARTED: Final = {"done": {"text": "Started.", "spoken": "", "ok": True, "acted": True}}


def _started(ops: CodingShell, program: _Program, project: Path) -> str:
    with request_scope(foreign=False):
        asked = {"command": "serve it", "folder": str(project), "background": True}
        assert ops.run(asked).text == "Started."
    return str(program.calls[-1][1]["id"])


def test_a_command_in_the_background_is_the_programs_and_stopped_by_it(project: Path) -> None:
    stopped = {"done": {"text": "Stopped.", "spoken": "", "ok": True, "acted": True}}
    ops, program = _made(project, start_command=STARTED, stop_command=stopped)

    job = _started(ops, program, project)
    assert ops.stop({"id": job}).text == "Stopped."

    (_, start, given), (_, stop, _) = program.calls
    assert start["whose"]
    assert start["whose"] == stop["whose"]
    assert (stop["id"], given["setting"]["max_background"]) == (job, 3)


def _ending(*, ok: bool, acted: bool) -> dict[str, Any]:
    return {"done": {"text": "x", "spoken": "", "ok": ok, "acted": acted}}


@pytest.mark.parametrize(
    ("answer", "gone", "raised"),
    [
        (_ending(ok=True, acted=True), True, OperationStoppedError),
        (_ending(ok=False, acted=False), True, OperationStoppedError),  # it had ended by itself
        (_ending(ok=False, acted=True), True, UncertainOutcomeError),
        ({}, True, OperationStoppedError),
        ({}, False, UncertainOutcomeError),
    ],
    ids=["ended", "over before", "left", "program gone", "program gone, left"],
)
def test_a_stop_that_the_program_did_not_hear_in_time_ends_the_command(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    answer: Answer,
    raised: type[Exception],
    *,
    gone: bool,
) -> None:
    # It answers that the command runs, in the moment before it is told of the stop.
    ops, program = _made(project, start_command=STARTED, stop_command=answer)
    ended: list[str] = []
    monkeypatch.setattr(shell, "end_scope", lambda unit: ended.append(unit) or gone)
    asked = {"command": "serve it", "folder": str(project), "background": True}

    with request_scope(foreign=False, cancelled=lambda: True), pytest.raises(raised):
        ops.run(asked)

    (_, start, _), (name, stop, _) = program.calls
    assert name == "stop_command"
    assert (stop["id"], stop["whose"]) == (start["id"], start["whose"])
    assert ended == ([] if answer else [start["unit"]])
    ops.reset()
    assert len(program.calls) == 2  # nothing is kept of it


@pytest.mark.parametrize(
    "answer", [{"unknown": True}, {}, None, TimeoutError()], ids=["new", "ended", "none", "hung"]
)
def test_a_command_whose_program_ended_is_never_said_to_run(
    project: Path, ended: list[str], answer: Answer
) -> None:
    # The program that kept it is gone, and the one asked now has never heard of it.
    ops, program = _made(project, start_command=STARTED, stop_command=answer)
    job = _started(ops, program, project)

    said = ops.stop({"id": job})

    assert not said.ok
    assert f"background command {job} (serve it) no longer runs" in said.text
    assert "ended when the program that kept it ended" in said.text
    assert ended == [program.calls[0][1]["unit"]]  # were it only stuck, nothing would be left
    again = ops.stop({"id": job})
    assert "running: none" in again.text


def test_clearing_the_conversation_ends_what_the_program_keeps(
    project: Path, ended: list[str]
) -> None:
    ops, program = _made(project, start_command=STARTED, stop_commands={"done": True})
    _started(ops, program, project)
    ops.reset()
    ops.reset()
    assert [name for name, *_ in program.calls] == ["start_command", "stop_commands"]
    assert ended == []

    ops, program = _made(project, start_command=STARTED, stop_commands={})
    _started(ops, program, project)
    ops.reset()
    assert ended == [program.calls[0][1]["unit"]]


@pytest.mark.parametrize(("foreign", "scheduled"), [(True, False), (False, True)])
def test_only_the_owners_own_request_reaches_the_program(
    project: Path, *, foreign: bool, scheduled: bool
) -> None:
    ops, program = _made(project, run_command={"done": DONE})

    refused = pytest.raises(OperationError, match="owner's own request")
    with request_scope(foreign=foreign, scheduled=scheduled), refused:
        ops.run({"command": "ls", "folder": str(project)})

    assert program.calls == []


def test_commands_have_a_program_of_their_own(project: Path) -> None:
    def made(tools: ToolsConfig) -> CodingShell:
        config, boundary = CodingShellConfig(), _boundary(project)
        return coding_shell(tools, config, boundary, max_chars=100, author="Ada")

    on = ToolsConfig()
    assert type(made(on)) is CodingShell
    # A file or a web call that hangs ends the program that it was given to.
    assert command_program(on) is command_program(on)
    assert command_program(on) is not toolprogram.shared(toolprogram.chosen(on))
