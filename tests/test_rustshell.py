# SPDX-FileCopyrightText: 2026 Jarvis contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""`pc_shell` with the Rust program behind it, and without it (ADR 0080).

What the program itself does is held to the tests of Python's own by `rust_commands_plugin.py`.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast, override

import pytest

from jarvis.config import ShellConfig
from jarvis.config_tools import ToolsConfig
from jarvis.operations import (
    OperationError,
    OperationStoppedError,
    UncertainOutcomeError,
    request_scope,
)
from jarvis.policy import Origin
from jarvis_host.pc import shell
from jarvis_host.pc.rustshell import RustShell, shell_ops
from jarvis_host.pc.shell import Ran, ShellOps
from jarvis_host.toolprogram import ToolProgram

if TYPE_CHECKING:
    type Answer = dict[str, Any] | list[str] | str | TimeoutError | None  # the last may be wrong

ON = ShellConfig(enabled=True, timeout_s=20, memory_max_mib=512, cpu_percent=150, tasks_max=64)
HOME = Path("/home/me")


class _Program(ToolProgram):
    """A program that gives one answer, or hangs."""

    def __init__(self, answer: Answer) -> None:
        super().__init__(Path("/nonexistent"))
        self.answer = answer
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    @override
    def call(self, name: str, args: dict[str, Any], **given: Any) -> dict[str, Any] | None:
        self.calls.append((name, args, given))
        if isinstance(self.answer, TimeoutError):
            raise self.answer
        return cast("dict[str, Any] | None", self.answer)


@pytest.fixture
def ended(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Return the scopes that Python ends itself, none of them real."""
    units: list[str] = []

    def end(unit: str) -> bool:
        units.append(unit)
        return True

    monkeypatch.setattr(shell, "end_scope", end)
    return units


def _made(answer: Answer) -> tuple[RustShell, _Program, list[str]]:
    program = _Program(answer)
    ran: list[str] = []

    def runner(argv: list[str], unit: str, timeout_s: float, keep: int) -> Ran:
        del unit, timeout_s, keep
        ran.append(argv[-1])
        return Ran(0, "by Python\n")

    ops = RustShell(ON, HOME, program, max_chars=4000, runner=runner)
    return ops, program, ran


def test_the_program_is_given_the_limits_and_its_answer_is_a_programs_words() -> None:
    done = {"text": "Failed: x.\nout", "spoken": "Aloud.", "ok": False, "acted": True}
    ops, program, ran = _made({"done": done})

    with request_scope(foreign=False):
        result = ops.run({"command": "ls", "start": str(HOME)})

    assert (result.text, result.spoken, result.ok) == ("Failed: x.\nout", "Aloud.", False)
    assert result.origin is Origin.SHELL
    assert result.acted
    ((name, args, given),) = program.calls
    assert name == "pc_shell"
    assert (args["command"], args["start"]) == ("ls", str(HOME))
    assert args["unit"].startswith("jarvis-shell-")
    left = args["until"] - time.clock_gettime(time.CLOCK_BOOTTIME)
    assert 0 < left < given["within"] - ON.timeout_s - 2 * shell.STOP_WAIT_S
    assert given["setting"] == {
        "home": str(HOME),
        "workspace": None,
        "room": 4000,
        "timeout_s": 20.0,
        "memory_max_mib": 512,
        "cpu_percent": 150,
        "tasks_max": 64,
    }
    assert given["within"] > ON.timeout_s + 3 * shell.STOP_WAIT_S
    assert ran == []


def test_python_runs_the_command_when_there_is_no_program(ended: list[str]) -> None:
    ops, _, ran = _made(None)

    with request_scope(foreign=False):
        assert "by Python" in ops.run({"command": "ls"}).text

    assert ran == ["ls"]
    assert ended == []


@pytest.mark.parametrize(
    "answer",
    [
        {},
        TimeoutError(),
        {"done": {}},
        {"done": {"text": "", "spoken": "", "ok": "yes", "acted": True}},
        {"done": "Exit status 0."},
        {"failed": {"kind": "failed"}},
        {"failed": None},
        {"stopped": "no"},
        {"x": 1},
        "Exit status 0.",
        ["done"],
    ],
    ids=str,
)
def test_a_command_the_program_never_answered_is_ended_and_not_run_again(
    ended: list[str], answer: Answer
) -> None:
    ops, program, ran = _made(answer)

    with request_scope(foreign=False), pytest.raises(UncertainOutcomeError, match="not known"):
        ops.run({"command": "rm notes"})

    assert ran == []
    assert ended == [program.calls[0][1]["unit"]]


def test_a_refusal_is_an_answer_and_python_does_not_try(ended: list[str]) -> None:
    ops, _, ran = _made({"failed": {"kind": "failed", "text": "no", "note": ""}})

    with request_scope(foreign=False), pytest.raises(OperationError, match=r"^no$"):
        ops.run({"command": "ls"})

    ops, program, _ = _made({"stopped": True, "ended": True})
    stopped = pytest.raises(OperationStoppedError, match="stopped with the request")
    with request_scope(foreign=False, cancelled=lambda: True), stopped:
        ops.run({"command": "ls"})
    assert program.calls[0][2]["stopped"]()
    ops, _, _ = _made({"stopped": True, "ended": False})
    uncertain = pytest.raises(UncertainOutcomeError, match="may still be running")
    with request_scope(foreign=False, cancelled=lambda: True), uncertain:
        ops.run({"command": "ls"})
    assert ran == ended == []


@pytest.mark.parametrize(("foreign", "scheduled"), [(True, False), (False, True)])
def test_only_the_owners_own_request_reaches_the_program(*, foreign: bool, scheduled: bool) -> None:
    ops, program, ran = _made({"done": {"text": "", "spoken": "", "ok": True, "acted": True}})

    refused = pytest.raises(OperationError, match="owner's own request")
    with request_scope(foreign=foreign, scheduled=scheduled), refused:
        ops.run({"command": "ls"})

    assert program.calls == []
    assert ran == []


def test_the_program_is_the_default() -> None:
    assert type(shell_ops(ToolsConfig(commands="python"), ON, HOME, max_chars=100)) is ShellOps
    made = shell_ops(ToolsConfig(), ON, HOME, max_chars=100)
    assert type(made) is RustShell
