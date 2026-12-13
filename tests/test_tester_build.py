"""Tests for the isolated Jarvis tester wheel, cross-OS helpers, and tester CLI dispatch."""

import io
import zipfile
from typing import TYPE_CHECKING

import build_tester
import check_tester_build
import httpx
import pytest

from jarvis import posixutil
from jarvis.tester import creds as creds_mod
from jarvis.tester import dispatch
from jarvis.tester.chat_cli import run_tester_chat
from jarvis.tester.runtime import RuntimeOptions

if TYPE_CHECKING:
    from pathlib import Path


def test_build_and_isolation_check_pass(tmp_path: Path) -> None:
    wheel = build_tester.build_wheel(tmp_path, server_url="https://example.com/")
    assert wheel.is_file()
    assert wheel.with_suffix(".whl.sha256").is_file()

    # Check baked build_info.py inside wheel.
    with zipfile.ZipFile(wheel) as zf:
        build_info_src = zf.read("jarvis/tester/build_info.py").decode("utf-8")
        assert "TESTER_BUILD: Final[bool] = True" in build_info_src
        assert "DEFAULT_SERVER_URL: Final[str] = 'https://example.com'" in build_info_src

    assert check_tester_build.check(wheel) == []


def test_isolation_check_catches_leaked_owner_module(tmp_path: Path) -> None:
    wheel = build_tester.build_wheel(tmp_path)
    tampered = tmp_path / "tampered.whl"
    with zipfile.ZipFile(wheel) as src, zipfile.ZipFile(tampered, "w") as dst:
        for item in src.infolist():
            dst.writestr(item, src.read(item.filename))
        dst.writestr("jarvis/webchat/server.py", b"# leaked\n")

    errors = check_tester_build.inspect_wheel(tampered)
    assert any("jarvis/webchat/server.py" in e for e in errors)


def test_server_url_validation() -> None:
    assert not build_tester.validate_server_url("")
    assert (
        build_tester.validate_server_url("https://Example.COM/base/") == "https://example.com/base"
    )
    assert build_tester.validate_server_url("http://127.0.0.1:8080") == "http://127.0.0.1:8080"
    with pytest.raises(ValueError, match="https://"):
        build_tester.validate_server_url("http://example.com")
    with pytest.raises(ValueError, match="canonical"):
        build_tester.validate_server_url("https://user:pw@example.com")


def test_tester_dispatch_commands_and_agent_format(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))

    assert dispatch.main(["status", "--agent"]) == 0
    out = capsys.readouterr().out
    assert '"command": "status"' in out
    assert '"ok": true' in out

    assert dispatch.main(["tools", "--agent"]) == 0
    tools_out = capsys.readouterr().out
    assert '"artifact_create"' in tools_out
    assert '"run_command"' in tools_out

    assert dispatch.main(["login", "--agent"]) == 2
    login_out = capsys.readouterr().out
    assert '"ok": false' in login_out

    assert dispatch.main(["help"]) == 0
    help_out = capsys.readouterr().out
    assert "login" in help_out
    assert "spotify-login" not in help_out


def test_tester_chat_repl_handles_slash_commands_and_chat(tmp_path: Path) -> None:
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
        if req.url.path == "/gateway/v1/models":
            return httpx.Response(200, json={"data": [{"id": "m1", "status": {"value": "loaded"}}]})
        if req.url.path == "/gateway/v1/chat/completions":
            return httpx.Response(
                200, json={"choices": [{"message": {"role": "assistant", "content": "hi back"}}]}
            )
        return httpx.Response(404)

    inputs = iter(["y", "/help", "/usage", "/status", "/clear", "hello", "/exit"])
    out = io.StringIO()
    err = io.StringIO()
    opts = RuntimeOptions(
        state_dir=state,
        prompt=lambda _q: next(inputs),
        stream=err,
        transport=httpx.MockTransport(handler),
    )
    code = run_tester_chat(
        folder=project,
        options=opts,
        out=out,
        prompt=lambda _q: next(inputs),
    )
    assert code == 0
    text = out.getvalue()
    assert "/usage" in text
    assert "Tier: T1" in text
    assert "Started a new local conversation." in text
    assert "hi back" in text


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
