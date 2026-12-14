"""System and repository indicators in the local terminal."""

from __future__ import annotations

import json
import threading
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest
from prompt_toolkit.formatted_text import fragment_list_to_text
from prompt_toolkit.utils import get_cwidth

from jarvis.client import gate, trust
from jarvis.tui import monitor
from jarvis.tui.footer import StatusInfo
from jarvis.tui.modes import PermissionMode

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


def test_processor_memory_and_largest_gpu(tmp_path: Path) -> None:
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "stat").write_text("cpu  10 0 10 80 0 0 0 0 10 0\n")
    (proc / "meminfo").write_text("MemTotal: 1000 kB\nMemAvailable: 400 kB\n")
    for card, total in (("card0", 100), ("card1", 400)):
        device = tmp_path / card / "device"
        device.mkdir(parents=True)
        (device / "mem_info_vram_total").write_text(str(total))
        (device / "mem_info_vram_used").write_text("100")
        (device / "gpu_busy_percent").write_text("17")
    sampler = monitor.Sampler(proc, tmp_path)
    assert "CPU" not in dict(sampler.read())
    (proc / "stat").write_text("cpu  20 0 20 155 5 0 0 0 20 0\n")
    assert dict(sampler.read()) == {"CPU": 20, "RAM": 60, "GPU": 17, "VRAM": 25}
    (proc / "stat").write_text("cpu invalid")
    (proc / "meminfo").write_text("MemTotal: 0 kB\n")
    assert dict(sampler.read()) == {"GPU": 17, "VRAM": 25}


@pytest.mark.parametrize(
    ("runs", "expected"),
    [
        ([], "no runs"),
        ([("completed", "success")], "passing"),
        ([("completed", "success"), ("queued", "")], "running"),
        ([("in_progress", ""), ("completed", "failure")], "failing"),
        ([("completed", "cancelled")], "cancelled"),
        ([("completed", "skipped")], "skipped"),
    ],
)
def test_actions_for_exact_commit(runs: list[tuple[str, str]], expected: str) -> None:
    rows = [{"status": state, "conclusion": result} for state, result in runs]
    assert monitor.ci_state(json.dumps(rows)) == expected
    assert monitor.ci_state("not json") == "unavailable"
    assert monitor.ci_state('[{"conclusion":"success"}]') == "unavailable"


@pytest.mark.parametrize("transport", ["https", "ssh", "scp"])
def test_only_trusted_github_projects_can_start_checks(
    tmp_path: Path, stub_program: Callable[..., Path], transport: str
) -> None:
    project = tmp_path / "work"
    (project / ".git").mkdir(parents=True)
    state = tmp_path / "state"
    host = "github.com"
    remote = {
        "https": f"https://{host}/sample/repo.git",
        "ssh": f"ssh://git@{host}/sample/repo.git",
        "scp": f"git@{host}:sample/repo.git",
    }[transport]
    record = tmp_path / "queries"
    sha = "a" * 40
    stub_program(
        "git",
        script=f"""case "$*" in
    *remote.origin.url*) printf '%s' '{remote}';;
    *rev-parse*) printf '%s' '{sha}';;
    esac""",
    )
    stub_program(
        "gh",
        script=f"""printf '%s' "$*" >> '{record}'
    printf '%s' '[]'""",
    )
    assert gate.project_checks(project, state) is None
    assert not record.exists()
    trust.trust(project, state_dir=state)
    assert gate.project_checks(project, state) == (sha, "[]")
    args = record.read_text().split()
    assert args[:2] == ["run", "list"]
    assert args[args.index("--repo") + 1] == "github.com/sample/repo"
    assert args[args.index("--commit") + 1] == sha
    original = record.read_text()
    for remote in (
        "https://github.com.evil.org/x/y",
        f"git@{host}:a/b;echo",
        f"ssh://other@{host}/a/b",
        f"git@{host}:a/..",
        "file:///a/b",
    ):
        stub_program("git", script=f"printf '%s' '{remote}'")
        assert gate.project_checks(project, state) is None
    assert record.read_text() == original


