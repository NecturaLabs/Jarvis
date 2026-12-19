"""Tests for the isolated Jarvis user wheel (`jarvis`), cross-OS helpers, and inline TUI."""

import hashlib
import io
import json
import os
import runpy
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from unittest.mock import Mock

import build_user_wheel
import check_user_package
import httpx
import pytest

from jarvis import cli, clock, paths, posixutil
from jarvis.agent import Hooks
from jarvis.client import build_info, client, trust
from jarvis.client import creds as creds_mod
from jarvis.client.gate import CommandGate, file_operations, run_local_command, shell_operation
from jarvis.client.recovery import Journal
from jarvis.client.runtime import RuntimeOptions, build_tester_runtime
from jarvis.policy import action_hash
from jarvis.tui import monitor
from jarvis.tui.app import TuiOptions, run_tui
from jarvis.tui.console import TuiConsole

_POWERSHELL = shutil.which("pwsh")


def test_build_and_isolation_check_pass(tmp_path: Path) -> None:
    wheel = build_user_wheel.build_wheel(tmp_path, server_url="https://example.com/")
    assert wheel.is_file()
    assert wheel.with_suffix(".whl.sha256").is_file()

    with zipfile.ZipFile(wheel) as zf:
        build_info_src = zf.read("jarvis/client/build_info.py").decode("utf-8")
        assert "TESTER_BUILD: Final[bool] = True" in build_info_src
        assert "DEFAULT_SERVER_URL: Final[str] = 'https://example.com'" in build_info_src

    assert check_user_package.check(wheel) == []


def test_isolation_check_catches_leaked_host_module_or_onnx(tmp_path: Path) -> None:
    wheel = build_user_wheel.build_wheel(tmp_path)
    tampered = tmp_path / "tampered.whl"
    with zipfile.ZipFile(wheel) as src, zipfile.ZipFile(tampered, "w") as dst:
        for item in src.infolist():
            dst.writestr(item, src.read(item.filename))
        dst.writestr("jarvis_host/webchat/server.py", b"# leaked\n")
        dst.writestr("jarvis/hey_jarvis.onnx", b"\x00\x01")

    errors = check_user_package.inspect_wheel(tampered)
    assert any("jarvis_host/webchat/server.py" in e for e in errors)
    assert any("hey_jarvis.onnx" in e for e in errors)


def test_server_url_validation() -> None:
    assert not build_user_wheel.validate_server_url("")
    assert (
        build_user_wheel.validate_server_url("https://Example.COM/base/")
        == "https://example.com/base"
    )
    assert build_user_wheel.validate_server_url("http://127.0.0.1:8080") == "http://127.0.0.1:8080"
    with pytest.raises(ValueError, match="https://"):
        build_user_wheel.validate_server_url("http://example.com")
    with pytest.raises(ValueError, match="canonical"):
        build_user_wheel.validate_server_url("https://user:pw@example.com")


def test_user_cli_commands_and_agent_format(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))

    assert cli.main(["status", "--agent"]) == 0
    out = capsys.readouterr().out
    assert '"command": "status"' in out
    assert '"ok": true' in out

    assert cli.main(["tools", "--agent"]) == 0
    tools_out = capsys.readouterr().out
    assert '"artifact_create"' in tools_out
    assert '"run_command"' in tools_out
    assert '"spotify_play"' in tools_out

    assert cli.main(["login", "--agent"]) == 2
    login_out = capsys.readouterr().out
    assert '"ok": false' in login_out

    assert cli.main(["chat"]) == 2
    assert "just run `jarvis`" in capsys.readouterr().err

    assert cli.main(["help"]) == 0
    help_out = capsys.readouterr().out
    assert "login" in help_out
    assert "server" in help_out
    assert "spotify" in help_out
    assert "spotify-login" not in help_out


