"""Tester remote CLI mode: creds, trust, gates, gateway client, and CLI commands (ADR 0061)."""

import argparse
import io
import json
import os
import stat
from typing import TYPE_CHECKING

import httpx
import pytest

from jarvis.artifacts import ArtifactOps
from jarvis.audit import AuditLog
from jarvis.chat import commands as chat_commands
from jarvis.cli import entry, parser
from jarvis.model import Delta, Thinking
from jarvis.policy import Origin
from jarvis.tester import build_info, trust
from jarvis.tester import creds as creds_mod
from jarvis.tester.cli import CliContext, cmd_login, cmd_logout, cmd_trust, cmd_usage
from jarvis.tester.client import (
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
from jarvis.tester.gate import (
    YOLO_WARNING,
    CommandGate,
    TrustPrompt,
    ensure_folder_trusted,
    file_operations,
    format_size,
    run_local_command,
    shell_operation,
)
from jarvis.tester.runtime import RuntimeOptions, build_tester_runtime, run_tester_ask

if TYPE_CHECKING:
    from pathlib import Path


class FakeGateway:
    """In-memory mock gateway covering device auth, chat, usage, and workspace CRUD."""

    def __init__(self) -> None:
        self.polls = 0
        self.chat_calls = 0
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
                200, json={"path": rel, "content": self.files[rel], "binary": False}
            )
        if path == "/gateway/v1/workspace/files":
            prefix = req.url.params.get("path", "")
            entries = [
                {"kind": "file", "path": p, "name": p.rsplit("/", 1)[-1], "size": len(c)}
                for p, c in sorted(self.files.items())
                if not prefix or p.startswith(prefix + "/")
            ]
            return httpx.Response(200, json={"entries": entries})
        if path == "/gateway/v1/workspace/delete":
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
    assert (
        art_ops["artifact_update"]
        .run({"path": "artifacts/research/study.md", "content": "# Study v2\n"})
        .ok
    )
    assert art_ops["artifact_delete"].run({"path": "artifacts/research/study.md"}).ok


def test_cli_commands_and_tester_parser_filtering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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
    assert {"artifact_create", "workspace_list"} <= tool_names
    assert not any(n.startswith(("spotify_", "pc_")) for n in tool_names)

    out_args = argparse.Namespace()
    assert cmd_logout(out_args, ctx=ctx) == 0
    assert out_args.logout_answer["signed_out"] is True

    assert chat_commands.find("/usage") is not None

    monkeypatch.setattr(build_info, "TESTER_BUILD", True)
    tester_help = parser.build_parser().format_help()
    assert "login" in tester_help
    assert "usage" in tester_help
    assert "spotify-login" not in tester_help
    assert "speech-test" not in tester_help
    assert "login" in entry.INTERACTIVE
    assert {"logout", "trust", "usage"} <= set(entry.AGENT_FIELDS)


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
