"""System and repository indicators in the local terminal."""

from __future__ import annotations

import ctypes
import io
import json
import subprocess
import sys
import threading
import zipfile
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest
from prompt_toolkit.formatted_text import fragment_list_to_text
from prompt_toolkit.utils import get_cwidth

from jarvis.client import build_info, client, gate, releases, trust
from jarvis.launch import Installation
from jarvis.tui import monitor, windows_metrics
from jarvis.tui.footer import StatusInfo
from jarvis.tui.modes import PermissionMode
from jarvis.tui.viewport import banner_lines
from jarvis.voice_client import packages

if TYPE_CHECKING:
    from collections.abc import Callable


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


def test_memory_readings_fit_the_footer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.delenv("NO_COLOR", raising=False)
    (tmp_path / "meminfo").write_text(
        f"MemTotal: {60 * 1024**2} kB\nMemAvailable: {16 * 1024**2} kB\n"
    )
    device = tmp_path / "card0" / "device"
    device.mkdir(parents=True)
    (device / "mem_info_vram_total").write_text(str(16 * 1024**3))
    (device / "mem_info_vram_used").write_text(str(13 * 1024**3 + 256 * 1024**2))
    (device / "gpu_busy_percent").write_text("21")
    sampler = monitor.Sampler(tmp_path, tmp_path)
    status = StatusInfo("work", resources=sampler.read())
    row = status.session_line(100)
    full = "RAM 44/60 GB (73%)   GPU 21%   VRAM 13/16 GB (83%)"
    assert fragment_list_to_text(row).endswith(full)
    assert ("System", full) in status.project_details()
    assert ("dim", "44/60 GB (73%)") in row
    assert ("ansiyellow", "13/16 GB (83%)") in row
    compact = "RAM 73%   GPU 21%   VRAM 83%"
    assert status.resource_line(len(compact)) == compact
    status.context_pct = 38
    status.resources = (("CPU", 5), *status.resources)
    normal = fragment_list_to_text(status.session_line(80))
    assert "CTX 38% CPU  5% RAM 44/60 GB (73%) GPU 21% VRAM 13/16 GB (83%)" in normal
    for width in range(12, 110):
        line = fragment_list_to_text(status.session_line(width))
        assert get_cwidth(line) <= width
        assert line.count(" GB") == line.count("%)") == line.count("/")
    monkeypatch.setenv("NO_COLOR", "1")
    assert all("ansi" not in part[0] for part in status.session_line(100))


def test_memory_colours_follow_each_percentage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.delenv("NO_COLOR", raising=False)
    status = StatusInfo(
        "work",
        resources=(("RAM", monitor.Memory(48, 60, 80)), ("VRAM", monitor.Memory(16, 16, 100))),
    )
    row = status.session_line(100)
    assert [(style, text) for style, text, *_ in row if style.startswith("ansi")] == [
        ("ansiyellow", "48/60 GB (80%)"),
        ("ansired", "16/16 GB (100%)"),
    ]
    for label in ("RAM", "VRAM"):
        assert any(not style and text.strip() == label for style, text, *_ in row)


def test_impossible_memory_readings_are_omitted(tmp_path: Path) -> None:
    (tmp_path / "meminfo").write_text("MemTotal: 8388608 kB\nMemAvailable: 8388609 kB\n")
    device = tmp_path / "card0" / "device"
    device.mkdir(parents=True)
    (device / "mem_info_vram_total").write_text(str(8 * 1024**3))
    (device / "mem_info_vram_used").write_text(str(8 * 1024**3 + 1))
    assert monitor.Sampler(tmp_path, tmp_path).read() == ()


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