def test_inline_tui_handles_slash_commands_and_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_console(*_args: object, **_kwargs: object) -> None:
        pytest.fail("Injected input must not open a terminal")

    monkeypatch.setattr("jarvis.tui.app.Composer", no_console)
    state = tmp_path / "state"
    project = tmp_path / "proj"
    project.mkdir()
    creds_mod.save(
        creds_mod.Credentials(
            server="https://example.com",
            access_token="acc",
            refresh_token="ref",
            expires_at=9_999_999_999.0,
        ),
        state_dir=state,
    )

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/gateway/v1/usage":
            return httpx.Response(
                200,
                json={
                    "tier": "T1",
                    "paused": False,
                    "five_hours": {"used": 50, "limit": 1000, "resets_at": None},
                    "week": {"used": 50, "limit": 10000, "resets_at": None},
                },
            )
        if req.url.path == "/gateway/v1/spotify/status":
            return httpx.Response(200, json={"configured": True, "linked": True})
        if req.url.path == "/gateway/v1/models":
            return httpx.Response(200, json={"data": [{"id": "m1", "status": {"value": "loaded"}}]})
        if req.url.path == "/gateway/v1/chat/completions":
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                content=(
                    b'data: {"choices":[{"delta":{"content":"hi back"},'
                    b'"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
                ),
            )
        return httpx.Response(404)

    inputs = iter(["y", "/help", "/usage", "/status", "/clear", "hello", "/exit"])
    out = io.StringIO()
    code = run_tui(
        TuiOptions(
            folder=project,
            state_dir=state,
            no_voice=True,
            transport=httpx.MockTransport(handler),
            console=TuiConsole(file=out, force_terminal=False),
            prompt_fn=lambda _q: next(inputs),
        )
    )
    assert code == 0
    text = out.getvalue()
    assert "/usage" in text
    assert "Tier: T1" in text
    assert "Started a new conversation." in text
    assert "hi back" in text


@pytest.mark.parametrize("missing", ["clock_gettime", "CLOCK_BOOTTIME"])
def test_chat_clock_without_linux_boot_time(monkeypatch: pytest.MonkeyPatch, missing: str) -> None:
    monkeypatch.delattr(time, missing, raising=False)
    before = time.monotonic()
    assert before <= clock.boot_clock() <= time.monotonic()


def test_posixutil_helpers_work_cleanly(tmp_path: Path) -> None:
    probe = tmp_path / "lock"
    probe.write_text("x", encoding="utf-8")
    with probe.open("r+b") as handle:
        posixutil.flock_exclusive(handle.fileno(), nonblocking=True)
        posixutil.flock_unlock(handle.fileno())
        posixutil.flock_shared(handle.fileno(), nonblocking=True)
        posixutil.flock_unlock(handle.fileno())
    assert posixutil.is_owner_uid(probe.stat().st_uid) is True
    assert posixutil.is_effective_owner_uid(probe.stat().st_uid) is True


def test_host_and_user_state_dirs_are_separate() -> None:
    paths.select_app(paths.HOST_APP)
    host_state = paths.state_dir()
    host_config = paths.config_dir()
    paths.select_app(paths.USER_APP)
    user_state = paths.state_dir()
    user_config = paths.config_dir()

    assert host_state != user_state
    assert host_config != user_config
    assert host_state.name == "jarvis-host"
    assert user_state.name == "jarvis"

    host_state.mkdir(parents=True, exist_ok=True)
    sentinel = host_state / "host-only.json"
    sentinel.write_bytes(b"host")

    creds_mod.save(creds_mod.Credentials("https://example.com", "a", "r", 100))
    assert cli.main(["uninstall"]) == 0
    assert creds_mod.load() is not None
    assert cli.main(["uninstall", "--yes"]) == 0
    assert creds_mod.load() is None
    assert sentinel.read_bytes() == b"host"


def test_archive_uses_actual_history_and_refuses_overwrite(tmp_path: Path) -> None:
    history = paths.chat_conversation_file()
    history.parent.mkdir(parents=True)
    history.write_bytes(b"conversation")
    paths.audit_file().write_bytes(b"events")
    creds_mod.save(creds_mod.Credentials("https://example.com", "a", "r", 100))
    dest = tmp_path / "export.zip"
    assert cli.main(["archive", str(dest), "--agent"]) == 0
    with zipfile.ZipFile(dest) as saved:
        assert sorted(saved.namelist()) == ["audit.jsonl", history.name]
        assert saved.read(history.name) == b"conversation"
    original = dest.read_bytes()
    assert cli.main(["forget", "--everything"]) == 0
    assert not history.exists()
    assert not paths.audit_file().exists()
    assert creds_mod.load() is not None
    assert cli.main(["archive", str(dest)]) == 1
    assert dest.read_bytes() == original