def test_status_fits_without_hiding_permissions() -> None:
    status = StatusInfo("work", branch="topic", mode=PermissionMode.YOLO)
    status.resources = (("CPU", 21), ("RAM", 41), ("GPU", 3), ("VRAM", 97))
    status.ci = "failing"
    status.tests = "12 passed, 1 failed"
    for width in range(12, 151):
        bar = fragment_list_to_text(status.toolbar_text(width, separate=True))
        assert get_cwidth(bar) <= width
        assert "YOLO" in bar
        if width >= 62:
            session = fragment_list_to_text(status.session_line(width))
            assert get_cwidth(session) <= width
            assert "CI failing" in session
    assert "CPU 21%" in bar
    assert "VRAM 97%" in bar
    assert status.tests in fragment_list_to_text(status.session_line(150))


def test_local_results_only_from_completed_test_runs() -> None:
    assert (
        monitor.test_summary("exit 1\n=== 1 failed, 12 passed, 2 skipped in 2.4s ===")
        == "12 passed, 1 failed, 2 skipped"
    )
    assert monitor.test_summary("exit 0\n4 passed in 0.12s") == "4 passed"
    assert monitor.test_summary("exit 0\n 12 pass\n 0 fail\nRan 12 tests") == "12 passed, 0 failed"
    assert not monitor.test_summary("exit 0\nExpect 4 passed but got none")


def test_monitor_shutdown_stops_updates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    refresh = Mock()
    status = StatusInfo("work")
    monkeypatch.setattr(gate, "project_checks", lambda *_: None)
    watcher = monitor.Monitor(tmp_path, None, status, refresh)
    watcher.start()
    watcher.close()
    assert not any(worker.is_alive() for worker in watcher.workers)


def test_disabled_indicators_start_no_workers(tmp_path: Path) -> None:
    status = StatusInfo("work")
    watcher = monitor.Monitor(tmp_path, None, status, Mock())
    watcher.start(toolbar=False, project_line=False)
    watcher.close()
    assert not watcher.workers


def test_stop_during_lookup_does_not_start_gh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "work"
    (project / ".git").mkdir(parents=True)
    trust.trust(project, state_dir=tmp_path)
    stop = threading.Event()
    monkeypatch.setattr(gate.shutil, "which", lambda name: str(tmp_path / name))
    child = Mock()
    child.__enter__ = Mock(return_value=child)
    child.__exit__ = Mock(return_value=False)
    child.communicate.side_effect = lambda **_: (stop.set() or b"https://github.com/a/b", b"")
    child.returncode = 0
    start = Mock(return_value=child)
    monkeypatch.setattr(gate.subprocess, "Popen", start)
    assert gate.project_checks(project, tmp_path, stop) is None
    start.assert_called_once()


def test_test_count_is_local_and_does_not_run_test_files(
    tmp_path: Path, stub_program: Callable[..., Path]
) -> None:
    project = tmp_path / "work"
    (project / ".git").mkdir(parents=True)
    trust.trust(project, state_dir=tmp_path)
    stub_program(
        "git",
        script="""case "$*" in
    *core.fsmonitor=false*grep*--cached*) printf '1\\n4\\n';;
    *) exit 1;;
    esac""",
    )
    assert gate.count_test_declarations(project, tmp_path) == 5


def test_local_result_callback_sees_tail_after_long_output(tmp_path: Path) -> None:
    observed = []
    permissions = gate.CommandGate(prompt=lambda _: "y", stream=None, on_output=observed.append)
    result = gate.shell_operation(tmp_path, permissions).run(
        {"command": "printf '%40000s\\n4 passed in 1.23s\\n' x"}
    )
    assert result.ok
    assert "4 passed" not in result.text
    assert monitor.test_summary(observed[0]) == "4 passed"