@pytest.mark.parametrize("managed", [False, True])
def test_monitor_shutdown_stops_updates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, managed: bool
) -> None:
    refresh = Mock()
    status = StatusInfo("work")
    checked = threading.Event()
    monkeypatch.setattr(build_info, "TESTER_BUILD", True)
    monkeypatch.setattr(build_info, "UPDATE_SOURCE", "https://example.com" if managed else "")
    monkeypatch.setattr(client, "check_cli_update", lambda _: checked.set())
    monkeypatch.setattr(gate, "project_checks", lambda *_: None)
    watcher = monitor.Monitor(tmp_path, None, status, refresh)
    watcher.start()
    try:
        if managed:
            assert checked.wait(2)
    finally:
        watcher.close()
    assert checked.is_set() == managed
    assert len(watcher.workers) == (3 if managed else 2)
    assert not any(worker.is_alive() for worker in watcher.workers)


def test_disabled_indicators_start_no_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(build_info, "UPDATE_SOURCE", "")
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


@pytest.mark.parametrize(("build", "target"), [(1503, "b1503"), (0, "0.2.0")])
def test_update_is_ready_before_exit_and_only_installed_on_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, build: int, target: str
) -> None:
    monkeypatch.setattr(build_info, "BUILD_NUMBER", 1446)
    monkeypatch.setattr(build_info, "BUILD_DATE", "14/12/2026")
    ready = threading.Event()
    status = StatusInfo("work")
    messages = []

    def refresh() -> None:
        messages.append((banner_lines(status)[0], status.update))
        if watcher.pending:
            ready.set()

    def check(notify: Callable[[str], None]) -> client.CliUpdate:
        notify(target)
        return client.CliUpdate("0.2.0", b"wheel", build)

    install = Mock(return_value=True)
    monkeypatch.setattr(gate, "managed_cli", lambda: True)
    monkeypatch.setattr(client, "check_cli_update", check)
    monkeypatch.setattr(gate, "install_cli_update", install)
    watcher = monitor.Monitor(tmp_path, None, status, refresh)
    watcher.start(toolbar=False, project_line=False)
    assert ready.wait(2)
    assert messages == [
        ("Version: b1446 (14/12/2026)", "Downloading update…"),
        (f"Version: new version available, restart to update (b1446 > {target})", ""),
    ]
    install.assert_not_called()
    watcher.close()
    assert watcher.apply_update()
    install.assert_called_once_with(client.CliUpdate("0.2.0", b"wheel", build), tmp_path)


def _candidate() -> client.CliUpdate:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as wheel:
        wheel.writestr("jarvis/_site.json", '{"build":42,"requires":[]}')
    return client.CliUpdate("0.2.0", data.getvalue(), 42)


def test_install_uses_only_verified_tool_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stub_program: Callable[..., Path]
) -> None:
    root = tmp_path / "tools" / "jarvis"
    root.mkdir(parents=True)
    receipt = root / "uv-receipt.toml"
    binary = stub_program("uv")
    info = root / "build_info.py"
    build = f"BUILD_NUMBER: Final[int] = {build_info.BUILD_NUMBER}"
    info.write_text(build)
    monkeypatch.setattr(build_info, "__file__", str(info))
    monkeypatch.setattr(build_info, "UPDATE_SOURCE", "https://example.com")
    monkeypatch.setattr(build_info, "TESTER_BUILD", True)
    monkeypatch.setattr(sys, "prefix", str(root))
    monkeypatch.setenv("UV_INDEX_URL", "https://example.com")
    install = Mock(return_value=Mock(returncode=0))
    monkeypatch.setattr("subprocess.run", install)
    site = Installation(root / ".releases", "", ())
    monkeypatch.setattr(gate, "installation", site)
    release = _candidate()
    folder = tmp_path / "project"
    receipt.write_text('[tool]\nentrypoints = [{name = "jarvis", install-path = "relative"}]')
    assert not gate.install_cli_update(release, folder)
    receipt.write_text(
        f'[tool]\nentrypoints = [{{name = "jarvis", install-path = "{tmp_path}/bin/jarvis"}}]'
    )
    info.write_text("BUILD_NUMBER: Final[int] = 99999")
    assert not gate.install_cli_update(release, folder)
    info.write_text(build)
    with monkeypatch.context() as patch:
        patch.setattr(gate, "lease", Mock(side_effect=BlockingIOError))
        assert not gate.install_cli_update(release, folder)
    install.assert_not_called()
    assert gate.install_cli_update(release, folder)
    dest = _check_target(install, binary, site)
    assert not gate.install_cli_update(release, binary.parent)
    monkeypatch.setattr(gate, "installation", Installation(site.root, site.current(), ()))
    assert gate.install_cli_update(release, binary.parent)
    fallback = install.call_args_list[-2].args[0]
    assert fallback[:4] == [sys.executable, "-I", "-m", "pip"]
    assert Path(fallback[fallback.index("--target") + 1]) == site.root / site.current()
    assert (dest / "ready").is_file()