def test_published_cli_checks_only_newer_verified_builds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(build_info, "UPDATE_SOURCE", "https://chat.example.com")
    monkeypatch.setattr(client, "__version__", "0.9.9")
    payload = b"new build"
    digest = hashlib.sha256(payload).hexdigest()
    manifest = {"version": "0.10.0", "sha256": digest}
    requests = []

    def serve(request: httpx.Request) -> httpx.Response:
        assert "Authorization" not in request.headers
        requests.append(str(request.url))
        if request.url.path.endswith(".json"):
            return httpx.Response(200, json=manifest)
        return httpx.Response(200, content=payload)

    transport = httpx.MockTransport(serve)
    notices = []
    release = client.check_cli_update(notices.append, transport=transport)
    assert release
    assert release.wheel == payload
    assert notices == ["0.10.0"]
    assert requests == [
        "https://chat.example.com/cli/latest.json",
        f"https://chat.example.com/cli/{digest[:16]}/jarvis-0.10.0-py3-none-any.whl",
    ]
    for version in ("0.9.9", "0.8.0"):
        manifest["version"] = version
        assert client.check_cli_update(notices.append, transport=transport) is None
    for version in ("../evil", "1.0.0rc1", "2.0.0\n"):
        manifest["version"] = version
        with pytest.raises(client.GatewayError):
            client.check_cli_update(notices.append, transport=transport)
    assert len(requests) == 7
    manifest.update(version="1.0.0", sha256="0" * 64)
    with pytest.raises(client.GatewayError, match="verification"):
        client.check_cli_update(notices.append, transport=transport)
    assert notices == ["0.10.0", "1.0.0"]


