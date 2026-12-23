# SPDX-FileCopyrightText: 2026 Jarvis contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Every summary of the PC tools reads as a sentence, which Jarvis may say as it is.

The model is told the summary when an action may or may not have gone through, and says what it
was. No symbol, PID, path or size a voice would read out as characters. The shell command's
summary is the exception: it holds the command as written.
"""

import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from worked_files import FileOps, kept_program

from jarvis.audit import AuditLog
from jarvis.config import AudioConfig, CodingShellConfig, FilesConfig, ShellConfig
from jarvis_host.pc.coding_shell import CodingShell
from jarvis_host.pc.files import Boundary
from jarvis_host.pc.hearing import PcAudioAuthority
from jarvis_host.pc.media import MediaOps
from jarvis_host.pc.power import PowerOps
from jarvis_host.pc.processes import _stop_summary  # ruff: ignore[import-private-name]
from jarvis_host.pc.shell import ShellOps
from jarvis_host.pc.watch import _summary as watch_summary  # ruff: ignore[import-private-name]
from jarvis_host.pc.windows import WindowOps, _summary  # ruff: ignore[import-private-name]
from jarvis_host.recording import OutputRecorder
from jarvis_host.toolprogram import ToolProgram

if TYPE_CHECKING:
    from jarvis.operations import Operation

__all__ = ["kept_program"]  # it works beside every test here

HOME = Path("/home/owner")
SYMBOLS = re.compile(r"[~/\\`%°#@$&=<>(){}\[\]|*_]|\bPID\b|\b0x[0-9a-f]+\b|\d\s?(?:KB|MB|GB|B)\b")


def _said(summary: str) -> str:
    """A sentence around a summary, as the model may say it."""
    return f"I tried to {summary}."


def _ops(tmp_path: Path) -> dict[str, Operation]:
    files = FilesConfig(read_roots=[str(tmp_path)], write_roots=[str(tmp_path)])
    boundary = Boundary.of(files, tmp_path, workspace=False)
    audit = AuditLog(None)
    found: dict[str, Operation] = {}
    none = ToolProgram(Path("/nonexistent"))
    for ops in (
        PowerOps().operations(),
        ShellOps(ShellConfig(enabled=True), HOME, none, max_chars=100).operations(),
        CodingShell(
            CodingShellConfig(), boundary, none, max_chars=100, bwrap="/bin/true"
        ).operations(),
        FileOps(boundary, max_chars=100).operations(),
        MediaOps(lambda _a: "").operations(),
        [PcAudioAuthority(AudioConfig(), tmp_path / "a.json", audit).operation()],
        [OutputRecorder(tmp_path / "r").operation()],
        WindowOps().operations(),
    ):
        found.update({op.name: op for op in ops})
    return found


CASES: list[tuple[str, dict[str, Any]]] = [
    ("pc_power", {"action": "shut_down"}),
    ("pc_power", {"action": "cancel"}),
    ("run_command", {"command": "git status", "folder": "/home/owner/Projects/app"}),
    ("pc_media", {"action": "pause", "players": ["vlc"]}),
    ("pc_audio_authority", {"action": "grant"}),
    ("pc_audio_authority", {"action": "revoke"}),
    ("voice_record", {"action": "start"}),
    ("voice_record", {"action": "stop"}),
    ("pc_window", {"action": "fullscreen_off", "app": "kitty", "title": "a title"}),
    ("pc_window", {"action": "move", "workspace": "3", "app": "kitty"}),
    ("pc_window_close", {"app": "firefox", "title": "Some page"}),
    (
        "write_file",
        {"path": "/home/owner/Documents/work/plan.md", "content": "x", "mode": "append"},
    ),
    ("write_file", {"path": "/home/owner/Documents/plan.md", "content": "x", "mode": "edit"}),
]


@pytest.mark.parametrize(("name", "args"), CASES)
def test_a_summary_is_a_sentence_with_no_symbol_pid_path_or_size(
    tmp_path: Path, name: str, args: dict[str, Any]
) -> None:
    ops = _ops(tmp_path)
    args = {
        k: (v.replace("/home/owner", str(tmp_path)) if isinstance(v, str) else v)
        for k, v in args.items()
    }

    said = _said(ops[name].spoken_summary(args))

    assert not SYMBOLS.search(said.replace(str(tmp_path), "")), said
    assert "owner-level" not in said
    assert "my output" not in said


def test_the_watch_and_process_summaries_have_no_pid_and_no_cost() -> None:
    for args in (
        {"of": "process", "pid": 4242, "program": "worker"},
        {"of": "window", "window": 1, "frozen": True, "program": "worker", "repeat": False},
        {"of": "screen", "condition": "a dialog", "say": "the build is done"},
    ):
        said = _said(watch_summary(args))
        assert not SYMBOLS.search(said), said
        assert "model call" not in said
        assert "capture and a hash" not in said
    assert not SYMBOLS.search(
        _said(_stop_summary({"pid": 4242, "program": "worker", "force": True}))
    )
    assert not SYMBOLS.search(_said(_summary({"action": "float_on", "app": "kitty"})))
