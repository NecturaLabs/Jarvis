# SPDX-FileCopyrightText: 2026 Jarvis contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""`run_command` with the Rust program behind it, and without it (ADR 0080).

What the program itself does is held to the tests of Python's own by `rust_coding_plugin.py`.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, override

import pytest

from jarvis.config import CodingShellConfig, FilesConfig
from jarvis.config_tools import ToolsConfig
from jarvis.operations import (
    OperationError,
    OperationRefusedError,
    UncertainOutcomeError,
    request_scope,
)
from jarvis.policy import Origin
from jarvis_host import toolprogram
from jarvis_host.pc import shell
from jarvis_host.pc.coding_shell import CodingShell
from jarvis_host.pc.files import Boundary
from jarvis_host.pc.rustcoding import RustCodingShell, coding_shell
from jarvis_host.pc.rustshell import command_program
from jarvis_host.pc.shell import Ran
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
def project(tmp_path: Path) -> Path:
    made = tmp_path / "me" / "Projects" / "game"
    made.mkdir(parents=True)
    return made


def _made(project: Path, **answers: Answer) -> tuple[RustCodingShell, _Program, list[str]]:
    program = _Program(**answers)
    ran: list[str] = []

    def runner(
        argv: list[str], unit: str, timeout_s: float, keep: int, *, pass_fds: tuple[int, ...] = ()
    ) -> Ran:
        del unit, timeout_s, keep, pass_fds
        ran.append(argv[-1])
        return Ran(0, "by Python\n")

    config = CodingShellConfig(tool_paths=["~/tools"], timeout_s=20)
    made = RustCodingShell(
        config, _boundary(project), program, max_chars=4000, author="Ada", runner=runner
    )
    return made, program, ran


def _boundary(project: Path) -> Boundary:
    home = project.parent.parent
    files = FilesConfig(read_roots=[str(home)], write_roots=[str(project.parent)])
    return Boundary.of(files, home, workspace=False)


def test_the_program_is_given_the_boundary_and_the_limits(project: Path) -> None:
    ops, program, ran = _made(project, run_command={"done": DONE})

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
    assert ran == []


def test_python_does_all_of_it_when_there_is_no_program(project: Path) -> None:
    ops, _, ran = _made(project)

    with request_scope(foreign=False):
        assert ops.folder(str(project)) == project
        assert "by Python" in ops.run({"command": "ls", "folder": str(project)}).text

    assert ran == ["ls"]


@pytest.mark.parametrize("answer", [{}, TimeoutError()], ids=["ended", "hung"])
def test_a_command_the_program_never_answered_is_ended_and_not_run_again(
    project: Path, monkeypatch: pytest.MonkeyPatch, answer: Answer
) -> None:
    units: list[str] = []
    monkeypatch.setattr(shell, "end_scope", units.append)
    ops, program, ran = _made(project, run_command=answer, bind_project=answer)

    assert ops.folder(str(project)) == project  # looking for a folder again changes nothing
    with request_scope(foreign=False), pytest.raises(UncertainOutcomeError, match="not known"):
        ops.run({"command": "rm notes", "folder": str(project)})

    assert ran == []
    assert units == [program.calls[-1][1]["unit"]]


def test_a_refused_folder_keeps_its_kind_and_where_its_words_come_from(project: Path) -> None:
    words = {"text": "~/x is outside", "note": "a note"}
    ops, _, _ = _made(
        project, bind_project={"failed": {"kind": "refused", "names_paths": True, **words}}
    )
    with pytest.raises(OperationRefusedError, match="outside") as refused:
        ops.folder("x")
    assert (refused.value.origin, refused.value.note) == (Origin.FILE, "a note")

    ops, _, _ = _made(project, bind_project={"failed": {"kind": "failed", **words}})
    with pytest.raises(OperationError) as failed:
        ops.folder("x")
    assert not isinstance(failed.value, OperationRefusedError)
    assert failed.value.origin is OperationError("x").origin


@pytest.mark.parametrize(("foreign", "scheduled"), [(True, False), (False, True)])
def test_only_the_owners_own_request_reaches_the_program(
    project: Path, *, foreign: bool, scheduled: bool
) -> None:
    ops, program, ran = _made(project, run_command={"done": DONE})

    refused = pytest.raises(OperationError, match="owner's own request")
    with request_scope(foreign=foreign, scheduled=scheduled), refused:
        ops.run({"command": "ls", "folder": str(project)})

    assert program.calls == []
    assert ran == []


def test_python_is_the_default_and_commands_have_a_program_of_their_own(project: Path) -> None:
    def made(tools: ToolsConfig) -> CodingShell:
        config, boundary = CodingShellConfig(), _boundary(project)
        return coding_shell(tools, config, boundary, max_chars=100, author="Ada")

    on = ToolsConfig(commands="rust")
    assert type(made(ToolsConfig())) is CodingShell
    assert type(made(on)) is RustCodingShell
    # A file or a web call that hangs ends the program that it was given to.
    assert command_program(on) is command_program(on)
    assert command_program(on) is not toolprogram.shared(toolprogram.chosen(on))