def test_newer_build_of_same_version_from_site(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(build_info, "UPDATE_SOURCE", "https://chat.example.com")
    monkeypatch.setattr(build_info, "BUILD_NUMBER", 1446)
    wheel = b"verified"
    manifest = {
        "version": client.__version__,
        "build": 1447,
        "sha256": hashlib.sha256(wheel).hexdigest(),
    }
    notices = []

    def serve(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "chat.example.com"
        if request.url.path.endswith(".json"):
            return httpx.Response(200, json=manifest)
        return httpx.Response(200, content=wheel)

    transport = httpx.MockTransport(serve)
    assert client.check_cli_update(notices.append, transport=transport) == client.CliUpdate(
        client.__version__, wheel, 1447
    )
    assert notices == ["b1447"]
    for build in (1446, 1445):
        manifest["build"] = build
        assert client.check_cli_update(notices.append, transport=transport) is None
    assert notices == ["b1447"]
    for build in (-1, "oops"):
        manifest["build"] = build
        with pytest.raises(client.GatewayError):
            client.check_cli_update(notices.append, transport=transport)


def test_command_output_and_receipts_with_installed_client(tmp_path: Path) -> None:
    """Exercise the platform's actual shell, pipe readers and recovery store."""
    project = tmp_path / "example project"
    project.mkdir()
    gate = CommandGate(yolo=True)
    gate.journal = Journal(project, tmp_path / "state")
    command = shell_operation(project, gate)
    result = command.run({"mode": "shell", "command": "echo receipt-probe"})
    assert result.ok
    assert result.exit_code == 0
    assert result.text.splitlines()[-1] == "receipt-probe"
    assert gate.journal.actions[-1]["status"] == "ok"
    assert not any(check["status"] == "verified" for check in gate.journal.checks.values())


@pytest.mark.parametrize("name", ["cmd", "cmd.exe", "powershell.exe", "sh", "bash"])
def test_direct_check_refuses_shell_before_approval(tmp_path: Path, name: str) -> None:
    gate = CommandGate()
    gate.journal = Journal(tmp_path, tmp_path / "state")
    gate.confirm_command = lambda _: pytest.fail("Invalid checks must stop before approval")
    result = shell_operation(tmp_path, gate).run({"mode": "check", "command": name})
    assert not result.ok
    assert result.category == "invalid"
    assert result.reason == "shell_check"
    assert "not started" in result.text
    assert not result.dispatched
    assert not gate.journal.actions


@pytest.mark.parametrize(
    ("state", "reason"),
    [
        ("pending", ""),
        ("uncertain", ""),
        ("full", "recovery_full"),
        ("replay", "already_recorded"),
    ],
)
def test_blocked_command_explains_recovery_before_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str, reason: str
) -> None:
    gate = CommandGate()
    journal = gate.journal = Journal(tmp_path, tmp_path / "state")
    operation = shell_operation(tmp_path, gate)
    args = {"mode": "shell", "command": "echo receipt-probe"}
    if state == "full":
        monkeypatch.setattr("jarvis.client.recovery.MAX_ACTIONS", 0)
    elif state == "replay":
        gate.confirm_command = lambda _: "y"
        assert operation.run(args).ok
        journal.recovering = True
    else:
        journal.begin("run_command", action_hash("run_command", args))
        if state == "uncertain":
            journal.finish("uncertain")
        gate.confirm_command = lambda _: "y"
        assert operation.run(args).ok
        assert [item["status"] for item in journal.actions] == [state, "ok"]
        return
    gate.confirm_command = lambda _: pytest.fail("Must stop before approval")
    previous = list(journal.actions)
    result = operation.run(args)
    assert not result.ok
    assert not result.dispatched
    assert result.reason == reason
    assert result.category == "blocked"
    assert "not started" in result.text
    assert journal.actions == previous


def test_interrupted_update_keeps_the_installed_client(tmp_path: Path) -> None:
    """Launch independent clients around simulated installer and commit interruptions."""
    site = "https://example.org"
    base = tmp_path / "base"
    base.mkdir()
    initial = build_user_wheel.build_wheel(tmp_path, update_source=site, build_number=90)
    with zipfile.ZipFile(initial) as archive:
        archive.extractall(base)
    candidate = build_user_wheel.build_wheel(tmp_path, update_source=site, build_number=91)
    driver = tmp_path / "drive.py"
    driver.write_text(
        """
import os, sys, zipfile
from pathlib import Path
from unittest.mock import Mock
base, wheel = map(Path, sys.argv[1:3])
sys.path.insert(0, str(base))
from jarvis import __version__, paths
from jarvis.client import build_info, client, gate
mode = sys.argv[3]
paths.cache_dir = lambda: base.parent / 'cache'
print(build_info.BUILD_NUMBER, flush=True)
if mode == 'read':
    sys.exit(0)
real = gate._run_install
def install(command, cwd, env):
    if '-c' in command:
        if mode == 'bad':
            return False
        return real(command, cwd, env)
    assert '--target' in command
    dest = Path(command[command.index('--target') + 1])
    assert dest.is_absolute() and dest != base and dest != Path(sys.prefix)
    if mode == 'stop':
        (dest / 'partial').touch()
        os._exit(41)
    with zipfile.ZipFile(wheel) as archive:
        archive.extractall(dest)
    if mode == 'skew':
        with (dest/'jarvis/launch.py').open('a') as f:
            print('NEW_API = 1', file=f)
        with (dest/'jarvis/cli/__init__.py').open('a') as f:
            print('from jarvis.launch import NEW_API', file=f)
    return True
gate._run_install = install
original = os.replace
def replace(src, dst):
    if Path(dst).name == 'current':
        if mode == 'before':
            os._exit(42)
        original(src, dst)
        if mode == 'after':
            os._exit(43)
        return
    original(src, dst)
os.replace = replace
update = client.CliUpdate(__version__, wheel.read_bytes(), 91)
ok = gate.install_cli_update(update, base.parent)
assert ok == (mode == 'commit')
if mode == "bad":
    assert not list((base / "jarvis/.releases-90").glob("r-*/jarvis"))
assert build_info.BUILD_NUMBER == 90
""",
        encoding="utf-8",
    )

    def launch(mode: str, code: int = 0) -> int:
        done = subprocess.run(
            [sys.executable, "-I", str(driver), str(base), str(candidate), mode],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert done.returncode == code, done.stderr
        return int(done.stdout)

    for mode, code in (("stop", 41), ("bad", 0), ("skew", 0), ("before", 42)):
        assert launch(mode, code) == 90
        assert launch("read") == 90
    assert launch("after", 43) == 90
    assert launch("read") == 91


def test_platform_monitor_reads_native_windows_counters() -> None:
    sampler = monitor.system_sampler()
    if sys.platform == "win32":
        assert isinstance(sampler, monitor.WindowsSampler)
        try:
            first = dict(sampler.read())
            assert isinstance(first["RAM"], monitor.Memory)
            time.sleep(0.3)
            second = dict(sampler.read())
            assert isinstance(second["CPU"], int)
            assert 0 <= second["CPU"] <= 100
            assert isinstance(second["RAM"], monitor.Memory)
            assert second["RAM"].total_gb > 0
        finally:
            sampler.close()
    else:
        assert isinstance(sampler, monitor.Sampler)


@pytest.fixture
def shell_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # The test harness clears PATH. Expose only Windows' inbox PowerShell.
    if sys.platform == "win32":
        program = Path(os.environ["SYSTEMROOT"]) / "System32/WindowsPowerShell/v1.0"
        assert (program / "powershell.exe").is_file()
        monkeypatch.setenv("PATH", str(program))
    return tmp_path


def test_quoted_shell_write_is_readable_by_the_installed_client(shell_project: Path) -> None:
    tmp_path = shell_project
    project = tmp_path / "sample folder"
    project.mkdir()
    gate = CommandGate(yolo=True)
    gate.journal = Journal(project, tmp_path / "state")
    command = shell_operation(project, gate)
    read = next(op for op in file_operations(project, gate=gate) if op.name == "read_file")
    line = (
        """powershell -NoProfile -Command "Set-Content """
        """-Path 'note with spaces.txt' -Value 'sample text' -Encoding ascii" """
        if sys.platform == "win32"
        else """printf '%s' "sample text" > 'note with spaces.txt'"""
    )
    created = command.run({"mode": "shell", "command": line.strip()})
    assert created.ok
    assert created.exit_code == 0
    saved = read.run({"path": "note with spaces.txt"})
    assert saved.ok, saved.text
    assert saved.text.strip() == "sample text"
    assert created.changes == 1


def test_quoted_shell_propagates_nonzero_exit(shell_project: Path) -> None:
    tmp_path = shell_project
    gate = CommandGate(yolo=True)
    gate.journal = Journal(tmp_path, tmp_path / "state")
    line = (
        'powershell -NoProfile -Command "exit 5"' if sys.platform == "win32" else 'sh -c "exit 5"'
    )
    result = shell_operation(tmp_path, gate).run({"mode": "shell", "command": line})
    assert result.exit_code == 5
    assert not result.ok
    assert gate.journal.actions[-1]["status"] == "failed"


@pytest.mark.parametrize("cancel", [True, False])
def test_cancel_stops_shell_child(tmp_path: Path, *, cancel: bool) -> None:
    ready = tmp_path / "ready"
    late = tmp_path / "late"
    (tmp_path / "child.py").write_text(
        "import pathlib, time\n"
        "from jarvis.client.creds import lease\n"
        "handle = lease(pathlib.Path('held'))\n"
        "pathlib.Path('ready').touch()\n"
        "time.sleep(1.5)\n"
        "pathlib.Path('late').touch()\n",
        encoding="utf-8",
    )
    command = f'"{sys.executable}" child.py && echo done'
    result = run_local_command(
        command,
        tmp_path,
        timeout_s=10 if cancel else 1,
        cancelled=lambda: cancel and ready.exists(),
    )
    assert ready.exists()
    assert result.category == ("cancelled" if cancel else "timeout")
    assert result.acted
    assert result.uncertain
    assert not result.ok
    # Process exit and the release of its file handles are asynchronous.
    time.sleep(2)
    assert not late.exists()
    os.close(creds_mod.lease(tmp_path / "held"))


@pytest.mark.parametrize("mode", ["ask", "auto", "session", "yolo", "yolofr", "deny", "read_only"])
def test_local_cli_permissions_on_installed_wheel(tmp_path: Path, mode: str) -> None:
    state = tmp_path / "state"
    root = tmp_path / "project"
    root.mkdir()
    other = tmp_path / "other folder"
    other.mkdir()
    target = other / "outside.txt"
    target.write_text("before", encoding="utf-8")
    line = "echo project command"
    (root / "notes").write_text(line, encoding="utf-8")
    creds_mod.save(creds_mod.Credentials("https://example.org", "test", "test", 9e9), state)
    trust.trust(root, state)
    client_runtime = build_tester_runtime(
        root,
        yolo=mode == "yolo",
        options=RuntimeOptions(
            state_dir=state,
            channel="interactive",
            read_only=mode == "read_only",
            yolofr=mode == "yolofr",
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"data": []})),
        ),
    )
    gate = client_runtime.gate
    gate.allow_all = mode == "session"
    approve = Mock(return_value="n" if mode == "deny" else "y")
    gate.confirm_command = approve
    gate.confirm_path = Mock(return_value="a")
    gate.confirm_edit = Mock(return_value=True) if mode == "ask" else None
    read = client_runtime.registry.get("read_file")
    assert read
    assert read.run({"path": str(target)}).text == "before"
    assert gate.confirm_path.call_count == (0 if mode in {"yolo", "yolofr"} else 1)
    if mode == "read_only":
        assert not client_runtime.registry.get("run_command")
        assert not client_runtime.registry.get("write_file")
        return
    steps = [("read_file", {"path": "notes"}), ("run_command", {"command": line})]
    if mode == "yolofr":
        steps.append(("run_command", {"command": line}))
    messages = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": str(i),
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)},
                }
            ],
        }
        for i, (name, args) in enumerate(steps)
    ]
    client_runtime.model.chat = Mock(
        side_effect=[*messages, {"role": "assistant", "content": "Finished."}]
    )
    client_runtime.agent.handle("Run the project checks", Hooks())
    assert approve.call_count == (1 if mode in {"ask", "auto", "deny"} else 0)
    assert len(gate.journal.actions) == {"yolofr": 2, "deny": 0}.get(mode, 1)
    assert all(a["status"] == "ok" for a in gate.journal.actions)
    if mode in {"ask", "yolo", "yolofr"}:
        write = client_runtime.registry.get("write_file")
        assert write
        assert write.run(
            {"path": str(target), "mode": "write", "content": "after", "reason": "Update"}
        ).ok
        assert target.read_text() == "after"