def _check_target(install: Mock, binary: Path, site: Installation) -> Path:
    command = install.call_args_list[0].args[0]
    options = install.call_args_list[0].kwargs
    assert command[:4] == [str(binary), "--no-config", "pip", "install"]
    dest = Path(command[command.index("--target") + 1])
    assert dest == site.root / site.current()
    assert (dest / "ready").is_file()
    assert install.call_args.args[0][:4] == [sys.executable, "-I", "-B", "-c"]
    assert "--offline" in command
    assert "--no-build" in command
    assert Path(command[-2]).parent == options["cwd"]
    assert "UV_TOOL_DIR" not in options["env"]
    assert "UV_TOOL_BIN_DIR" not in options["env"]
    assert "UV_INDEX_URL" not in options["env"]
    assert (options["cwd"].parent / "update.lock").stat().st_mode & 0o077 == 0
    assert not options["cwd"].exists()
    return dest


def test_fractional_memory_survives_footer_compaction(tmp_path: Path) -> None:
    (tmp_path / "meminfo").write_text("MemTotal: 8388608 kB\nMemAvailable: 7801405 kB\n")
    status = StatusInfo("work", resources=monitor.Sampler(tmp_path, tmp_path).read())
    assert status.resource_line(80) == "RAM 0.6/8 GB (7%)"
    for width in range(40):
        line = status.resource_line(width)
        assert len(line) <= width
        assert line in {"", "RAM  7%", "RAM 0.6/8 GB (7%)"}
    assert ("dim", "0.6/8 GB (7%)") in status.session_line(80)


def test_windows_samples_use_total_cpu_time_and_available_ram() -> None:
    sample = Mock()
    sample.times.side_effect = [(100, 120, 50), (160, 190, 80), None, (30, 20, 10)]
    sample.physical.return_value = (8 * 1024**3, 6 * 1024**3)
    sample.graphics.return_value = (None, None)
    sampler = monitor.WindowsSampler(sample)
    assert dict(sampler.read()) == {"RAM": monitor.Memory(2, 8, 25)}
    assert dict(sampler.read()) == {"CPU": 40, "RAM": monitor.Memory(2, 8, 25)}
    sample.physical.return_value = (1, 2)
    assert sampler.read() == ()
    assert sampler.read() == ()
    assert windows_metrics.busiest({}) is None


def test_windows_gpu_counts_processes_on_the_same_engine_only() -> None:
    key = "luid_0x00000000_0x00000012_phys_0"
    values = {
        f"pid_1_{key}_eng_0_engtype_3D": 35.5,
        f"pid_2_{key}_eng_0_engtype_3D": 25.5,
        f"pid_2_{key}_eng_1_engtype_Copy": 30,
        "pid_3_luid_0x00000000_0x00000034_phys_0_eng_0_engtype_3D": 51,
        "broken": 100,
    }
    assert windows_metrics.busiest(values) == 61
    assert windows_metrics.busiest(values, "luid_0x00000000_0x00000034") == 51


