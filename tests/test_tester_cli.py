"""Tester remote CLI mode: creds, trust, gates, gateway client, and CLI commands (ADR 0061)."""

import argparse
import io
import json
import os
import stat
import sys
import threading
from pathlib import Path
from typing import TYPE_CHECKING, override
from unittest.mock import Mock

import httpx
import pytest
from prompt_toolkit.data_structures import Size

from jarvis import cli as user_cli
from jarvis import config, paths
from jarvis.agent import Agent, Hooks
from jarvis.artifacts import ArtifactOps
from jarvis.audit import AuditLog
from jarvis.cli.commands import dispatch
from jarvis.client import build_info, instructions, trust
from jarvis.client import client as remote_client
from jarvis.client import creds as creds_mod
from jarvis.client import gate as client_gate
from jarvis.client.acp import GatewayAcpServer
from jarvis.client.cli import CliContext, cmd_login, cmd_logout, cmd_server, cmd_trust, cmd_usage
from jarvis.client.client import (
    WARNING_HEADER,
    GatewayError,
    GatewayModel,
    RemoteWorkspaceClient,
    TokenSession,
    format_local_reset,
    format_usage_lines,
    get_usage,
    logout_device,
    poll_device_token,
    start_device_login,
)
from jarvis.client.gate import (
    YOLO_WARNING,
    CommandGate,
    TrustPrompt,
    ensure_folder_trusted,
    file_operations,
    format_size,
    run_local_command,
    shell_operation,
)
from jarvis.client.recovery import Journal
from jarvis.client.runtime import (
    RuntimeOptions,
    build_tester_runtime,
    run_tester_ask,
)
from jarvis.client.runtime import TesterRuntime as ClientRuntime
from jarvis.client.runtime import tester_status_lines as status_lines
from jarvis.client.runtime import tester_usage_lines as usage_lines
from jarvis.client.spotify import spotify_operations
from jarvis.memory import Conversation, Turn
from jarvis.model import Delta, Thinking
from jarvis.operations import Result
from jarvis.policy import Origin
from jarvis.tui.app import TuiOptions, run_tui
from jarvis.tui.composer import SLASH_COMMANDS, list_project_files
from jarvis.tui.console import TuiConsole
from jarvis.tui.footer import StatusInfo
from jarvis.tui.frames import FrameOutput
from jarvis.tui.sessions import SessionStore, infer_title, title_context
from jarvis.voice_client import VoiceClientError

if TYPE_CHECKING:
    from collections.abc import Iterator

    from rich.console import RenderableType


