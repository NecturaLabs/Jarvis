"""What Jarvis Web answers with, and what doctor says of it."""

from dataclasses import replace
from typing import TYPE_CHECKING, Any, cast

from jarvis.config import Config, ToolsConfig
from jarvis.config_webchat import WebchatConfig
from jarvis_host import enginelink, toolprogram
from jarvis_host.cli import doctor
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
    python = ToolsConfig(web="python", program=str(path))
    assert replace(both, tools=python).tool_program() == path  # it still writes the reports
    monkeypatch.setattr("jarvis_host.webchat.sandbox.view", list)  # it reads all of /usr
    shown = worker_command(tmp_path, tmp_path, tool_program=path)
    assert shown[shown.index(TOOL_PROGRAM) - 2 :][:2] == ["--ro-bind", str(path)]
    assert TOOL_PROGRAM not in worker_command(tmp_path, tmp_path)


def test_doctor_says_whether_the_engine_can_answer(tmp_path: Path) -> None:
    path = tmp_path / "jarvis-engine"
    cfg = Config(webchat=WebchatConfig(engine_program=str(path)))

    def check() -> tuple[bool, str, str]:
        (found,), notes = doctor.engine_program_check(cfg)
        assert not notes
        return found

    ok, what, fix = check()
    assert not ok
    assert "the Rust engine for Jarvis Web: there is no program" in what
    assert "so Jarvis answers none of them" in what
    assert "host-rs/Cargo.toml" in fix
    path.write_text(f"#!/bin/sh\necho jarvis-engine 0.1.0 protocol {enginelink.PROTOCOL}\n")
    path.chmod(0o755)
    assert check() == (True, "the Rust engine for Jarvis Web", "")
    path.write_text("#!/bin/sh\necho jarvis-engine 0.1.0 protocol 0\n")
    assert not check()[0]