def test_wsl_guest_memory_is_labeled(tmp_path: Path) -> None:
    (tmp_path / "meminfo").write_text("MemTotal: 8388608 kB\nMemAvailable: 7801405 kB\n")
    values = monitor.Sampler(tmp_path, tmp_path, wsl=True).read()
    assert StatusInfo("work", resources=values).resource_line(80) == "WSL RAM 0.6/8 GB (7%)"


def test_windows_missing_gpu_and_unavailable_counters(monkeypatch: pytest.MonkeyPatch) -> None:
    kernel = Mock()
    kernel.GetSystemTimes.return_value = 0
    kernel.GlobalMemoryStatusEx.return_value = 0
    dll = Mock(side_effect=[kernel, OSError("No provider")])
    monkeypatch.setattr(windows_metrics, "_dll", dll)
    monkeypatch.setattr(sys, "platform", "win32")
    sampler = monitor.system_sampler()
    assert isinstance(sampler, monitor.WindowsSampler)
    assert sampler.read() == ()
    sampler.close()
    assert [call.args[0] for call in dll.call_args_list] == ["kernel32.dll", "pdh.dll"]
    assert all(call.kwargs == {"winmode": 0x800} for call in dll.call_args_list)


def test_windows_native_cpu_and_memory_buffers(monkeypatch: pytest.MonkeyPatch) -> None:
    kernel = Mock()
    pdh = Mock()
    pdh.PdhOpenQueryW.return_value = 1
    monkeypatch.setattr(windows_metrics, "_dll", Mock(side_effect=[kernel, pdh]))
    sample = windows_metrics.Counters()

    def times(*outputs: ctypes.c_void_p) -> int:
        for item, ticks in zip(outputs, (2, 7, 9), strict=True):
            ctypes.cast(item, ctypes.POINTER(ctypes.c_uint64))[0] = ticks
        return 1

    def memory(output: ctypes.c_void_p) -> int:
        assert ctypes.cast(output, ctypes.POINTER(ctypes.c_uint32))[0] == 64
        data = ctypes.cast(output, ctypes.POINTER(ctypes.c_uint64))
        data[1], data[2] = 8 * 1024**3, 2 * 1024**3
        return 1

    kernel.GetSystemTimes.side_effect = times
    kernel.GlobalMemoryStatusEx.side_effect = memory
    assert sample.times() == (2, 7, 9)
    assert sample.physical() == (8 * 1024**3, 2 * 1024**3)
    assert sample.graphics() == (None, None)
    sample.close()
    pdh.PdhCloseQuery.assert_not_called()


def test_windows_gpu_disappears_between_counter_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    pdh = Mock()
    dxgi = Mock()
    dxgi.CreateDXGIFactory.return_value = 1
    monkeypatch.setattr(windows_metrics, "_dll", Mock(side_effect=[Mock(), pdh, dxgi]))

    def open_handle(*args: ctypes.c_void_p) -> int:
        ctypes.cast(args[-1], ctypes.POINTER(ctypes.c_void_p))[0] = 1
        return 0

    def read(
        _handle: object, _format: int, size: ctypes.c_void_p, _count: object, buffer: object | None
    ) -> int:
        if buffer is None:
            ctypes.cast(size, ctypes.POINTER(ctypes.c_uint32))[0] = 256
            return 0x800007D2
        return 1

    pdh.PdhOpenQueryW.side_effect = open_handle
    pdh.PdhAddEnglishCounterW.side_effect = open_handle
    pdh.PdhCollectQueryData.side_effect = [0, 1]
    pdh.PdhGetFormattedCounterArrayW.side_effect = read
    counters = windows_metrics.Counters()
    assert counters.graphics() == (None, None)
    assert pdh.PdhGetFormattedCounterArrayW.call_count == 4
    assert counters.graphics() == (None, None)
    assert pdh.PdhGetFormattedCounterArrayW.call_count == 4
    counters.close()
    counters.close()
    pdh.PdhCloseQuery.assert_called_once()