class FakeGateway:
    """In-memory mock gateway covering device auth, chat, usage, and workspace CRUD."""

    def __init__(self) -> None:
        self.polls = 0
        self.chat_calls = 0
        self.requests: list[httpx.Request] = []
        self.refresh_calls = 0
        self.files: dict[str, str] = {}

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _device_token(self, body: dict[str, object]) -> httpx.Response:
        if body["grant_type"] == "refresh_token":
            self.refresh_calls += 1
            assert body["refresh_token"] == "ref-1"
            return httpx.Response(
                200,
                json={"access_token": "acc-2", "refresh_token": "ref-2", "expires_in": 3600},
            )
        self.polls += 1
        if self.polls == 1:
            return httpx.Response(400, json={"error": "authorization_pending"})
        return httpx.Response(
            200,
            json={"access_token": "acc-1", "refresh_token": "ref-1", "expires_in": 3600},
        )

    def _chat(self, req: httpx.Request) -> httpx.Response:
        self.chat_calls += 1
        self.requests.append(req)
        if req.headers.get("Authorization") == "Bearer acc-1":
            return httpx.Response(401, json={"error": {"code": "invalid_token"}})
        body = json.loads(req.content)
        if body.get("messages", [{}])[-1].get("content") == "trigger-429":
            return httpx.Response(
                429,
                json={
                    "error": {
                        "code": "rate_limit",
                        "message": "Five-hour token limit reached.",
                        "resets_at": 1_800_000_000,
                    }
                },
            )
        if body.get("stream"):
            sse = (
                'data: {"choices":[{"delta":{"reasoning_content":"hmm"}}]}\n'
                'data: {"choices":[{"delta":{"content":"Hello "}}]}\n'
                'data: {"choices":[{"delta":{"content":"stream"},"finish_reason":"stop"}]}\n'
                "data: [DONE]\n"
            )
            return httpx.Response(
                200,
                content=sse.encode("utf-8"),
                headers={
                    "Content-Type": "text/event-stream",
                    WARNING_HEADER: "five_hours at 80%",
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2},
            },
            headers={WARNING_HEADER: "five_hours at 80%"},
        )

    def _workspace(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path in {"/gateway/v1/workspace/create", "/gateway/v1/workspace/update"}:
            body = json.loads(req.content)
            self.files[body["path"]] = body["content"]
            return httpx.Response(200, json={"path": body["path"], "size": len(body["content"])})
        if path == "/gateway/v1/workspace/file":
            rel = req.url.params["path"]
            return httpx.Response(
                200,
                json={
                    "path": rel,
                    "content": self.files[rel],
                    "binary": False,
                    "revision": "b" * 64,
                    "truncated": False,
                    "conditional_delete": True,
                },
            )
        if path == "/gateway/v1/workspace/files":
            prefix = req.url.params.get("path", "")
            entries = [
                {"kind": "file", "path": p, "name": p.rsplit("/", 1)[-1], "size": len(c)}
                for p, c in sorted(self.files.items())
                if not prefix or p.startswith(prefix + "/")
            ]
            return httpx.Response(200, json={"entries": entries})
        if path == "/gateway/v1/workspace/delete-if-current":
            body = json.loads(req.content)
            self.files.pop(body["path"], None)
            return httpx.Response(200, json={"deleted": body["path"]})
        return httpx.Response(404)

    def _handle(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path.startswith("/gateway/v1/workspace/"):
            return self._workspace(req)
        if path == "/gateway/v1/chat/completions":
            return self._chat(req)
        if path == "/device/token":
            return self._device_token(json.loads(req.content))
        static: dict[str, object] = {
            "/device/start": {
                "device_code": "dev-code-1",
                "user_code": "ABCD-EFGH",
                "verification_uri": "https://example.com/device",
                "verification_uri_complete": "https://example.com/device?code=ABCD-EFGH",
                "expires_in": 300,
                "interval": 1,
            },
            "/device/logout": {},
            "/gateway/v1/models": {
                "data": [
                    {
                        "id": "demo-model",
                        "status": {"value": "loaded"},
                        "context_length": 65536,
                        "vision": False,
                    }
                ]
            },
            "/gateway/v1/usage": {
                "tier": "T1",
                "paused": False,
                "five_hours": {"used": 500_000, "limit": 1_000_000, "resets_at": 1_800_000_000},
                "week": {"used": 2_000_000, "limit": 12_000_000, "resets_at": 1_800_500_000},
                "upload": {"used": 100_000, "limit": 2_000_000_000, "resets_at": 1_800_003_600},
                "download": {"used": 0, "limit": 10_000_000_000, "resets_at": None},
            },
        }
        if path in static:
            return httpx.Response(200, json=static[path])
        return httpx.Response(404)


def test_creds_validation_and_private_storage(tmp_path: Path) -> None:
    assert creds_mod.normalize_server_url("https://Example.COM/base/") == "https://example.com/base"
    assert creds_mod.normalize_server_url("http://127.0.0.1:8765/") == "http://127.0.0.1:8765"
    for bad in (
        "http://example.com",
        "ftp://example.com",
        "https://user:pass@example.com",
        "https://example.com?a=1",
        "https://example.com#frag",
        "not-a-url",
    ):
        with pytest.raises(ValueError, match="address"):
            creds_mod.normalize_server_url(bad)

    saved = creds_mod.Credentials(
        server="https://example.com",
        access_token="acc-1",
        refresh_token="ref-1",
        expires_at=9_999_999_999.0,
    )
    path = creds_mod.save(saved, state_dir=tmp_path)
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert creds_mod.load(state_dir=tmp_path) == saved
    assert creds_mod.clear(state_dir=tmp_path) is True
    assert creds_mod.clear(state_dir=tmp_path) is False
    assert creds_mod.load(state_dir=tmp_path) is None


def test_trust_store_and_folder_prompt(tmp_path: Path) -> None:
    state = tmp_path / "state"
    project = tmp_path / "proj"
    project.mkdir()
    audit = AuditLog(state / "audit.jsonl")

    assert not trust.is_trusted(project, state_dir=state)
    buf = io.StringIO()
    io_no = TrustPrompt(prompt=lambda _q: "n", stream=buf, audit=audit, state_dir=state)
    assert ensure_folder_trusted(project, yolo=False, io=io_no) is False
    assert not trust.is_trusted(project, state_dir=state)

    io_yes = TrustPrompt(prompt=lambda _q: "y", stream=buf, audit=audit, state_dir=state)
    assert ensure_folder_trusted(project, yolo=False, io=io_yes) is True
    assert trust.is_trusted(project, state_dir=state)
    assert trust.trusted_paths(state_dir=state) == [trust.normalize_folder(project)]

    # Already trusted skips the prompt.
    io_fail = TrustPrompt(
        prompt=lambda _q: (_ for _ in ()).throw(AssertionError("should not prompt")),
        stream=buf,
        audit=audit,
        state_dir=state,
    )
    assert ensure_folder_trusted(project, yolo=False, io=io_fail) is True
    assert trust.untrust(project, state_dir=state) is True
    assert trust.untrust(project, state_dir=state) is False

    # --yolo skips prompt, prints visible warning, and logs in audit.
    yolo_buf = io.StringIO()
    io_yolo = TrustPrompt(prompt=io_fail.prompt, stream=yolo_buf, audit=audit, state_dir=state)
    assert ensure_folder_trusted(project, yolo=True, io=io_yolo) is True
    assert YOLO_WARNING in yolo_buf.getvalue()
    events = [
        json.loads(line)["event"] for line in (state / "audit.jsonl").read_text().splitlines()
    ]
    assert "tester_yolo_session" in events


def test_command_gate_y_a_n_and_yolo(tmp_path: Path) -> None:
    audit = AuditLog(tmp_path / "audit.jsonl")
    answers = iter(["n", "y", "a"])
    buf = io.StringIO()
    gate = CommandGate(prompt=lambda _q: next(answers), stream=buf, audit=audit)

    assert gate.approve("echo 1") is False
    assert gate.approve("echo 2") is True
    assert gate.approve("echo 3") is True
    # Session-wide allow_all is now active: no prompt consumed.
    assert gate.approve("echo 4") is True

    yolo_gate = CommandGate(
        yolo=True,
        prompt=lambda _q: (_ for _ in ()).throw(AssertionError("yolo must not prompt")),
        audit=audit,
    )
    assert yolo_gate.approve("echo yolo") is True
    events = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert any(e["event"] == "tester_yolo_command" and e["command"] == "echo yolo" for e in events)
    assert any(e["event"] == "tester_command_refused" for e in events)


def test_local_file_and_shell_operations(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    written: list[tuple[str, int]] = []
    ops = {
        op.name: op
        for op in file_operations(
            project, on_written=lambda p, n: written.append((p.as_posix(), n))
        )
    }

    res = ops["write_file"].run({"path": "sub/hello.txt", "content": "hello world\nline two\n"})
    assert res.ok
    assert written == [("sub/hello.txt", 21)]
    assert ops["read_file"].run({"path": "sub/hello.txt"}).text == "hello world\nline two\n"
    assert "sub/hello.txt" in ops["list_files"].run({"path": "sub"}).text
    assert "sub/hello.txt:2: line two" in ops["search_files"].run({"query": "LINE TWO"}).text

    # Traversal and symlink refusals.
    assert not ops["write_file"].run({"path": "../escape.txt", "content": "x"}).ok
    outside = tmp_path / "secret.txt"
    outside.write_text("secret", encoding="utf-8")
    (project / "link.txt").symlink_to(outside)
    assert not ops["read_file"].run({"path": "link.txt"}).ok

    # Shell operation with gate and timeout.
    gate = CommandGate(prompt=lambda _q: "y", stream=io.StringIO())
    sh = shell_operation(project, gate, timeout_s=5)
    ran = sh.run({"command": "echo hi-tester"})
    assert ran.ok
    assert "hi-tester" in ran.text
    assert not run_local_command("", project).ok
    assert format_size(500) == "500 bytes"
    assert format_size(2_500) == "2.5 KB"
    assert format_size(2_500_000) == "2.50 MB"


def test_gateway_login_refresh_429_and_warning(tmp_path: Path) -> None:
    state = tmp_path / "state"
    gw = FakeGateway()
    transport = gw.transport()
    started = start_device_login("https://example.com", transport=transport)
    assert started.user_code == "ABCD-EFGH"
    creds = poll_device_token(
        "https://example.com", started, sleep=lambda _s: None, transport=transport
    )
    creds_mod.save(creds, state_dir=state)

    warnings: list[str] = []
    session = TokenSession(creds, state_dir=state, transport=transport)
    model = GatewayModel(session, on_warning=warnings.append)
    assert model.is_loaded() is True

    # First chat gets 401 -> refreshes once, saves rotated refresh token ref-2, gets warning.
    ans = model.chat([{"role": "user", "content": "hi"}], [])
    assert ans["content"] == "ok"
    assert gw.refresh_calls == 1
    persisted = creds_mod.load(state_dir=state)
    assert persisted is not None
    assert persisted.refresh_token == "ref-2"
    assert warnings == ["Usage warning: five_hours at 80%"]

    # Streaming delivers deltas and does NOT duplicate the same warning.
    deltas: list[Delta] = []
    streamed = model.chat(
        [{"role": "user", "content": "hi"}],
        [],
        on_delta=deltas.append,
        thinking=Thinking("low", 256),
    )
    assert streamed["content"] == "Hello stream"
    assert streamed["reasoning_content"] == "hmm"
    assert len(warnings) == 1

    # 429 is NEVER retried and includes local clock time.
    before_429 = gw.chat_calls
    with pytest.raises(GatewayError) as caught:
        model.chat([{"role": "user", "content": "trigger-429"}], [])
    assert gw.chat_calls == before_429 + 1
    assert caught.value.status == 429
    assert format_local_reset(1_800_000_000) in str(caught.value)
    assert logout_device(persisted, transport=transport) is True


def test_gateway_usage_and_remote_workspace_artifacts(tmp_path: Path) -> None:
    gw = FakeGateway()
    creds = creds_mod.Credentials(
        server="https://example.com",
        access_token="acc-2",
        refresh_token="ref-2",
        expires_at=9_999_999_999.0,
    )
    session = TokenSession(creds, state_dir=tmp_path, transport=gw.transport())

    usage = get_usage(session)
    joined = "\n".join(format_usage_lines(usage))
    assert "Tier: T1" in joined
    assert "5-hour" in joined
    assert "Weekly" in joined
    assert "Uploads/h" in joined
    assert "Downl./h" in joined

    ws = RemoteWorkspaceClient(session)
    art_ops = {op.name: op for op in ArtifactOps(ws).operations()}
    assert (
        art_ops["artifact_create"]
        .run({"title": "Study", "category": "research", "kind": "markdown", "content": "# Study\n"})
        .ok
    )
    assert "artifacts/research/study.md" in art_ops["artifact_list"].run({}).text
    ops = {op.name: op for op in ws.workspace_operations()}
    assert ops["workspace_read"].run({"path": "artifacts/research/study.md"}).ok
    assert (
        art_ops["artifact_update"]
        .run({"path": "artifacts/research/study.md", "content": "# Study v2\n"})
        .ok
    )
    assert ops["workspace_read"].run({"path": "artifacts/research/study.md"}).text == "# Study v2\n"
    assert art_ops["artifact_delete"].run({"path": "artifacts/research/study.md"}).ok


def test_cli_commands_and_tester_parser_filtering(tmp_path: Path) -> None:
    state = tmp_path / "state"
    project = tmp_path / "proj"
    project.mkdir()
    gw = FakeGateway()
    gw.polls = 1  # approve on first poll
    transport = gw.transport()

    buf = io.StringIO()
    ctx = CliContext(state_dir=state, stream=buf, transport=transport, sleep=lambda _s: None)

    assert cmd_login(argparse.Namespace(server="https://example.com"), ctx=ctx) == 0
    assert "ABCD-EFGH" in buf.getvalue()

    usage_args = argparse.Namespace()
    assert cmd_usage(usage_args, ctx=ctx) == 0
    assert usage_args.usage_answer["tier"] == "T1"

    opts = RuntimeOptions(
        state_dir=state,
        prompt=lambda _q: "y",
        stream=io.StringIO(),
        transport=transport,
    )
    assert run_tester_ask("hello", folder=project, options=opts) == 0

    trust_args = argparse.Namespace(remove=None)
    assert cmd_trust(trust_args, ctx=ctx) == 0
    assert trust.normalize_folder(project) in trust_args.trust_answer["folders"]

    rm_args = argparse.Namespace(remove=str(project))
    assert cmd_trust(rm_args, ctx=ctx) == 0
    assert rm_args.trust_answer["folders"] == []

    rt = build_tester_runtime(project, yolo=True, options=opts)
    tool_names = set(rt.registry.names())
    assert {"list_files", "read_file", "search_files", "write_file", "run_command", "web_read"} <= (
        tool_names
    )
    assert {"artifact_create", "workspace_list", "spotify_play"} <= tool_names
    assert not any(n.startswith("pc_") for n in tool_names)

    out_args = argparse.Namespace()
    assert cmd_logout(out_args, ctx=ctx) == 0
    assert out_args.logout_answer["signed_out"] is True

    assert any(name == "/usage" for name, _ in SLASH_COMMANDS)

    user_help = user_cli.build_parser().format_help()
    assert "login" in user_help
    assert "usage" in user_help
    assert "server" in user_help
    assert "spotify" in user_help
    assert "spotify-login" not in user_help
    assert "speech-test" not in user_help
    assert "pc-audio" not in user_help


def test_command_and_listings_keep_outside_provenance(tmp_path: Path) -> None:
    assert run_local_command("echo test", tmp_path).origin == Origin.SHELL
    (tmp_path / "file").touch()
    local = {op.name: op for op in file_operations(tmp_path)}
    assert local["list_files"].run({}).origin == Origin.FILE
    gateway = FakeGateway()
    session = TokenSession(
        creds_mod.Credentials("https://example.com", "acc-2", "ref-2", 9e9),
        transport=gateway.transport(),
    )
    workspace = RemoteWorkspaceClient(session)
    workspace.create_file("artifacts/notes/file.md", "one")
    remote = {op.name: op for op in workspace.workspace_operations()}
    artifacts = {op.name: op for op in ArtifactOps(workspace).operations()}
    assert remote["workspace_list"].run({"path": "artifacts/notes"}).origin == Origin.FILE
    assert artifacts["artifact_list"].run({}).origin == Origin.FILE


def test_terminal_control_characters_cannot_hide_command_or_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = io.StringIO()
    command = "echo one\rsecond\x1b[2K"
    gate = CommandGate(prompt=lambda _: "n", stream=out)
    assert not gate.approve(command)
    assert "\r" not in out.getvalue()
    assert "\x1b" not in out.getvalue()
    assert "second" in out.getvalue()
    trust.trust(tmp_path / "text\x1b[2K")
    assert cmd_trust(argparse.Namespace()) == 0
    assert "\x1b" not in capsys.readouterr().out


@pytest.mark.parametrize("configured", [False, True])
def test_login_uses_server_without_prompting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, configured: bool
) -> None:
    gateway = FakeGateway()
    gateway.polls = 1
    ctx = CliContext(
        state_dir=tmp_path,
        config_file=tmp_path / "config.toml",
        transport=gateway.transport(),
        sleep=lambda _: None,
        prompt=lambda _: pytest.fail("unexpected URL prompt"),
    )
    monkeypatch.setattr(build_info, "DEFAULT_SERVER_URL", "https://example.com")
    parser = user_cli.build_parser()
    if configured:
        assert (
            cmd_server(parser.parse_args(["server", "https://custom.example.com/"]), ctx=ctx) == 0
        )
    expected = "https://custom.example.com" if configured else "https://example.com"
    assert cmd_login(parser.parse_args(["login"]), ctx=ctx) == 0
    saved = creds_mod.load(state_dir=tmp_path)
    assert saved
    assert saved.server == expected
    assert cmd_server(parser.parse_args(["server", "--reset"]), ctx=ctx) == 0
    status = parser.parse_args(["server"])
    assert cmd_server(status, ctx=ctx) == 0
    assert status.server_answer["source"] == "default"
    assert status.server_answer["server"] == "https://example.com"


@pytest.fixture
def signed_client(tmp_path: Path) -> CliContext:
    creds_mod.save(
        creds_mod.Credentials("https://example.com", "acc-2", "ref-2", 9e9), state_dir=tmp_path
    )
    return CliContext(
        state_dir=tmp_path,
        transport=FakeGateway().transport(),
        prompt=lambda _: pytest.fail("unexpected prompt"),
    )


def test_inline_session_and_slash_commands(
    tmp_path: Path, signed_client: CliContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    output = io.StringIO()
    lines = iter(
        [
            "y",
            "",
            "/help",
            "/status",
            "/usage",
            "/model",
            "1",
            "/wake on",
            "/wake off",
            "/trust",
            "/effort bad",
            "/effort high",
            "/spotify",
            "/bogus",
            "!echo forbidden",
            "n",
            "test message",
            "/clear",
            "/resume",
            "1",
            "/quit",
        ]
    )
    opts = TuiOptions(
        folder=tmp_path,
        state_dir=tmp_path,
        transport=signed_client.transport,
        console=TuiConsole(file=output),
        prompt_fn=lambda _: next(lines),
        no_voice=True,
    )
    assert run_tui(opts) == 0
    shown = output.getvalue()
    for expected in [
        "demo-model",
        "/resume",
        "Voice is disabled",
        "Command refused",
        "Effort set to high",
        "Unknown command",
        "Resumed session",
    ]:
        assert expected in shown
    assert "\x1b" not in shown
    latest = SessionStore(tmp_path / "sessions").latest(cwd=tmp_path)
    assert latest
    assert latest.turns == 1
    assert latest.preview == "test message"


def test_editor_session_streams_gateway_reply(tmp_path: Path, signed_client: CliContext) -> None:
    out = io.StringIO()
    server = GatewayAcpServer(stdout=out, state_dir=tmp_path, transport=signed_client.transport)
    server.handle_message({"id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)}})
    sid = json.loads(out.getvalue())["result"]["sessionId"]
    for i, (target, prompt) in enumerate(
        [("missing", "test"), (sid, []), (sid, [{"type": "text", "text": "hello"}])], 2
    ):
        server.handle_message(
            {"id": i, "method": "session/prompt", "params": {"sessionId": target, "prompt": prompt}}
        )
    _, unknown, empty, *updates, done = map(json.loads, out.getvalue().splitlines())
    assert unknown["error"]["code"] == -32002
    assert unknown["error"]["data"] == {"sessionId": "missing"}
    assert empty["error"]["code"] == -32602
    assert done == {"id": 4, "jsonrpc": "2.0", "result": {"stopReason": "end_turn"}}
    assert all(u["params"]["sessionId"] == sid for u in updates)
    assert "".join(u["params"]["update"]["content"]["text"] for u in updates) == "Hello stream"


def test_signed_client_commands(
    tmp_path: Path, signed_client: CliContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    parser = user_cli.build_parser()
    trust.trust(tmp_path, state_dir=tmp_path)
    monkeypatch.setattr("sys.stdin", io.StringIO("from pipe"))
    for argv, key, value in [
        (["status"], "model", "demo-model"),
        (["model"], "read_only", True),
        (["--folder", str(tmp_path), "-p"], "server", "https://example.com"),
    ]:
        args = parser.parse_args(argv)
        assert dispatch(args, parser, ctx=signed_client) == 0
        assert getattr(args, f"{args.command or 'print'}_answer")[key] == value


@pytest.mark.parametrize(
    ("command", "key", "code"),
    [
        ("server", "source", 0),
        ("status", "signed_in", 0),
        ("model", "signed_in", 1),
        ("doctor", "checks", 1),
        ("tools", "tools", 0),
        ("wake", "available", 1),
        ("login", "error", 2),
        ("acp", "error", 2),
        ("listen", "error", 2),
        ("update", "instruction", 0),
        ("uninstall", "purged", 0),
    ],
)
def test_client_agent_envelope(
    command: str, key: str, code: int, capsys: pytest.CaptureFixture[str]
) -> None:
    assert user_cli.main([command, "--agent"]) == code
    captured = capsys.readouterr()
    assert not captured.err
    (line,) = captured.out.splitlines()
    data = json.loads(line)
    assert data["command"] == command
    assert data["exit"] == code
    assert data["ok"] is (code == 0)
    assert key in data


@pytest.mark.parametrize("word", ["chat", "ask"])
def test_removed_commands_are_valid_prompt_text(
    word: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO())
    assert user_cli.main(["--agent", "--yolo", "-p", word]) == 2
    response = json.loads(capsys.readouterr().out)
    assert response["command"] == "print"
    assert "login" in response["error"]
    assert user_cli.main([word]) == 2
    assert "Tip:" in capsys.readouterr().err


@pytest.mark.usefixtures("signed_client")
def test_conversations_are_separate_and_effort_reaches_the_model(tmp_path: Path) -> None:
    requests: list[dict[str, object]] = []
    gateway = FakeGateway()

    def handle(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/completions"):
            requests.append(json.loads(req.content))
        return gateway.transport().handle_request(req)

    def run(folder: Path, commands: list[str], *, resume: bool = False) -> None:
        commands_in = iter(commands)
        opts = TuiOptions(
            folder=folder,
            state_dir=tmp_path,
            continue_last=resume,
            effort="medium",
            transport=httpx.MockTransport(handle),
            console=TuiConsole(file=io.StringIO()),
            prompt_fn=lambda _: next(commands_in),
        )
        assert run_tui(opts) == 0

    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    run(first, ["y", "private detail", "/effort high", "another request", "/exit"])
    run(second, ["y", "new project", "/exit"], resume=True)
    run(first, ["continue here", "/exit"], resume=True)
    titles = [r for r in requests if not r.get("stream")]
    assert len(titles) == 2
    assert "private detail" in str(titles[0]["messages"])
    assert "private detail" not in str(titles[1]["messages"])
    assert "new project" in str(titles[1]["messages"])
    requests = [r for r in requests if r.get("stream")]
    assert len(requests) == 4
    assert requests[0]["tool_choice"] == "auto"
    assert "private detail" not in str(requests[2]["messages"])
    assert "private detail" in str(requests[3]["messages"])
    assert "new project" not in str(requests[3]["messages"])
    assert [r["reasoning_effort"] for r in requests] == ["medium", "high", "medium", "medium"]


@pytest.mark.usefixtures("signed_client")
def test_gateway_spotify_actions_and_cli(tmp_path: Path) -> None:
    sent: list[tuple[str, object]] = []

    def handle(req: httpx.Request) -> httpx.Response:
        action = req.url.path.rsplit("/", 1)[-1]
        sent.append((action, json.loads(req.content) if req.content else None))
        return httpx.Response(
            200,
            json={
                "status": {"configured": True, "linked": True},
                "connect": {"url": "https://example.com/spotify/cli", "expires_in": 300},
                "disconnect": {"linked": False},
                "action": {"ok": True, "text": "Paused", "origin": Origin.SPOTIFY.value},
            }[action],
        )

    ctx = CliContext(state_dir=tmp_path, transport=httpx.MockTransport(handle))
    parser = user_cli.build_parser()
    for action, key, value in [
        ("status", "linked", True),
        ("login", "expires_in", 300),
        ("logout", "disconnected", True),
    ]:
        args = parser.parse_args(["spotify", action])
        assert dispatch(args, parser, ctx=ctx) == 0
        assert args.spotify_answer[key] == value
    runtime = build_tester_runtime(
        tmp_path, options=RuntimeOptions(state_dir=tmp_path, transport=ctx.transport)
    )
    ops = {op.name: op for op in spotify_operations(runtime.spotify)}
    result = ops["spotify_pause"].run({})
    assert result.origin == Origin.SPOTIFY
    assert result.text == "Paused"
    assert sent == [
        ("status", None),
        ("connect", {}),
        ("disconnect", {}),
        ("action", {"op": "spotify_pause", "args": {}}),
    ]


@pytest.mark.parametrize(
    "args", [["server", "http://remote.example"], ["server", "https://example.com", "--reset"]]
)
def test_bad_server_setting_preserves_config(args: list[str], tmp_path: Path) -> None:
    target = tmp_path / "config.toml"
    target.write_bytes(b'[client]\nserver_url="https://test.example"\n')
    original = target.read_bytes()
    assert (
        cmd_server(user_cli.build_parser().parse_args(args), ctx=CliContext(config_file=target))
        == 2
    )
    assert target.read_bytes() == original


def test_listen_and_wake_commands(
    signed_client: CliContext,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    parser = user_cli.build_parser()
    trust.trust(tmp_path, state_dir=tmp_path)
    client = Mock()
    client.return_value.running = False
    speaker = Mock()
    monkeypatch.setattr("jarvis.cli.commands.WakeClient", client)
    monkeypatch.setattr("jarvis.cli.commands.speak_text", speaker)

    def heard() -> None:
        callbacks = client.call_args.args[1]
        callbacks.on_wake("hello")
        callbacks.on_final("test message")
        callbacks.on_error("interrupted")

    client.return_value.start.side_effect = heard
    for options in [["--no-speak"], []]:
        args = parser.parse_args(["--folder", str(tmp_path), "listen", *options])
        assert dispatch(args, parser, ctx=signed_client) == 0
        captured = capsys.readouterr()
        assert "Jarvis: ok" in captured.out
        assert "interrupted" in captured.err
        assert speaker.call_count == int(not options)
    assert client.return_value.stop.call_count == 2
    monkeypatch.setattr(
        "jarvis.cli.commands.fetch_wake_info", lambda _: {"available": True, "phrases": ["hello"]}
    )
    monkeypatch.setattr("jarvis.cli.commands.ensure_vad_model", lambda _: tmp_path)
    for action in ["status", "test"]:
        args = parser.parse_args(["wake", action])
        assert dispatch(args, parser, ctx=signed_client) == 0
        assert args.wake_answer["available"]
        assert args.wake_answer.get("vad_verified", False) == (action == "test")


def test_inline_voice_and_mode_controls(
    signed_client: CliContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trust.trust(tmp_path, state_dir=tmp_path)
    wake = Mock()
    ptt = Mock()
    composer = Mock()
    speaker = Mock()
    monkeypatch.setattr("jarvis.tui.app.WakeClient", wake)
    monkeypatch.setattr("jarvis.tui.app.PushToTalkSession", ptt)
    monkeypatch.setattr("jarvis.tui.app.Composer", composer)
    monkeypatch.setattr("jarvis.tui.app.speak_text", speaker)
    ptt.return_value.finish.return_value = "dictated"
    wake.return_value.start.side_effect = lambda: wake.call_args.args[1].on_final("spoken")
    commands = iter(["/wake on", "/wake", "/wake off", "!echo approved", None])

    def prompt(*, prefill: str) -> str | None:
        assert not prefill
        line = next(commands)
        if line == "!echo approved":
            controls = composer.call_args.kwargs
            assert controls["on_ptt_toggle"]() is None
            status = composer.call_args.args[1]
            assert not status.ptt_recording
            assert "Preparing" in status.notice
            assert controls["on_ptt_toggle"]() is None
            ptt.return_value.cancel.assert_called_once()
            assert controls["on_ptt_toggle"]() is None
            ptt.call_args.kwargs["on_recording"]()
            assert status.ptt_recording
            assert controls["on_ptt_toggle"]() == "dictated"
            for _ in range(3):  # Ask, Auto-accept edits, Plan, then YOLO.
                composer.call_args.args[1].mode = controls["on_cycle_mode"]()
        return line

    composer.return_value.prompt.side_effect = prompt
    output = io.StringIO()
    opts = TuiOptions(
        folder=tmp_path,
        state_dir=tmp_path,
        transport=signed_client.transport,
        listen=True,
        console=TuiConsole(file=output),
    )
    assert run_tui(opts) == 0
    wake.return_value.stop.assert_called_once()
    speaker.assert_called_once()
    assert speaker.call_args.args[1] == "Hello stream"
    assert "already active" in output.getvalue()
    assert "approved" in output.getvalue()


def test_interactive_ask_checks_edits_independently_of_shell_approval(
    signed_client: CliContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trust.trust(tmp_path, state_dir=tmp_path)
    responses = iter(["n", "y", "n"])
    prompts: list[str] = []
    composer = Mock()
    monkeypatch.setattr("jarvis.tui.app.Composer", composer)
    runtime = build_tester_runtime(
        tmp_path, options=RuntimeOptions(state_dir=tmp_path, transport=signed_client.transport)
    )
    monkeypatch.setattr("jarvis.tui.app.build_tester_runtime", Mock(return_value=runtime))

    def choose(title: str, *_args: object, **_kwargs: object) -> str:
        prompts.append(title)
        return next(responses)

    monkeypatch.setattr("jarvis.tui.app.pick_one", choose)

    def check(*, prefill: str) -> None:
        assert not prefill
        write = runtime.registry.get("write_file")
        assert write is not None
        args = {"path": "sample.txt", "content": "updated"}
        assert not write.run(args).ok
        assert not (tmp_path / "sample.txt").exists()
        assert write.run(args).ok
        assert (tmp_path / "sample.txt").read_text() == "updated"
        create = runtime.registry.get("artifact_create")
        assert create is not None
        assert not create.run(
            {"category": "notes", "title": "Draft", "kind": "markdown", "content": "test"}
        ).ok
        assert "Draft" in prompts[-1]
        composer.call_args.kwargs["on_cycle_mode"]()
        assert write.run({"path": "auto.txt", "content": "auto"}).ok
        assert not runtime.gate.yolo
        assert len(prompts) == 3

    composer.return_value.prompt.side_effect = check
    assert (
        run_tui(
            TuiOptions(
                folder=tmp_path,
                state_dir=tmp_path,
                transport=signed_client.transport,
                console=TuiConsole(file=io.StringIO()),
            )
        )
        == 0
    )


def test_inline_profile_commands_and_resume(
    tmp_path: Path, signed_client: CliContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    trust.trust(tmp_path, state_dir=tmp_path)
    trust.trust(tmp_path)
    spotify = Mock()
    spotify.status.side_effect = [
        Mock(configured=True, linked=True),
        Mock(configured=False, linked=False),
        Mock(configured=True, linked=False),
        Mock(configured=True, linked=True),
    ]
    spotify.connect.return_value = ("https://example.com/connect", 300)
    monkeypatch.setattr("jarvis.client.runtime.GatewaySpotifyClient", Mock(return_value=spotify))
    out = io.StringIO()
    store = SessionStore(tmp_path / "sessions")

    def inputs() -> Iterator[str]:
        yield from [
            "/resume",
            "/resume missing",
            "/trust",
            "/effort",
            "high",
            "/spotify",
            "/spotify status",
            "/spotify status",
            "/spotify login",
            "/spotify logout",
            "/spotify wrong",
            "first turn",
        ]
        saved = store.latest(cwd=tmp_path)
        assert saved is not None
        yield "/clear"
        yield f"/resume {saved.session_id}"
        yield "second turn"
        raise EOFError

    lines = inputs()
    opts = TuiOptions(
        folder=tmp_path,
        state_dir=tmp_path,
        transport=signed_client.transport,
        prompt_fn=lambda _: next(lines),
        console=TuiConsole(file=out),
    )
    assert run_tui(opts) == 0
    [session] = store.list_sessions(cwd=tmp_path)
    assert session.turns == 2
    assert session.preview == "first turn"
    spotify.disconnect.assert_called_once()
    for line in [
        "No saved sessions",
        "not found",
        "Resumed session",
        "not configured",
        "Spotify not connected",
        "Spotify connected",
        "example.com/connect",
        "Spotify disconnected",
        "Usage: /spotify",
    ]:
        assert line in out.getvalue()


def test_cli_session_cleanup_and_stdio(
    tmp_path: Path,
    signed_client: CliContext,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    parser = user_cli.build_parser()

    def run(*argv: str) -> int:
        return dispatch(parser.parse_args(argv), parser, ctx=signed_client)

    assert run("memory", "list") == 0
    sid = SessionStore().save_meta("0123456789ab", cwd=tmp_path, preview="draft", turns=1)
    assert run("archive", str(tmp_path / "saved.zip")) == 0
    assert run("forget") == 2
    assert sid.is_file()
    assert run("forget", "--everything") == 0
    assert not paths.tui_sessions_dir().exists()
    assert creds_mod.load(state_dir=tmp_path)
    monkeypatch.setattr(
        "sys.stdin", io.StringIO('{"jsonrpc":"2.0","id":1,"method":"initialize"}\n')
    )
    capsys.readouterr()
    assert run("acp") == 0
    assert json.loads(capsys.readouterr().out)["id"] == 1
    assert run("-p") == 2


def test_listen_errors_and_signout(
    tmp_path: Path, signed_client: CliContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    parser = user_cli.build_parser()
    trust.trust(tmp_path, state_dir=tmp_path)
    args = parser.parse_args(["--folder", str(tmp_path), "listen"])
    client = Mock()
    client.return_value.start.side_effect = VoiceClientError("unavailable")
    monkeypatch.setattr("jarvis.cli.commands.WakeClient", client)
    assert dispatch(args, parser, ctx=signed_client) == 1
    monkeypatch.setattr(
        "jarvis.cli.commands.fetch_wake_info", Mock(side_effect=VoiceClientError("offline"))
    )
    check = parser.parse_args(["wake"])
    assert dispatch(check, parser, ctx=signed_client) == 1
    assert check.wake_answer["error"] == "offline"
    creds_mod.clear(state_dir=tmp_path)
    assert dispatch(args, parser, ctx=signed_client) == 2
    assert dispatch(parser.parse_args(["spotify"]), parser, ctx=signed_client) == 1


def test_approval_picker_names_the_exact_command_and_defaults_to_deny(
    tmp_path: Path, signed_client: CliContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    trust.trust(tmp_path, state_dir=tmp_path)
    picker = Mock(return_value="n")
    monkeypatch.setattr("jarvis.tui.app.pick_one", picker)
    composer = Mock()
    composer.return_value.prompt.side_effect = ["!echo example", None]
    monkeypatch.setattr("jarvis.tui.app.Composer", composer)
    assert (
        run_tui(
            TuiOptions(
                folder=tmp_path,
                state_dir=tmp_path,
                transport=signed_client.transport,
                console=TuiConsole(file=io.StringIO()),
            )
        )
        == 0
    )
    assert picker.call_args.kwargs["subtitle"] == "echo example"
    assert picker.call_args.args[1][picker.call_args.kwargs["default"]].value == "n"


def test_plain_answer_needs_no_external_action(tmp_path: Path, signed_client: CliContext) -> None:
    runtime = build_tester_runtime(
        tmp_path, options=RuntimeOptions(state_dir=tmp_path, transport=signed_client.transport)
    )
    answer = runtime.registry.get("no_action")
    assert answer
    assert not answer.side_effect
    assert answer.contained
    assert answer.run({"reply": "42"}).spoken == "42"
    parser = user_cli.build_parser()
    args = parser.parse_args(["tools"])
    assert dispatch(args, parser, ctx=signed_client) == 0
    assert set(args.tools_answer["tools"]) == set(runtime.registry.names()) - {"no_action"}


@pytest.mark.usefixtures("signed_client")
@pytest.mark.parametrize("effort", ["none", "high"])
def test_print_forwards_effort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, effort: str
) -> None:
    trust.trust(tmp_path, state_dir=tmp_path)
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    requests: list[dict[str, object]] = []
    gateway = FakeGateway()

    def handle(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/completions"):
            requests.append(json.loads(req.content))
        return gateway.transport().handle_request(req)

    ctx = CliContext(state_dir=tmp_path, transport=httpx.MockTransport(handle))
    parser = user_cli.build_parser()
    args = parser.parse_args(["--folder", str(tmp_path), "--effort", effort, "-p", "hello"])
    assert dispatch(args, parser, ctx=ctx) == 0
    assert requests[0]["reasoning_effort"] == effort
    assert "temperature" not in requests[0]


def test_cli_uses_chat_memory_settings_and_gateway_context(
    tmp_path: Path, signed_client: CliContext
) -> None:
    cfg = config.Config(chat=config.ChatConfig(memory_tokens=7890, memory_idle_s=0))
    runtime = build_tester_runtime(
        tmp_path,
        cfg=cfg,
        options=RuntimeOptions(state_dir=tmp_path, transport=signed_client.transport),
    )
    assert runtime.model.is_loaded()
    usage = runtime.agent.context_use()
    assert usage.window == 65536
    assert usage.memory_budget == 7890
    memory = runtime.agent.memory
    memory.summary = "previous conversation"
    memory.last = 100
    assert not memory.expire(401)
    assert memory.summary == "previous conversation"


@pytest.mark.usefixtures("signed_client")
def test_research_uses_signed_gateway_and_marks_results(tmp_path: Path) -> None:
    calls = []

    def handle(req: httpx.Request) -> httpx.Response:
        calls.append((req.method, req.url.path, json.loads(req.content)))
        assert req.headers["Authorization"] == "Bearer acc-2"
        return httpx.Response(200, json={"text": "outside", "ok": True, "origin": "tool_status"})

    runtime = build_tester_runtime(
        tmp_path, options=RuntimeOptions(state_dir=tmp_path, transport=httpx.MockTransport(handle))
    )
    for name, args in (
        ("reddit_search", {"query": "beans", "subreddit": "Coffee"}),
        ("reddit_read", {"post_id": "abc123"}),
        ("web_search", {"query": "news"}),
        ("web_read", {"url": "https://example.org"}),
    ):
        op = runtime.registry.get(name)
        assert op
        assert op.sends_out
        assert not op.side_effect
        result = op.run(args)
        assert result.origin == Origin.WEB
        assert result.text == "outside"
        assert calls[-1] == ("POST", "/gateway/v1/" + name.replace("_", "/"), args)
    calc = runtime.registry.get("calculate")
    assert calc
    assert "409.5" in calc.run({"expression": "2340 * 0.175"}).text


@pytest.mark.usefixtures("signed_client")
def test_only_jarvis_instructions_reach_the_model(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / ".jarvis").mkdir(parents=True)
    (root / ".claude").mkdir()
    paths.config_dir().mkdir(parents=True, exist_ok=True)
    (paths.config_dir() / "AGENTS.md").write_text("User rule from Jarvis")
    (root / ".jarvis" / "AGENTS.md").write_text("Jarvis project rule")
    for path in (
        tmp_path / "AGENTS.md",
        root / "AGENTS.md",
        root / "CLAUDE.md",
        root / ".claude" / "rules.md",
    ):
        path.write_text("foreign guidance")
    gateway = FakeGateway()
    opts = RuntimeOptions(state_dir=tmp_path, transport=gateway.transport())

    def received(*, deny_read: bool = False) -> str:
        cfg = config.Config()
        if deny_read:
            cfg.boundaries.classes["read_file"] = "deny"
        runtime = build_tester_runtime(root, options=opts, cfg=cfg)
        runtime.agent.handle("hello", Hooks())
        return json.loads(gateway.requests[-1].content)["messages"][0]["content"]

    before = received()
    assert "User rule from Jarvis" in before
    assert "Jarvis project rule" not in before
    assert "Jarvis project rule" not in received(deny_read=True)
    trust.trust(root, state_dir=tmp_path)
    runtime = build_tester_runtime(root, options=opts)
    prompt = received()
    assert "Jarvis project rule" in prompt
    assert "Jarvis project rule" in received(deny_read=True)
    assert "foreign guidance" not in prompt
    assert not list_project_files(root)
    for name, args in (
        ("list_files", {}),
        ("read_file", {"path": "AGENTS.md"}),
        ("search_files", {"query": "foreign"}),
    ):
        op = runtime.registry.get(name)
        assert op
        result = op.run(args)
        assert "foreign guidance" not in result.text
        assert "CLAUDE.md" not in result.text
    (root / ".jarvis" / "AGENTS.md").unlink()
    (root / ".jarvis" / "AGENTS.md").symlink_to(root / "CLAUDE.md")
    assert "foreign guidance" not in received()


def test_cli_exact_edits_preserve_unrelated_content(tmp_path: Path) -> None:
    target = tmp_path / "task.py"
    target.write_bytes(b"first\r\nold\r\nlast\r\n")
    ops = {op.name: op for op in file_operations(tmp_path, on_written=lambda *_: None)}
    edit = ops["write_file"]
    req = {"path": "task.py", "mode": "edit", "find": "old", "content": "new"}
    assert edit.run(req).ok
    assert target.read_bytes() == b"first\r\nnew\r\nlast\r\n"
    assert not edit.run(req).ok
    assert not edit.run({**req, "find": "s"}).ok
    assert target.read_bytes() == b"first\r\nnew\r\nlast\r\n"
    assert (
        ops["read_file"].run({"path": "task.py", "from_line": 2, "lines": 1}).text.strip() == "new"
    )


def test_cli_project_tools_are_ready_and_other_groups_load_on_demand(
    tmp_path: Path, signed_client: CliContext
) -> None:
    runtime = build_tester_runtime(
        tmp_path, options=RuntimeOptions(state_dir=tmp_path, transport=signed_client.transport)
    )

    def names(*groups: str) -> set[str]:
        return {row["function"]["name"] for row in runtime.registry.tool_schemas(groups)}

    assert {
        "list_files",
        "write_file",
        "web_search",
        "reddit_search",
        "reddit_read",
        "calculate",
        "run_command",
        "use_tools",
    } <= names()
    assert not {"workspace_write", "spotify_play", "artifact_create"} & names()
    assert "spotify_play" in names("music")
    assert "artifact_create" in names("artifacts")
    assert "workspace_write" in names("workspace")
    assert not runtime.registry.ungrouped()


def test_jarvis_guidance_ignores_templates_links_and_invalid_files(tmp_path: Path) -> None:
    root = tmp_path / "project"
    config = paths.config_dir()
    config.mkdir(parents=True, exist_ok=True)
    local = root / ".jarvis"
    local.mkdir(parents=True)
    guide = local / "AGENTS.md"
    trust.trust(root, state_dir=tmp_path)
    (config / "AGENTS.md").write_text("<!-- User preferences go here. -->\n")
    for data in (b"foreign\0text", b"foreign\xff", b"a" * 8193):
        guide.write_bytes(data)
        assert instructions.system_prompt(root, tmp_path) == instructions.SYSTEM
    guide.write_text("foreign")
    (root / "AGENTS.md").hardlink_to(guide)
    assert instructions.system_prompt(root, tmp_path) == instructions.SYSTEM
    guide.unlink()
    guide.write_text("Use <checks>")
    assert "Use " in instructions.system_prompt(root, tmp_path).split("<jarvis-project>")[1]
    assert "<checks>" not in instructions.system_prompt(root, tmp_path)
    nested = root / "nested"
    nested.mkdir()
    trust.trust(nested, state_dir=tmp_path)
    assert instructions.system_prompt(nested, tmp_path) == instructions.SYSTEM


def test_large_project_reads_page_by_complete_lines(tmp_path: Path) -> None:
    target = tmp_path / "large.py"
    target.write_bytes(b"x" * 131071 + b"\n" + b"y" * 131071 + b"\nlast\n")
    read = next(op for op in file_operations(tmp_path) if op.name == "read_file")
    first = read.run({"path": target.name})
    assert first.ok
    assert first.text.encode() == target.read_bytes()[:-5]
    assert first.note == "Continue at line 3."
    last = read.run({"path": target.name, "from_line": 3})
    assert last.ok
    assert last.text == "last\n"
    target.write_bytes(b"x" * 262145)
    assert not read.run({"path": target.name}).ok


@pytest.mark.usefixtures("signed_client")
@pytest.mark.parametrize("trusted", [False, True])
def test_editor_exposes_project_files_only_after_trust(tmp_path: Path, *, trusted: bool) -> None:
    if trusted:
        trust.trust(tmp_path, state_dir=tmp_path)
    out = io.StringIO()
    gateway = FakeGateway()
    server = GatewayAcpServer(stdout=out, state_dir=tmp_path, transport=gateway.transport())
    server.handle_message({"id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)}})
    sid = json.loads(out.getvalue())["result"]["sessionId"]
    server.handle_message(
        {"id": 2, "method": "session/prompt", "params": {"sessionId": sid, "prompt": "hello"}}
    )
    tools = json.loads(gateway.requests[-1].content)["tools"]
    names = {tool["function"]["name"] for tool in tools}
    assert {"web_search", "reddit_search", "reddit_read"} <= names
    for name in ("read_file", "list_files", "search_files", "write_file", "run_command"):
        assert (name in names) is trusted


def test_editor_recovers_after_bad_input_and_reports_missing_login(tmp_path: Path) -> None:
    requests = [
        {"id": 1, "method": "initialize"},
        {"id": 2, "method": "bad"},
        {"id": 3, "method": "session/new", "params": {"cwd": str(tmp_path)}},
        {"id": 4, "method": "session/cancel", "params": {"sessionId": "missing"}},
        {"method": "session/cancel"},
        {"method": "unknown"},
    ]
    inp = io.StringIO(
        "\n{broken\n[]\n" + "\n".join(json.dumps({"jsonrpc": "2.0", **req}) for req in requests)
    )
    out = io.StringIO()
    assert GatewayAcpServer(stdin=inp, stdout=out, state_dir=tmp_path).serve_forever() == 0
    parse, invalid, init, bad, login, cancel = map(json.loads, out.getvalue().splitlines())
    assert parse["error"]["code"] == -32700
    assert invalid["error"]["code"] == -32600
    assert init["result"]["agentInfo"]["name"] == "jarvis"
    assert bad["error"]["code"] == -32601
    assert "jarvis login" in login["error"]["message"]
    assert cancel["error"]["code"] == -32002
    assert cancel["error"]["data"] == {"sessionId": "missing"}


def test_local_file_tools_bound_reads_search_and_edits(tmp_path: Path) -> None:
    ops = {op.name: op for op in file_operations(tmp_path, on_written=lambda *_: None)}
    sub = tmp_path / "src"
    sub.mkdir()
    src = sub / "notes"
    src.write_text("Needle\n" * 101)
    (tmp_path / "alias").symlink_to(src)
    (tmp_path / "binary").write_bytes(b"\xff")
    (tmp_path / "huge").write_bytes(b"x" * 262145)
    listing = ops["list_files"].run({}).text
    assert "src" in listing
    assert "alias" not in listing
    assert "src/notes" in ops["list_files"].run({"path": "src"}).text
    assert not ops["list_files"].run({"path": "binary"}).ok
    hits = ops["search_files"].run({"query": "needle"}).text.splitlines()
    assert len(hits) == 100
    assert hits[-1] == "src/notes:100: Needle"
    read = ops["read_file"]
    assert not read.run({"path": "absent"}).ok
    assert not read.run({"path": "src/notes", "from_line": 105}).ok
    for path in ("../escape", "alias", ".codex/config.toml", " ", "bad\x00path"):
        for name in ("read_file", "list_files", "write_file"):
            assert not ops[name].run({"path": path, "content": "bad"}).ok
    append = {"path": "src/notes", "mode": "append", "content": "tail"}
    write = ops["write_file"]
    assert write.run(append).ok
    assert src.read_text().endswith("\ntail")
    assert not write.run({**append, "find": "tail"}).ok
    for path in ("binary", "missing", "huge", "src"):
        assert not write.run({**append, "path": path}).ok
    assert not write.run({"path": "src", "content": ""}).ok
    assert not write.run({**append, "content": "x" * 262144}).ok
    assert src.read_text().endswith("\ntail")


def test_client_reports_gateway_status_and_usage(tmp_path: Path, signed_client: CliContext) -> None:
    opts = RuntimeOptions(state_dir=tmp_path, transport=signed_client.transport)
    runtime = build_tester_runtime(tmp_path, options=opts)
    heading, details = status_lines(runtime.session, runtime.model)
    assert "gateway" in heading
    assert dict(details)["model"] == "demo-model"
    assert any("80" in line or "%" in line for line in usage_lines(runtime.session))


def test_one_shot_respects_trust_and_reports_missing_login(tmp_path: Path) -> None:
    output = io.StringIO()
    opts = RuntimeOptions(state_dir=tmp_path, stream=output, prompt=lambda _: "n")
    assert run_tester_ask("hello", folder=tmp_path, options=opts) == 2
    assert "not trusted" in output.getvalue()
    trust.trust(tmp_path, state_dir=tmp_path)
    assert run_tester_ask("hello", folder=tmp_path, options=opts) == 2
    assert "jarvis login" in output.getvalue()


@pytest.mark.usefixtures("signed_client")
def test_cli_search_guidance_keeps_follow_up_research_available(tmp_path: Path) -> None:
    queries: list[str] = []

    def handle(req: httpx.Request) -> httpx.Response:
        queries.append(json.loads(req.content)["query"])
        return httpx.Response(200, json={"text": "An old source", "ok": True})

    options = RuntimeOptions(state_dir=tmp_path, transport=httpx.MockTransport(handle))
    search = build_tester_runtime(tmp_path, options=options).registry.get("web_search")
    assert search
    assert "web_read" in search.first_note
    assert "stale" in search.first_note
    assert len(search.first_note) <= 200
    for query in ("release dates", "migration guide"):
        result = search.run({"query": query})
        assert result.text == "An old source"
        assert result.origin == Origin.WEB
    assert queries == ["release dates", "migration guide"]


@pytest.mark.usefixtures("signed_client")
@pytest.mark.parametrize("temperature", [0.0, 0.65])
def test_gateway_honors_explicit_coding_temperature(tmp_path: Path, temperature: float) -> None:
    gateway = FakeGateway()
    opts = RuntimeOptions(state_dir=tmp_path, transport=gateway.transport())
    cfg = config.Config(coding=config.CodingConfig(temperature=temperature))
    runtime = build_tester_runtime(tmp_path, options=opts, cfg=cfg)
    runtime.agent.handle("hello", Hooks())
    assert json.loads(gateway.requests[0].content)["temperature"] == temperature


@pytest.mark.parametrize("args", [["chat"], ["ask"], ["-p", "hi", "acp"], ["-p", "hi", "status"]])
def test_agent_usage_errors_have_one_envelope(
    args: list[str], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    assert user_cli.main(["--agent", *args]) == 2
    captured = capsys.readouterr()
    assert not captured.err
    (line,) = captured.out.splitlines()
    data = json.loads(line)
    assert data["error"]
    assert not data["ok"]
    assert data["exit"] == 2


def test_bad_paths_and_config_have_clean_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = tmp_path / "file"
    bad.touch()
    assert user_cli.main(["archive", str(bad / "archive.zip")]) == 1
    assert capsys.readouterr().err
    assert user_cli.main(["--agent", "--folder", str(bad), "--yolo", "-p", "hello"]) == 2
    assert str(bad) in json.loads(capsys.readouterr().out)["error"]
    config_path = paths.config_file()
    config_path.parent.mkdir(exist_ok=True, parents=True)
    config_path.write_text("[client\n")
    assert user_cli.main(["--agent", "status"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert not data["ok"]
    assert str(config_path) in data["error"]


def test_uninstall_keeps_sessions_without_explicit_purge() -> None:
    sessions = paths.tui_sessions_dir()
    sessions.mkdir(parents=True)
    saved = sessions / "keep.json"
    saved.write_text("{}")
    assert user_cli.main(["uninstall", "--yes"]) == 0
    assert saved.is_file()
    assert user_cli.main(["uninstall", "--purge-state"]) == 2
    assert saved.is_file()
    assert user_cli.main(["uninstall", "--yes", "--purge-state"]) == 0
    assert not saved.exists()


def test_one_shot_reports_model_failure(
    tmp_path: Path, signed_client: CliContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    def offline(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline")

    trust.trust(tmp_path, state_dir=tmp_path)
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    parser = user_cli.build_parser()
    args = parser.parse_args(["--folder", str(tmp_path), "-p", "hi"])
    ctx = CliContext(state_dir=signed_client.state_dir, transport=httpx.MockTransport(offline))
    assert dispatch(args, parser, ctx=ctx) == 1
    assert args.print_answer["error"]


def test_bare_pipe_runs_one_shot(
    signed_client: CliContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trust.trust(tmp_path, state_dir=tmp_path)
    monkeypatch.setattr(sys, "stdin", io.StringIO("pipe message"))
    parser = user_cli.build_parser()
    args = parser.parse_args(["--folder", str(tmp_path)])
    assert dispatch(args, parser, ctx=signed_client) == 0
    assert args.print_answer["reply"] == "ok"


def test_resume_flag_shows_picker_or_reports_bad_id(
    signed_client: CliContext,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trust.trust(tmp_path, state_dir=tmp_path)
    picker = Mock(return_value=None)
    monkeypatch.setattr("jarvis.tui.slash.pick_one", picker)
    monkeypatch.setattr(
        "jarvis.tui.app.Composer", Mock(return_value=Mock(prompt=Mock(return_value=None)))
    )
    store = SessionStore(tmp_path / "sessions")
    store.save_meta("123456789abc", cwd=tmp_path, title="project session", preview="first", turns=1)
    store.save_meta("123456789def", cwd=tmp_path / "other", preview="another session", turns=2)
    parser = user_cli.build_parser()
    args = parser.parse_args(["--folder", str(tmp_path), "-r"])
    assert dispatch(args, parser, ctx=signed_client) == 0
    picker.assert_called_once()
    choices = picker.call_args.args[1]
    assert [c.value for c in choices] == ["123456789abc"]
    assert choices[0].label == "project session"
    assert choices[0].hint == "—"
    assert choices[0].last_active
    assert choices[0].value not in choices[0].hint
    args = parser.parse_args(["--folder", str(tmp_path), "-r", "bad-id"])
    assert dispatch(args, parser, ctx=signed_client) == 2
    assert "bad-id" in capsys.readouterr().out


def test_no_voice_cannot_start_a_listener(monkeypatch: pytest.MonkeyPatch) -> None:
    listener = Mock(return_value=0)
    monkeypatch.setattr("jarvis.cli.commands.cmd_listen", listener)
    assert user_cli.main(["--no-voice", "listen"]) == 2
    listener.assert_not_called()


def test_successful_agent_diagnostics_are_warnings(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def respond(*_args: object) -> int:
        print("warning", file=sys.stderr)
        return 0

    monkeypatch.setattr("jarvis.cli.entry.dispatch", respond)
    assert user_cli.main(["--agent", "status"]) == 0
    answer = json.loads(capsys.readouterr().out)
    assert answer["warning"] == "warning"
    assert "error" not in answer


def test_usage_notice_writes_only_on_terminal_thread(
    tmp_path: Path, signed_client: CliContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    trust.trust(tmp_path, state_dir=tmp_path)
    calls = []
    console = TuiConsole(file=io.StringIO())
    write = console.print

    def record(*args: RenderableType) -> None:
        calls.append(threading.current_thread())
        write(*args)

    monkeypatch.setattr(console, "print", record)
    lines = iter(["hello", "/exit"])
    opts = TuiOptions(
        folder=tmp_path,
        state_dir=tmp_path,
        prompt_fn=lambda _: next(lines),
        transport=signed_client.transport,
        console=console,
        no_voice=True,
    )
    assert run_tui(opts) == 0
    assert calls
    assert all(thread is threading.main_thread() for thread in calls)


@pytest.mark.usefixtures("signed_client")
def test_auto_title_rename_and_resume_preserve_first_request(tmp_path: Path) -> None:
    trust.trust(tmp_path, state_dir=tmp_path)
    store = SessionStore(tmp_path / "sessions")
    gateway = FakeGateway()
    titles = []

    def handle(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/completions"):
            data = json.loads(req.content)
            if not data.get("stream"):
                titles.append(data)
                topic = "Checkout arithmetic" if len(titles) == 1 else "Compiler installation"
                return httpx.Response(200, json={"choices": [{"message": {"content": topic}}]})
        return gateway.transport().handle_request(req)

    def run(*commands: str, resume: bool = False) -> str:
        out = io.StringIO()
        lines = iter((*commands, "/exit"))
        opts = TuiOptions(
            folder=tmp_path,
            state_dir=tmp_path,
            transport=httpx.MockTransport(handle),
            no_voice=True,
            continue_last=resume,
            console=TuiConsole(file=out),
            prompt_fn=lambda _: next(lines),
        )
        assert run_tui(opts) == 0
        return out.getvalue()

    run("Repair checkout totals\n\nDetailed reproduction", "a follow-up")
    [first] = store.list_sessions()
    assert first.title == "Checkout arithmetic"
    assert first.preview.startswith("Repair checkout totals")
    assert len(titles) == 1
    assert "tools" not in titles[0]
    assert titles[0]["reasoning_effort"] == "none"
    record = titles[0]["messages"][-1]["content"]
    assert "Repair checkout totals" in record
    assert "Hello stream" in record
    assert first.turns == 2
    saved = Conversation(0)
    assert saved.read(store.conversation_path(first.session_id))
    assert first.context_tokens == saved.cost() > 0
    assert "Checkout arithmetic" in run("/status", resume=True)
    run("/rename  Billing  字", resume=True)
    [named] = store.list_sessions()
    assert named.title == "Billing 字"
    assert named.preview == first.preview
    assert named.session_id == first.session_id
    assert named.turns == 2
    assert "Billing 字" in run("/resume", "1", "next request")
    [updated] = store.list_sessions()
    assert updated.title == named.title
    assert updated.turns == 3
    run("/rename", "New job", "/clear", "Other work")
    names = {s.title for s in store.list_sessions()}
    assert names == {"Billing 字", "New job", "Compiler installation"}
    assert len(titles) == 2


def test_session_names_sanitize_and_upgrade_old_metadata(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    meta = store.save_meta("123456789abc", cwd=tmp_path, preview="first title", turns=1)
    old = json.loads(meta.read_text())
    old.pop("title", None)
    meta.write_text(json.dumps(old))
    [restored] = store.list_sessions()
    assert restored.title == "first title"
    store.save_meta(
        "112233445566", cwd=tmp_path, turns=1, preview="other", title="\x1b[2J\n" + "猫" * 100
    )
    title = store.resolve("112233")
    assert title
    assert "猫" in title.title
    assert "\x1b" not in title.title
    assert "\n" not in title.title
    assert len(title.title) < 100


def test_failed_first_turn_is_not_a_phantom_session(
    tmp_path: Path, signed_client: CliContext
) -> None:
    trust.trust(tmp_path, state_dir=tmp_path)
    lines = iter(["trigger-429", "/exit"])
    output = io.StringIO()
    assert (
        run_tui(
            TuiOptions(
                folder=tmp_path,
                state_dir=tmp_path,
                transport=signed_client.transport,
                console=TuiConsole(file=output),
                prompt_fn=lambda _: next(lines),
                no_voice=True,
            )
        )
        == 0
    )
    assert not SessionStore(tmp_path / "sessions").list_sessions(cwd=tmp_path)
    assert "limit" in output.getvalue().lower()


def test_shell_permission_does_not_outlive_mode_or_session(
    tmp_path: Path, signed_client: CliContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    trust.trust(tmp_path, state_dir=tmp_path)
    runtime = build_tester_runtime(
        tmp_path, options=RuntimeOptions(state_dir=tmp_path, transport=signed_client.transport)
    )
    monkeypatch.setattr("jarvis.tui.app.build_tester_runtime", Mock(return_value=runtime))
    composer = Mock()
    monkeypatch.setattr("jarvis.tui.app.Composer", composer)
    commands = iter(["/rename first", "/clear", "/resume", "cycle", None])
    monkeypatch.setattr(
        "jarvis.tui.slash.pick_one", lambda _title, choices, **_opts: choices[0].value
    )

    def prompt(*, prefill: str) -> str | None:
        assert not prefill
        cmd = next(commands)
        if cmd != "/rename first":
            assert not runtime.gate.allow_all
        runtime.gate.allow_all = True
        if cmd == "cycle":
            for _ in range(3):
                composer.call_args.args[1].mode = composer.call_args.kwargs["on_cycle_mode"]()
            assert not runtime.gate.allow_all
            return "/exit"
        if cmd == "/rename first":
            runtime.gate.allow_all = False
        return cmd

    composer.return_value.prompt.side_effect = prompt
    assert (
        run_tui(
            TuiOptions(
                folder=tmp_path,
                state_dir=tmp_path,
                no_voice=True,
                console=TuiConsole(file=io.StringIO()),
            )
        )
        == 0
    )


def test_acp_cancel_reaches_a_prompt_in_progress(
    tmp_path: Path, signed_client: CliContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    trust.trust(tmp_path, state_dir=tmp_path)
    received = threading.Event()

    class Output(io.StringIO):
        @override
        def write(self, s: str, /) -> int:
            count = super().write(s)
            if json.loads(s).get("id") == 2:
                received.set()
            return count

    output = Output()
    server = GatewayAcpServer(stdout=output, state_dir=tmp_path, transport=signed_client.transport)
    runtime = build_tester_runtime(
        tmp_path, options=RuntimeOptions(state_dir=tmp_path, transport=signed_client.transport)
    )
    started = threading.Event()

    def handle(_prompt: str, hooks: Hooks) -> str:
        started.set()
        for _ in range(50):
            if hooks.cancelled():
                return ""
            threading.Event().wait(0.01)
        return "finished"

    monkeypatch.setattr(runtime.agent, "handle", handle)
    monkeypatch.setattr("jarvis.client.acp.build_tester_runtime", lambda *_a, **_kw: runtime)
    server.handle_message({"id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)}})
    sid = json.loads(output.getvalue())["result"]["sessionId"]
    server.handle_message({"id": 0, "method": "initialize"})

    def incoming() -> Iterator[str]:
        yield json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/prompt",
                "params": {"sessionId": sid, "prompt": "work"},
            }
        )
        assert started.wait(1)
        yield json.dumps(
            {"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": sid}}
        )
        # EOF now disconnects the editor. Keep the reader open for the cancellation result.
        assert received.wait(1)

    server.stdin = Mock()
    server.stdin.__iter__ = lambda _self: incoming()
    assert server.serve_forever() == 0
    assert json.loads(output.getvalue().splitlines()[-1])["result"]["stopReason"] == "cancelled"


def test_acp_rejects_malformed_project_paths_without_ending_the_connection(
    tmp_path: Path, signed_client: CliContext
) -> None:
    out = io.StringIO()
    server = GatewayAcpServer(stdout=out, state_dir=tmp_path, transport=signed_client.transport)
    for index, cwd in enumerate(("bad\x00path", str(tmp_path / "missing"), str(tmp_path))):
        server.handle_message({"id": index, "method": "session/new", "params": {"cwd": cwd}})
    invalid, missing, opened = (json.loads(line) for line in out.getvalue().splitlines())
    assert invalid["error"]["code"] == missing["error"]["code"] == -32602
    assert opened["result"]["sessionId"]


def test_acp_next_prompt_can_start_as_soon_as_the_reply_arrives(
    tmp_path: Path, signed_client: CliContext
) -> None:
    class Editor(GatewayAcpServer):
        @override
        def _reply(self, req_id: object, result: dict[str, object]) -> None:
            super()._reply(req_id, result)
            if req_id == 2:
                self.handle_message({"id": 3, "method": "session/prompt", "params": params})

    out = io.StringIO()
    server = Editor(stdout=out, state_dir=tmp_path, transport=signed_client.transport)
    server.handle_message({"id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)}})
    params = {"sessionId": json.loads(out.getvalue())["result"]["sessionId"], "prompt": "work"}
    server.handle_message({"id": 2, "method": "session/prompt", "params": params})
    assert json.loads(out.getvalue().splitlines()[-1])["result"]["stopReason"] == "end_turn"


def test_installer_login_preserves_existing_credentials(
    signed_client: CliContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = Mock(side_effect=AssertionError("Unexpected device grant"))
    monkeypatch.setattr("jarvis.client.cli.start_device_login", start)
    parser = user_cli.build_parser()
    saved = creds_mod.load(state_dir=tmp_path)
    assert saved
    for gateway, code in [(saved.server, 0), ("https://another.example.com", 2)]:
        args = parser.parse_args(["login", "--if-needed", "--server", gateway])
        assert cmd_login(args, ctx=signed_client) == code
        assert creds_mod.load(state_dir=tmp_path) == saved


def test_live_chat_separates_queued_and_typed_messages_from_replies(
    tmp_path: Path, signed_client: CliContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    console = TuiConsole(file=io.StringIO(), force_terminal=True)
    printed = Mock(wraps=console.print)
    monkeypatch.setattr(console, "print", printed)
    runner = Mock()
    runner.next_message.side_effect = ["followup", "", ""]
    runner.run.return_value.queued_input = ""
    monkeypatch.setattr("jarvis.tui.app.TurnRunner", Mock(return_value=runner))
    lines = iter(["y", "next", "/quit"])
    opts = TuiOptions(
        folder=tmp_path,
        state_dir=tmp_path,
        transport=signed_client.transport,
        console=console,
        prompt_fn=lambda _: next(lines),
        no_voice=True,
    )
    assert run_tui(opts) == 0
    assert [call.args[1] for call in runner.run.call_args_list] == ["followup", "next"]
    queued, first_gap, next_gap = printed.call_args_list[-3:]
    assert queued.args[0].body.plain == "followup"
    assert not first_gap.args
    assert not next_gap.args


def test_manual_update_uses_the_same_checked_release_as_chat(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    release = remote_client.CliUpdate("0.1.0", b"checked", 1447)
    monkeypatch.setattr(client_gate, "managed_cli", lambda: True)
    download = Mock(side_effect=[release, None, remote_client.GatewayError("Check failed")])
    install = Mock(return_value=True)
    monkeypatch.setattr(remote_client, "check_cli_update", download)
    monkeypatch.setattr(client_gate, "install_cli_update", install)
    assert user_cli.main(["update"]) == 0
    assert "b1447" in capsys.readouterr().out
    install.assert_called_once_with(release, Path.cwd())
    assert user_cli.main(["update", "--agent"]) == 0
    assert json.loads(capsys.readouterr().out)["updated"] is False
    assert user_cli.main(["update", "--agent"]) == 1
    assert "Check failed" in json.loads(capsys.readouterr().out)["error"]
    assert install.call_count == 1


@pytest.mark.parametrize("entry", ["slash", "picker", "id", "latest", "startup-picker"])
def test_resume_replaces_visible_transcript_with_saved_turns(
    entry: str, tmp_path: Path, signed_client: CliContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    readings = []

    def refresh(runtime: ClientRuntime) -> None:
        runtime.agent.set_system("folder guidance " * 1800)
        usage = runtime.agent.context_use()
        readings.append(min(100, round(usage.used * 100 / usage.window)))

    monkeypatch.setattr(ClientRuntime, "refresh", refresh)
    trust.trust(tmp_path, state_dir=tmp_path)
    store = SessionStore(tmp_path / "sessions")
    sid = "123456789abc"
    store.save_meta(sid, cwd=tmp_path, preview="Saved", turns=2)
    saved = Conversation(
        10000,
        turns=[
            Turn("First question\nwith more detail", "First **answer**"),
            Turn("Second question", "Second answer with a final sentence that exceeds a title."),
        ],
    )
    saved.save(store.conversation_path(sid))
    console = TuiConsole(file=io.StringIO(), force_terminal=False)
    frames = FrameOutput(console.stream, lambda: Size(rows=20, columns=100), term="xterm")
    console.frames = frames
    frames.start_chat(StatusInfo("previous"))
    console.commit("Other session only\n" * 10)
    frames.scroll(4)
    commands = {"slash": ["/resume 12345678"], "picker": ["/resume", "1"], "startup-picker": ["1"]}
    lines = iter([*commands.get(entry, []), "/exit"])
    assert (
        run_tui(
            TuiOptions(
                folder=tmp_path,
                state_dir=tmp_path,
                transport=signed_client.transport,
                console=console,
                no_voice=True,
                prompt_fn=lambda _: next(lines),
                resume_id={"id": sid, "startup-picker": ""}.get(entry),
                continue_last=entry == "latest",
            )
        )
        == 0
    )
    assert frames.offset == 0
    assert frames.status
    assert frames.status.context_pct == readings[-1]
    text = "".join(frames.transcript or [])
    assert "Other session only" not in text
    assert text.count("First question") == 1
    assert (
        text.index("with more detail") < text.index("First answer") < text.index("Second question")
    )
    assert "Second answer with a final sentence that exceeds a title." in text
    assert text.count("● ") == 2
    assert "Done in" not in text
    assert "Resumed session" not in text


def test_old_session_context_uses_saved_messages_without_changing_files(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    sid = "123456789abc"
    meta = store.save_meta(sid, cwd=tmp_path, preview="Legacy", turns=1)
    data = json.loads(meta.read_text())
    data.pop("context_tokens", None)
    meta.write_text(json.dumps(data))
    memory = Conversation(10000, turns=[Turn("Explain the code", "First **answer**")])
    memory.save(store.conversation_path(sid))
    before = meta.read_bytes()
    [session] = store.list_sessions()
    assert store.context_size(session) == memory.cost()
    assert meta.read_bytes() == before


@pytest.mark.usefixtures("signed_client")
def test_resume_restores_reply_metrics_and_title_failure_does_not_echo_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trust.trust(tmp_path, state_dir=tmp_path)
    monkeypatch.setattr("jarvis.agent.Agent.last_rate", lambda _self: 42.5)
    monkeypatch.setattr(
        "jarvis.tui.live.local_clock", lambda mode: "2:37 PM" if mode == "12h" else "14:37"
    )
    gateway = FakeGateway()

    def handle(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/completions") and not json.loads(req.content).get("stream"):
            return httpx.Response(503)
        return gateway.transport().handle_request(req)

    def run(*commands: str) -> str:
        out = io.StringIO()
        lines = iter((*commands, "/exit"))
        opts = TuiOptions(
            folder=tmp_path,
            state_dir=tmp_path,
            transport=httpx.MockTransport(handle),
            no_voice=True,
            continue_last=not commands,
            console=TuiConsole(file=out),
            prompt_fn=lambda _: next(lines),
        )
        assert run_tui(opts) == 0
        return out.getvalue()

    live = run("What changed in the invoice?")
    timing = next(line.strip() for line in live.splitlines() if "Done in " in line)
    assert "42.5 TPS · 2:37 PM" in timing
    assert timing in run()
    run("/time-format 24h")
    assert timing.replace("2:37 PM", "14:37") in run()
    [saved] = SessionStore(tmp_path / "sessions").list_sessions()
    assert not saved.title


@pytest.mark.usefixtures("signed_client")
def test_pending_title_cannot_override_rename_or_prevent_naming_next_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trust.trust(tmp_path, state_dir=tmp_path)
    gateway = FakeGateway()
    started = threading.Event()
    release = threading.Event()

    def handle(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/completions") and not json.loads(req.content).get("stream"):
            if not started.is_set():
                started.set()
                assert release.wait(timeout=5)
                title = "First generated topic"
            else:
                title = "Second generated topic"
            return httpx.Response(200, json={"choices": [{"message": {"content": title}}]})
        return gateway.transport().handle_request(req)

    original = Agent.handle
    occupied = []

    def handle_turn(agent: Agent, text: str, hooks: Hooks) -> str:
        if started.is_set():
            slot = hooks.model_turn() if hooks.model_turn else None
            occupied.append(isinstance(slot, threading.Lock) and slot.locked())
            release.set()
        return original(agent, text, hooks)

    monkeypatch.setattr(Agent, "handle", handle_turn)

    def commands() -> Iterator[str]:
        yield "Please check the ledger"
        assert started.wait(timeout=5)
        yield "/rename My title"
        yield "/clear"
        yield "Please review the messages"
        release.set()
        yield "/exit"

    lines = commands()
    opts = TuiOptions(
        folder=tmp_path,
        state_dir=tmp_path,
        transport=httpx.MockTransport(handle),
        no_voice=True,
        console=TuiConsole(file=io.StringIO()),
        prompt_fn=lambda _: next(lines),
    )
    assert run_tui(opts) == 0
    items = SessionStore(tmp_path / "sessions").list_sessions()
    assert [item.title for item in items] == ["Second generated topic", "My title"]
    assert occupied == [True]


def test_title_context_retains_outside_origin_and_omits_work() -> None:
    token = "Bearer " + "x" * 42
    turn = Turn(
        "Read this", f"Article about {token}", outside="web", work=[{"content": "private output"}]
    )
    [record] = title_context(Conversation(1000, turns=[turn]))
    assert record["origin"] == "web"
    assert token not in record["reply"]
    assert "private output" not in str(record)


def test_tool_listing_respects_local_denials(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = paths.config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('[boundaries.classes]\nreddit_read = "deny"\n')
    parser = user_cli.build_parser()
    args = parser.parse_args(["--folder", str(tmp_path), "tools"])
    assert dispatch(args, parser) == 0
    names = capsys.readouterr().out.splitlines()
    assert "reddit_search" in names
    assert "reddit_read" not in names


def test_resume_interruption_warning_is_short_and_immediate(
    tmp_path: Path, signed_client: CliContext
) -> None:

    trust.trust(tmp_path, state_dir=tmp_path)
    sid = "123456789abc"
    store = SessionStore(tmp_path / "sessions")
    store.save_meta(sid, cwd=tmp_path, preview="Saved", turns=0)
    journal = Journal(tmp_path, tmp_path)
    journal.bind(sid)
    for i in range(15):
        journal.observe(str(i), "shell", "verified", "0", "")
    journal.interrupted()
    stream = io.StringIO()
    console = TuiConsole(file=stream)
    seen = []

    def prompt(_label: str) -> str:
        seen.append(stream.getvalue())
        return "/exit"

    assert (
        run_tui(
            TuiOptions(
                folder=tmp_path,
                state_dir=tmp_path,
                transport=signed_client.transport,
                console=console,
                no_voice=True,
                prompt_fn=prompt,
                resume_id=sid,
            )
        )
        == 0
    )
    assert "Previous turn interrupted" in seen[0]
    console.flush_warnings()
    assert "shell unverified" not in stream.getvalue()
    assert stream.getvalue().count("Previous turn interrupted") == 1


@pytest.mark.parametrize("mode", ["12h", "24h"])
def test_usage_command_respects_clock_without_changing_raw_resets(
    signed_client: CliContext, capsys: pytest.CaptureFixture[str], mode: str
) -> None:
    cfg = config.load()
    settings = cfg.chat.model_copy(update={"time_format": mode})
    config.save(cfg.model_copy(update={"chat": settings}), base=cfg)
    args = argparse.Namespace()
    assert cmd_usage(args, ctx=signed_client) == 0
    report = capsys.readouterr().out
    reset = args.usage_answer["five_hours"]["resets_at"]
    assert reset == 1_800_000_000
    assert format_local_reset(reset, time_format=settings.time_format) in report


@pytest.mark.parametrize(
    ("before", "after", "reason"), [("old", "new", "ok"), ("old text", "new text", "ok")]
)
def test_one_shot_returns_safe_receipts_for_shell_named_write(
    tmp_path: Path,
    signed_client: CliContext,
    monkeypatch: pytest.MonkeyPatch,
    *,
    before: str,
    after: str,
    reason: str,
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "widget.py").write_text(before)
    calls = iter(
        [
            ("run_command", {"command": "echo widget.py"}),
            ("read_file", {"path": "widget.py"}),
            ("write_file", {"path": "widget.py", "mode": "edit", "find": "old", "content": "new"}),
            ("run_command", {"command": "echo sensitive_marker", "mode": "check"}),
        ]
    )

    def respond(req: httpx.Request) -> httpx.Response:
        if req.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "test"}]})
        item = next(calls, None)
        message: dict[str, object] = {"role": "assistant", "content": "Stopped."}
        if item:
            name, args = item
            message["content"] = ""
            message["tool_calls"] = [
                {
                    "id": str(len(json.loads(req.content)["messages"])),
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)},
                }
            ]
        return httpx.Response(200, json={"choices": [{"message": message}]})

    monkeypatch.setattr(sys, "stdin", io.StringIO())
    parser = user_cli.build_parser()
    args = parser.parse_args(
        ["--agent", "--yolo", "--folder", str(root), "-p", "Repair the project"]
    )
    ctx = CliContext(state_dir=signed_client.state_dir, transport=httpx.MockTransport(respond))
    dispatch(args, parser, ctx=ctx)
    receipts = args.print_answer["tool_outcomes"]
    assert [r["op"] for r in receipts] == ["run_command", "read_file", "write_file", "run_command"]
    assert [r["reason"] for r in receipts[-2:]] == [reason, "ok"]
    assert "sensitive_marker" not in json.dumps(receipts)
    assert "widget.py" not in json.dumps(receipts)
    assert (root / "widget.py").read_text() == after


def test_yolofr_one_shot_skips_trust_and_names_active_mode(tmp_path: Path) -> None:
    output = io.StringIO()
    opts = RuntimeOptions(
        state_dir=tmp_path,
        stream=output,
        yolofr=True,
        prompt=lambda _: pytest.fail("Unexpected trust prompt"),
    )
    assert run_tester_ask("hello", folder=tmp_path, options=opts) == 2
    assert "--yolofr" in output.getvalue()
    assert "jarvis login" in output.getvalue()
    assert not trust.is_trusted(tmp_path, tmp_path)


@pytest.mark.parametrize(
    "title",
    ["invoice.txtの生成と検証", "Project Indigo-43 Details", "Verify invoice.txt", "生成发票"],
)
def test_generated_title_excludes_foreign_script_and_copied_identifiers(title: str) -> None:
    model = Mock()
    model.chat.return_value = {"content": title}
    context = [{"request": "Write invoice.txt for project Indigo-43", "reply": "Done"}]
    assert not infer_title(model, context)
    model.chat.return_value = {"content": "Invoice generation and checks"}
    assert infer_title(model, context) == "Invoice generation and checks"


@pytest.mark.parametrize(
    "label", ["Verify invoice.txt", "Review task #1234", "Plan ABC123 changes"]
)
def test_titles_do_not_copy_identifiers_from_either_side(label: str) -> None:
    model = Mock()
    model.chat.return_value = {"content": label}
    assert not infer_title(
        model, [{"request": "Work on task #1234 for ABC123", "reply": "Saved invoice.txt"}]
    )


def test_generated_title_handles_latin_punctuation_and_accents() -> None:
    model = Mock()
    model.chat.return_value = {"content": "生成发票"}
    assert not infer_title(
        model, [{"request": "Let\u2019s review café receipts.", "reply": "Done"}]
    )
    model.chat.return_value = {"content": "Café receipt review"}
    assert infer_title(model, [{"request": "Let\u2019s review café receipts.", "reply": "Done"}])


def test_plan_disables_direct_shell_until_mode_changes(
    tmp_path: Path, signed_client: CliContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    trust.trust(tmp_path, state_dir=tmp_path)
    composer = Mock()
    monkeypatch.setattr("jarvis.tui.app.Composer", composer)
    launch = Mock(return_value=Result("ok"))
    monkeypatch.setattr("jarvis.tui.app.run_local_command", launch)
    output = io.StringIO()
    commands = iter(["!echo blocked", "!echo allowed", None])

    def prompt(*, prefill: str) -> str | None:
        assert not prefill
        status = composer.call_args.args[1]
        line = next(commands)
        if line == "!echo allowed":
            assert "Plan mode blocks shell commands" in output.getvalue()
        if line:
            for _ in range(2 if line.endswith("blocked") else 1):
                status.mode = composer.call_args.kwargs["on_cycle_mode"]()
        return line

    composer.return_value.prompt.side_effect = prompt
    opts = TuiOptions(
        folder=tmp_path,
        state_dir=tmp_path,
        transport=signed_client.transport,
        no_voice=True,
        console=TuiConsole(file=output),
    )
    assert run_tui(opts) == 0
    launch.assert_called_once()
    assert launch.call_args.args[0] == "echo allowed"


@pytest.mark.parametrize("code", ["invalid_grant", "network", "paused"])
def test_installer_checks_saved_login(
    signed_client: CliContext, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    saved = creds_mod.load(signed_client.state_dir)
    assert saved
    check = Mock(side_effect=GatewayError("check failed", code=code, status=400))
    start = Mock(side_effect=GatewayError("login cancelled"))
    monkeypatch.setattr("jarvis.client.cli.get_usage", check)
    monkeypatch.setattr("jarvis.client.cli.start_device_login", start)
    args = user_cli.build_parser().parse_args(["login", "--if-needed", "--server", saved.server])
    assert cmd_login(args, ctx=signed_client) == 1
    check.assert_called_once()
    assert start.call_count == int(code == "invalid_grant")
    assert creds_mod.load(signed_client.state_dir) == saved


def test_installer_does_not_replace_login_completed_in_another_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = creds_mod.Credentials("https://example.org", "other", "other", 9e9)

    def finish(*_args: object, **_kwargs: object) -> creds_mod.Credentials:
        creds_mod.save(other, tmp_path)
        return creds_mod.Credentials("https://example.com", "new", "new", 9e9)

    monkeypatch.setattr("jarvis.client.cli.poll_device_token", finish)
    ctx = CliContext(state_dir=tmp_path, transport=FakeGateway().transport())
    args = user_cli.build_parser().parse_args(
        ["login", "--if-needed", "--server", "https://example.com"]
    )
    assert cmd_login(args, ctx=ctx) == 1
    assert creds_mod.load(tmp_path) == other


def test_unreadable_installer_sign_in_prints_a_working_recovery(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    creds_mod.auth_path(tmp_path).write_text("{")
    ctx = CliContext(state_dir=tmp_path, transport=FakeGateway().transport())
    args = user_cli.build_parser().parse_args(
        ["login", "--if-needed", "--server", "https://example.com"]
    )
    assert cmd_login(args, ctx=ctx) == 1
    assert "jarvis login --server https://example.com" in capsys.readouterr().err
    assert creds_mod.auth_path(tmp_path).read_text() == "{"


def test_installer_check_never_refreshes_replaced_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = creds_mod.Credentials("https://example.com", "old", "old", 0)
    replacement = creds_mod.Credentials("https://example.org", "other", "other", 9e9)
    creds_mod.save(replacement, tmp_path)
    read = creds_mod.read_saved
    calls = 0

    def replaced(folder: Path | None) -> creds_mod.Credentials | None:
        nonlocal calls
        calls += 1
        return old if calls == 1 else read(folder)

    monkeypatch.setattr(creds_mod, "read_saved", replaced)
    ctx = CliContext(
        state_dir=tmp_path, transport=httpx.MockTransport(Mock(side_effect=AssertionError))
    )
    args = user_cli.build_parser().parse_args(["login", "--if-needed", "--server", old.server])
    assert cmd_login(args, ctx=ctx) == 1
    assert read(tmp_path) == replacement