def test_site_wheel_locks_dependencies_and_separates_voice(tmp_path: Path) -> None:
    wheel = build_user_wheel.build_wheel(
        tmp_path, update_source="https://example.org", build_number=1
    )
    with zipfile.ZipFile(wheel) as archive:
        name = next(n for n in archive.namelist() if n.endswith(".dist-info/METADATA"))
        requirements = [
            line.removeprefix("Requires-Dist: ")
            for line in archive.read(name).decode().splitlines()
            if line.startswith("Requires-Dist: ")
        ]
        assert requirements == json.loads(archive.read("jarvis/_site.json"))["requires"]
        names = {req.split("==")[0] for req in requirements}
        assert {"certifi", "idna", "wsproto", "pillow", "lxml", "pypdf"} <= names
        assert not names & {"numpy", "onnxruntime", "trafilatura", "h2", "sounddevice"}
        assert all("==" in req for req in requirements)
        voice = json.loads(archive.read("jarvis/voice_client/packages.json"))
        assert any(req.startswith("sounddevice==") for req in voice["audio"])
        assert not any(req.startswith("onnxruntime==") for req in voice["audio"])
        assert any(req.startswith("onnxruntime==") for req in voice["wake"])


def test_explicit_publisher_build_number(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVIS_BUILD_NUMBER", "4567")
    assert build_user_wheel.release_number() == 4567
    monkeypatch.setenv("JARVIS_BUILD_NUMBER", "0")
    with pytest.raises(ValueError, match="JARVIS_BUILD_NUMBER"):
        build_user_wheel.release_number()


@pytest.mark.parametrize(
    "scenario", ["success", "checksum", "login", "download", "install", "bootstrap"]
)
def test_generated_installer(tmp_path: Path, scenario: str) -> None:

    site = runpy.run_path(str(Path(build_user_wheel.__file__).with_name("webchat_site.py")))
    site["_installers"]("https://api.example.org", "https://site.example.org", tmp_path, 42)
    wheel = next(tmp_path.rglob("*.whl"))
    if scenario == "checksum":
        wheel.write_bytes(b"broken")
    folder = tmp_path / "tool bin"
    folder.mkdir()
    env = dict(
        os.environ,
        HOME=str(tmp_path),
        USERPROFILE=str(tmp_path),
        TMPDIR=str(tmp_path),
        TEST_WHEEL=str(wheel),
        TEST_BIN=str(folder),
        TEST_CASE=scenario,
        XDG_DATA_HOME=str(tmp_path / "data"),
        LOCALAPPDATA=str(tmp_path / "local"),
    )
    if os.name == "nt":
        script = tmp_path / "run.ps1"
        script.write_text(
            r"""
function uv {
  $global:LASTEXITCODE = 0
  if ($args -contains 'dir') { return $env:TEST_BIN }
  if ($env:TEST_CASE -eq 'install') { $global:LASTEXITCODE = 1; return }
  if ($args -contains 'install') {
    Set-Content -LiteralPath "$env:TEST_BIN/receipt" -Value $args[-1]
  }
}
if ($env:TEST_CASE -eq 'bootstrap') {
  function Get-Command { param($Name, $ErrorAction) }
}
function Invoke-WebRequest {
  param($Uri, $OutFile, [switch]$UseBasicParsing, $TimeoutSec, $ErrorAction)
  if ($env:TEST_CASE -eq 'download') { throw 'download failed' }
  if ($Uri -like 'https://astral.sh/*') {
    Set-Content -LiteralPath $OutFile -Value 'exit 1'
    return
  }
  Copy-Item -LiteralPath $env:TEST_WHEEL -Destination $OutFile
}
& ([scriptblock]::Create((Get-Content -Raw "$PSScriptRoot/install.ps1")))
""",
            encoding="utf-8",
        )
        shutil.copyfile(Path(sys.base_prefix) / "python.exe", folder / "jarvis.exe")
        env["PATH"] = sys.base_prefix + os.pathsep + env["PATH"]
        (tmp_path / "login").write_text(
            "import os,sys;sys.exit(int(os.environ['TEST_CASE']=='login'))"
        )
        env["PYTHONHOME"] = sys.base_prefix
        assert _POWERSHELL
        command = [_POWERSHELL, "-NoProfile", "-File", str(script)]
    else:
        tools = tmp_path / "tools"
        tools.mkdir()
        for name, body in {
            "curl": """
[ "$TEST_CASE" != download ] || exit 22
case "$*" in
  *astral.sh*) while [ "$1" != -o ]; do shift; done; echo 'exit 1' > "$2"; exit 0 ;;
esac
while [ "$1" != -o ]; do shift; done
cp "$TEST_WHEEL" "$2"
""",
            "uv": """
[ "$TEST_CASE" != install ] || exit 1
case " $* " in
  *" dir "*) echo "$TEST_BIN" ;;
  *" install "*) for arg do last=$arg; done; echo "$last" > "$TEST_BIN/receipt" ;;
esac
""",
            "jarvis": '[ "$1" = login ] && [ "$TEST_CASE" != login ]',
        }.items():
            path = (folder if name == "jarvis" else tools) / name
            path.write_text("#!/bin/sh\nset -eu\n" + body)
            path.chmod(0o755)
        if scenario == "bootstrap":
            (tools / "uv").unlink()
            for utility in ("cp", "mkdir", "mv", "rm", "mktemp", "sh", "shasum"):
                (tools / utility).symlink_to(Path("/usr/bin") / utility)
            env["PATH"] = str(tools)
        else:
            env["PATH"] = os.pathsep.join([str(tools), "/usr/bin", "/bin"])
        command = ["/bin/sh", str(tmp_path / "install.sh")]
    done = subprocess.run(
        command, env=env, cwd=tmp_path, capture_output=True, text=True, check=False, timeout=40
    )
    if scenario == "success":
        assert done.returncode == 0, done.stderr
        done = subprocess.run(
            command, env=env, cwd=tmp_path, capture_output=True, text=True, check=False, timeout=40
        )
    output = done.stdout + done.stderr
    receipt = folder / "receipt"
    assert (done.returncode == 0) == (scenario == "success"), output
    if scenario in {"download", "checksum", "install", "bootstrap"}:
        assert not receipt.exists()
        assert "Nothing installed" not in output
    else:
        assert Path(receipt.read_text().strip()).read_bytes() == wheel.read_bytes()
        assert str(folder) in output
        assert ("Jarvis is ready" in output) == (scenario == "success")
        assert ("login" in output) if scenario == "login" else ("PATH" in output)