def test_voice_packages_reused_after_an_interrupted_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stub_program: Callable[..., Path]
) -> None:
    stub_program("uv")
    monkeypatch.setattr(build_info, "TESTER_BUILD", True)
    monkeypatch.setattr("jarvis.paths.cache_dir", lambda: tmp_path)
    monkeypatch.setattr(sys, "path", sys.path.copy())
    runner = Mock(side_effect=[False, False, True])
    monkeypatch.setattr(gate, "_run_install", runner)
    monkeypatch.delenv("UV_OFFLINE", raising=False)
    pins = ["sounddevice==0.5.6"]
    assert not packages.install_voice_packages(pins)
    assert packages.install_voice_packages(pins)
    assert packages.install_voice_packages(pins)
    assert runner.call_count == 3
    assert "--no-build" in runner.call_args.args[0]
    assert pins[0] in runner.call_args.args[0]
    assert Path(sys.path[0]).is_dir()


def test_release_cleanup_respects_live_sessions(tmp_path: Path) -> None:

    previous = tmp_path / "r-1122334455667788"
    previous.mkdir()
    (previous / "ready").touch()
    (previous / "managed").touch()
    current = tmp_path / "r-2222334455667788"
    current.mkdir()
    (current / "managed").touch()
    (tmp_path / "current").write_text(current.name)
    site = Installation(tmp_path, current.name, ())
    with ExitStack() as stack:
        (tmp_path / "current").write_text(previous.name)
        assert site.pin(previous, stack)
        (tmp_path / "current").write_text(current.name)
        assert not site.pin(previous, stack)
        releases.prune(site)
        assert previous.is_dir()
    releases.prune(site)
    assert not previous.exists()
    assert current.is_dir()


def test_reuse_only_identical_dependencies(tmp_path: Path) -> None:
    source = tmp_path / "r-0011223344556677"
    package = source / "jarvis"
    package.mkdir(parents=True)
    (package / "_site.json").write_text('{"requires":["example==2"]}')
    (source / "example").mkdir()
    module = source / "example/__init__.py"
    module.write_text("version = 2")
    dest = tmp_path / "new"
    dest.mkdir()
    site = Installation(tmp_path, source.name, ("example==1",))
    assert not releases.reuse(site, ["example==3"], dest)
    assert not list(dest.iterdir())
    assert releases.reuse(site, ["example==2"], dest)
    assert (dest / "example/__init__.py").samefile(module)
    assert not (dest / "jarvis").exists()


def test_legacy_launcher_never_prunes_untracked_sessions(tmp_path: Path) -> None:
    folder = tmp_path / "r-0123456789abcdef"
    folder.mkdir()
    (folder / "managed").touch()
    legacy = Mock(spec=["root", "active", "current"])
    legacy.root = tmp_path
    legacy.active = legacy.current.return_value = ""
    releases.prune(legacy)
    assert folder.is_dir()


def test_launch_reselects_if_update_wins_before_lease(tmp_path: Path) -> None:
    base = tmp_path / "jarvis"
    root = base / ".releases-1"
    for name in ("r-1111111111111111", "r-2222222222222222"):
        (root / name / "jarvis/client").mkdir(parents=True)
        (root / name / "ready").touch()
        (root / name / "jarvis/client/build_info.py").touch()
    (root / "current").write_text("r-1111111111111111")
    (base / "_site.json").write_text('{"build":1,"requires":[]}')
    driver = """
import sys
from pathlib import Path
from jarvis import launch
original = launch.Installation.pin
def advance(self, directory, stack):
    (self.root / "current").write_text("r-2222222222222222")
    return original(self, directory, stack)
launch.Installation.pin = advance
assert launch._candidate(Path(sys.argv[1])).active == "r-2222222222222222"
"""
    subprocess.run([sys.executable, "-I", "-c", driver, str(base)], check=True, timeout=10)
