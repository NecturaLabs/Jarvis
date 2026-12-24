"""What Jarvis Web answers with, and what doctor says of it."""

from dataclasses import replace
from typing import TYPE_CHECKING, Any, cast

from jarvis.config import ToolsConfig
from jarvis_host import enginelink, toolprogram
from jarvis_host.webchat import engine
from jarvis_host.webchat.sandbox import TOOL_PROGRAM, worker_command

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


def test_a_tool_program_that_does_not_fit_is_not_given_to_a_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "jarvis-tools"
    rust = ToolsConfig(program=str(path))
    both = engine.EngineSandbox(cast("Any", None), enginelink.BUILT, tools=rust)
    assert both.tool_program() is None
    assert "tools have no Rust program: there is no program at the set path." in caplog.text
    monkeypatch.setattr(toolprogram, "problem", lambda _path: "")
    assert both.tool_program() == path
    python = ToolsConfig(gate="python", program=str(path))
    assert replace(both, tools=python).tool_program() == path  # the tools need it anyway
    monkeypatch.setattr("jarvis_host.webchat.sandbox.view", list)  # it reads all of /usr
    shown = worker_command(tmp_path, tmp_path, tool_program=path)
    assert shown[shown.index(TOOL_PROGRAM) - 2 :][:2] == ["--ro-bind", str(path)]
    assert TOOL_PROGRAM not in worker_command(tmp_path, tmp_path)
