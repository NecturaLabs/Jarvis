"""ACP client wire contract, with real project operations and an offline gateway."""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import threading
from typing import TYPE_CHECKING, Any, override
from unittest.mock import Mock

import httpx
import pytest

from jarvis import config, paths
from jarvis.agent import CallShown, Limits
from jarvis.cli import main
from jarvis.client import checks, coding, creds, trust
from jarvis.client.acp import GatewayAcpServer
from jarvis.client.client import GatewayError, GatewayModel, TokenSession
from jarvis.client.runtime import RuntimeOptions, build_tester_runtime
from jarvis.operations import Result, current_request

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from jarvis.agent import Hooks

type Frame = dict[str, Any]
type Call = tuple[str, Frame]

READ: Call = ("read_file", {"path": "demo"})
EDIT: Call = ("write_file", {"path": "demo", "mode": "edit", "find": "old", "content": "new"})
CREATE: Call = ("write_file", {"path": "fresh", "content": "created"})
REPLACE: Call = (
    "write_file",
    {"path": "demo", "mode": "write", "reason": "Rewrite", "content": "replacement"},
)
CHECK: Call = ("run_command", {"command": "check-project", "mode": "check"})
REMOTE: list[Call] = [
    ("use_tools", {"groups": ["workspace"]}),
    ("workspace_write", {"path": "demo", "content": "new"}),
]


def _message(method: str, **params: object) -> Frame:
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}


def _text(frames: list[Frame], kind: str = "agent_message_chunk") -> str:
    return "".join(
        u["content"]["text"]
        for f in frames
        if f.get("method") == "session/update"
        and (u := f["params"]["update"])["sessionUpdate"] == kind
    )


def _script(*calls: Call) -> Mock:
    messages: list[Frame] = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "type": "function",
                    "id": str(i),
                    "function": {"name": op, "arguments": json.dumps(args)},
                }
            ],
        }
        for i, (op, args) in enumerate(calls)
    ]
    return Mock(side_effect=[*messages, {"role": "assistant", "content": "Finished."}])


class Editor(io.StringIO):
    """Reply to the exact outbound request like a stdio editor."""

    def __init__(self, state: Path) -> None:
        super().__init__()
        self.cleanup: contextlib.ExitStack
        self.state = state
        self.root = state / "project"
        self.frames: list[Frame] = []
        self.finished = threading.Event()
        self.requests: list[httpx.Request] = []
        self.answer = "allow_once"
        self.server = GatewayAcpServer(
            state_dir=state, stdout=self, transport=httpx.MockTransport(self.gateway)
        )

    def gateway(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "test"}]})
        if req.url.path.endswith("/chat/completions"):
            return httpx.Response(
                200,
                content=(
                    b'data: {"choices":[{"delta":{"content":"ok"},'
                    b'"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
                ),
            )
        return httpx.Response(200, json={"path": "demo", "size": 3})

    @override
    def write(self, s: str, /) -> int:
        frame = json.loads(s)
        self.frames.append(frame)
        if "stopReason" in frame.get("result", {}):
            self.finished.set()
        if frame.get("method") == "session/request_permission":
            if self.answer == "stale":
                (self.root / "demo").write_text("concurrent")
            if self.answer == "revoke":
                trust.untrust(self.root, self.state)
            if self.answer == "cancel":
                self.server.handle_message(
                    {
                        "method": "session/cancel",
                        "params": {"sessionId": frame["params"]["sessionId"]},
                    }
                )
            kind = "reject_once" if self.answer == "deny" else "allow_once"
            option = next(o for o in frame["params"]["options"] if o["kind"] == kind)
            selected = "unsupported" if self.answer == "unknown" else option["optionId"]
            self.server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": frame["id"],
                    "result": {"outcome": {"outcome": "selected", "optionId": selected}},
                }
            )
        if frame.get("method") == "elicitation/create":
            self.server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": frame["id"],
                    "result": {
                        "action": "accept",
                        "content": {"reviewed": self.answer == "review"},
                    },
                }
            )
        return len(s)

    def rpc(self, method: str, **params: object) -> Frame:
        self.frames.clear()
        self.server.handle_message(_message(method, **params))
        return self.frames[-1]

    def assert_only_model_lookup(self) -> None:
        (request,) = self.requests
        assert request.method == "GET"
        assert request.url == httpx.URL("https://example.org/gateway/v1/models")
        assert not request.content

    def open_session(self, *, form: bool = False) -> str:
        caps = {"elicitation": {"form": {}}} if form else {}
        self.rpc("initialize", protocolVersion=1, clientCapabilities=caps)
        return self.rpc("session/new", cwd=str(self.root), mcpServers=[])["result"]["sessionId"]

    def prompt(self, sid: str, text: str = "Change the project") -> Frame:
        return self.rpc("session/prompt", sessionId=sid, prompt=[{"type": "text", "text": text}])

    def approvals(self) -> list[Frame]:
        return [f for f in self.frames if f.get("method") == "session/request_permission"]


@pytest.fixture
def editor(tmp_path: Path) -> Iterator[Editor]:
    peer = Editor(tmp_path)
    peer.root.mkdir()
    (peer.root / "demo").write_text("old\nkeep\n")
    trust.trust(peer.root, tmp_path)
    creds.save(creds.Credentials("https://example.org", "a", "r", 9e9), tmp_path)
    with contextlib.ExitStack() as cleanup:
        cleanup.callback(peer.server.close)
        peer.cleanup = cleanup
        yield peer


@pytest.mark.parametrize("flag", ["", "--coding"])
def test_executable_uses_real_pipes_and_returns_only_the_final_code(
    tmp_path: Path, flag: str
) -> None:
    script = """
import sys
def offline(event,args):
    if event in {"socket.connect","socket.getaddrinfo","socket.sendto"}:
        raise AssertionError(event)
sys.addaudithook(offline)
import httpx
from jarvis import paths
from jarvis.client import creds
from jarvis.cli import main
paths.select_app(paths.USER_APP)
creds.save(creds.Credentials('https://example.org','a','r',9e9))
def offline_gateway(self,request):
    if request.url.path.endswith('/models'):
        return httpx.Response(200,json={'data':[{'id':'test'}]})
    return httpx.Response(200, content=(
        b'data: {"choices":[{"delta":{"content":"Use "}}]}\\n\\n'
        b'data: {"choices":[{"delta":{"content":"x < 5"},"finish_reason":"stop"}]}\\n\\n'
        b'data: [DONE]\\n\\n'))
httpx.HTTPTransport.handle_request=offline_gateway
from jarvis.client import gateway_chat_socket
from jarvis.voice_client.ws import UpgradeRefusedError
def old_gateway(*args, **kwargs):
    raise UpgradeRefusedError(404)
gateway_chat_socket.GatewayWebSocket=old_gateway
sys.exit(main(sys.argv[1:]))
"""
    command = [sys.executable, "-I", "-c", script, "acp"]
    if flag:
        command.append(flag)
    with subprocess.Popen(
        command, cwd=tmp_path, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    ) as proc:
        assert proc.stdin
        assert proc.stdout

        def send(method: str, **params: object) -> Frame:
            assert proc.stdin
            assert proc.stdout
            proc.stdin.write(json.dumps(_message(method, **params)) + "\n")
            proc.stdin.flush()
            return json.loads(proc.stdout.readline())

        assert send("initialize", protocolVersion=1)["result"]["protocolVersion"] == 1
        sid = send("session/new", cwd=str(tmp_path))["result"]["sessionId"]
        reply = send(
            "session/prompt", sessionId=sid, prompt=[{"type": "text", "text": "Show code"}]
        )
        assert _text([reply]) == "Use x < 5"
        assert json.loads(proc.stdout.readline())["result"]["stopReason"] == "end_turn"
        proc.stdin.close()
        assert proc.wait(timeout=5) == 0


@pytest.mark.parametrize("args", [["--listen"], ["--continue"], ["--folder", "."], ["--no-voice"]])
def test_acp_rejects_terminal_flags(args: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    assert main([*args, "acp"]) == 2


def test_changed_preview_is_never_committed(
    editor: Editor, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = editor.open_session()
    final = "Updated café\n```tsx\n<A />\n```"

    def answer(_self: object, _text: str, hooks: Hooks) -> str:
        if hooks.preview:
            hooks.preview("Old answer.")
            hooks.preview("Revised.")
        hooks.finished("completed")
        return final

    monkeypatch.setattr("jarvis.agent.Agent.handle", answer)
    assert editor.prompt(sid)["result"]["stopReason"] == "end_turn"
    assert _text(editor.frames) == final


@pytest.mark.parametrize(
    ("status", "code"), [(429, -32004), (502, -32005), (401, -32000), (200, -32005)]
)
def test_generation_error_discards_draft(editor: Editor, status: int, code: int) -> None:
    def fail(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/models"):
            return editor.gateway(req)
        if status == 200:
            return httpx.Response(
                200, content=b'data: {"choices":[{"delta":{"content":"discard me"}}]}\n\n'
            )
        return httpx.Response(
            status,
            json={
                "error": {
                    "message": "private diagnostic",
                    "code": "invalid_grant" if status == 401 else "failure",
                }
            },
        )

    editor.server.transport = httpx.MockTransport(fail)
    sid = editor.open_session()
    assert editor.prompt(sid)["error"]["code"] == code
    assert not _text(editor.frames)
    assert "private diagnostic" not in str(editor.frames)


@pytest.mark.parametrize(
    "params", [{}, {"cwd": "."}, {"cwd": None}, {"cwd": 42}, {"cwd": "~/folder"}]
)
def test_open_needs_an_explicit_absolute_folder(editor: Editor, params: Frame) -> None:
    editor.rpc("initialize")
    assert editor.rpc("session/new", **params)["error"]["code"] == -32602


@pytest.mark.parametrize("decision", ["allow_once", "deny", "cancel", "unknown", "stale", "revoke"])
def test_permission_binds_to_current_file_and_call(
    editor: Editor, monkeypatch: pytest.MonkeyPatch, decision: str
) -> None:
    sid = editor.open_session()
    editor.answer = decision
    monkeypatch.setattr(GatewayModel, "chat", _script(READ, EDIT))
    done = editor.prompt(sid)
    (permission,) = editor.approvals()
    call = permission["params"]["toolCall"]
    assert call["locations"] == [{"path": str(editor.root / "demo")}]
    assert call["content"] == [
        {
            "type": "diff",
            "path": str(editor.root / "demo"),
            "oldText": "old\nkeep\n",
            "newText": "new\nkeep\n",
        }
    ]
    assert (editor.root / "demo").read_text() == {
        "allow_once": "new\nkeep\n",
        "stale": "concurrent",
    }.get(decision, "old\nkeep\n")
    updates = [
        f["params"]["update"]
        for f in editor.frames
        if f.get("method") == "session/update"
        and f["params"]["update"].get("toolCallId") == call["toolCallId"]
    ]
    assert updates[0]["sessionUpdate"] == "tool_call"
    assert updates[-1]["sessionUpdate"] == "tool_call_update"
    assert updates[-1]["status"] == ("completed" if decision == "allow_once" else "failed")
    if decision != "revoke":
        assert done["result"]["stopReason"] == ("cancelled" if decision == "cancel" else "end_turn")


@pytest.mark.parametrize("decision", ["allow_once", "deny"])
def test_check_requires_one_decision_and_reports_exit(
    editor: Editor,
    monkeypatch: pytest.MonkeyPatch,
    stub_program: Callable[..., Path],
    decision: str,
) -> None:
    stub_program("check-project")
    sid = editor.open_session()
    editor.answer = decision
    monkeypatch.setattr(GatewayModel, "chat", _script(CHECK))
    editor.prompt(sid)
    (approval,) = editor.approvals()
    assert "check-project" in str(approval["params"]["toolCall"])
    update = next(
        f["params"]["update"]
        for f in editor.frames
        if f.get("method") == "session/update"
        and f["params"]["update"]["sessionUpdate"] == "tool_call_update"
    )
    assert update["status"] == ("completed" if decision == "allow_once" else "failed")
    if decision == "allow_once":
        assert "exit" in str(update["content"]).lower()


@pytest.mark.parametrize("decision", ["auto", "review", "decline"])
def test_whole_file_needs_form_review(
    editor: Editor, monkeypatch: pytest.MonkeyPatch, decision: str
) -> None:
    sid = editor.open_session(form=decision != "auto")
    editor.answer = decision
    monkeypatch.setattr(GatewayModel, "chat", _script(READ, REPLACE))
    editor.prompt(sid)
    assert (editor.root / "demo").read_text() == (
        "replacement" if decision == "review" else "old\nkeep\n"
    )
    if decision != "auto":
        assert any(
            f.get("method") == "elicitation/create" and "replacement" in f["params"]["message"]
            for f in editor.frames
        )


@pytest.mark.parametrize("decision", ["allow_once", "deny", "cancel"])
def test_remote_opt_in_does_not_grant_local_access(
    editor: Editor, monkeypatch: pytest.MonkeyPatch, decision: str
) -> None:
    trust.untrust(editor.root, editor.state)
    sid = editor.open_session()
    editor.answer = decision
    monkeypatch.setattr(GatewayModel, "chat", _script(*REMOTE))
    editor.prompt(sid, "Create remote workspace file demo with new")
    (approval,) = editor.approvals()
    assert "remote" in str(approval["params"]["toolCall"]).lower()
    assert not approval["params"]["toolCall"].get("locations")
    assert sum(r.method == "POST" for r in editor.requests) == int(decision == "allow_once")


def test_close_and_load_replay_once_only_in_the_original_scope(editor: Editor) -> None:
    sid = editor.open_session()
    editor.rpc("session/set_config_option", sessionId=sid, configId="effort", value="low")
    editor.prompt(sid, "cobalt-marker")
    assert editor.rpc("session/close", sessionId=sid)["result"] == {}
    peer = Editor(editor.state)
    editor.cleanup.callback(peer.server.close)
    caps = peer.rpc("initialize")["result"]["agentCapabilities"]
    assert caps["loadSession"]
    assert caps["sessionCapabilities"]["resume"] == {}
    params = {"sessionId": sid, "cwd": str(peer.root)}
    assert peer.rpc("session/load", **params)["result"]["configOptions"][0]["currentValue"] == "low"
    assert _text(peer.frames, "user_message_chunk").count("cobalt-marker") == 1
    assert _text(peer.frames) == "ok"
    peer.assert_only_model_lookup()
    peer.prompt(sid)
    body = json.loads(peer.requests[-1].content)
    assert body["reasoning_effort"] == "low"
    assert str(body["messages"]).count("cobalt-marker") == 1
    peer.rpc("session/close", sessionId=sid)
    assert peer.rpc("session/resume", **params)["result"]
    assert len(peer.frames) == 1
    peer.rpc("session/close", sessionId=sid)
    assert peer.rpc("session/load", sessionId=sid, cwd=str(peer.state))["error"]["code"] == -32002
    trust.untrust(peer.root, peer.state)
    assert peer.rpc("session/load", **params)["error"]["code"] == -32002
    trust.trust(peer.root, peer.state)
    creds.save(creds.Credentials("https://example.org", "b", "other", 9e9), peer.state)
    assert peer.rpc("session/load", **params)["error"]["code"] == -32002
    assert "cobalt-marker" not in str(peer.frames)


def test_cancel_wakes_stalled_response_without_another_byte(editor: Editor) -> None:
    started = threading.Event()
    released = threading.Event()

    class Stall(httpx.SyncByteStream):
        @override
        def __iter__(self) -> Iterator[bytes]:
            started.set()
            released.wait(3)
            yield b"data: [DONE]\n\n"

        @override
        def close(self) -> None:
            released.set()

    editor.server.transport = httpx.MockTransport(
        lambda req: (
            editor.gateway(req)
            if req.url.path.endswith("/models")
            else httpx.Response(200, stream=Stall())
        )
    )
    sid = editor.open_session()
    editor.frames.clear()
    editor.server.handle_message(
        _message("session/prompt", sessionId=sid, prompt="work"), background=True
    )
    try:
        assert started.wait(2)
        editor.server.handle_message({"method": "session/cancel", "params": {"sessionId": sid}})
        assert released.wait(1)
        assert editor.finished.wait(1)
        assert editor.frames[-1]["result"]["stopReason"] == "cancelled"
        assert not _text(editor.frames)
    finally:
        released.set()


def test_resource_links_are_ordered_project_references(editor: Editor) -> None:
    sid = editor.open_session()
    link = {"type": "resource_link", "uri": (editor.root / "demo").as_uri(), "name": "demo"}
    blocks = [{"type": "text", "text": "FIRST"}, link, {"type": "text", "text": "LAST"}]
    assert (
        editor.rpc("session/prompt", sessionId=sid, prompt=blocks)["result"]["stopReason"]
        == "end_turn"
    )
    body = json.loads(editor.requests[-1].content)["messages"][-1]["content"]
    assert body.index("FIRST") < body.index("demo") < body.index("LAST")
    assert "keep" not in body
    assert str(editor.root) not in body
    count = len(editor.requests)
    for invalid in [
        {**link, "uri": "https://example.org"},
        {**link, "uri": (editor.root / "missing").as_uri()},
        {**link, "uri": (editor.state / "elsewhere").as_uri()},
        {"type": "image", "data": "AA==", "mimeType": "image/png"},
    ]:
        assert "error" in editor.rpc("session/prompt", sessionId=sid, prompt=[blocks[0], invalid])
    assert len(editor.requests) == count


def test_bad_config_is_recoverable(editor: Editor) -> None:
    editor.rpc("initialize")
    path = paths.config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("broken = [")
    assert editor.rpc("session/new", cwd=str(editor.root))["error"]["code"] == -32603
    path.write_text("")
    assert editor.rpc("session/new", cwd=str(editor.root))["result"]["sessionId"]


def test_effort_matches_cli_settings_and_gateway_budgets(editor: Editor) -> None:

    sid = editor.open_session()
    option, model_option, mode_option = editor.frames[-1]["result"]["configOptions"]
    assert model_option["category"] == "model"
    assert mode_option["category"] == "mode"
    assert mode_option["currentValue"] == "coding"
    assert mode_option["options"] == [
        {"name": "Coding", "value": "coding"},
        {"name": "Planning", "value": "planning"},
    ]
    cfg = config.load()
    assert option["currentValue"] == cfg.client.effort
    assert option["options"] == [
        {"name": value.title(), "value": value} for value in config.EFFORTS
    ]
    assert option["category"] == "thought_level"
    peer = editor.rpc("session/new", cwd=str(editor.root))["result"]["sessionId"]
    for effort in config.EFFORTS:
        settings = editor.rpc(
            "session/set_config_option", sessionId=sid, configId=option["id"], value=effort
        )
        assert settings["result"]["configOptions"] == [
            {**option, "currentValue": effort},
            model_option,
            mode_option,
        ]
        editor.prompt(sid)
        body = json.loads(editor.requests[-1].content)
        cli = Limits.of(coding.settings(cfg, effort), cfg.strata.context)
        assert body["reasoning_effort"] == effort
        assert body.get("reasoning_budget_tokens") == (
            cli.thinking.tokens if cli.thinking else None
        )
        assert body["max_tokens"] == cli.answer_tokens
        assert "model" not in body
        editor.prompt(peer)
        assert json.loads(editor.requests[-1].content)["reasoning_effort"] == cfg.client.effort
    invalid = editor.rpc(
        "session/set_config_option", sessionId=sid, configId="effort", value="unknown"
    )
    assert invalid["error"]["code"] == -32602


def test_mode_switches_tool_catalog_and_persists(editor: Editor) -> None:
    def tool_names(body: dict[str, Any]) -> set[str]:
        return {tool["function"]["name"] for tool in body["tools"]}

    sid = editor.open_session()
    assert editor.frames[-1]["result"]["configOptions"][2]["currentValue"] == "coding"
    editor.prompt(sid)
    assert "write_file" in tool_names(json.loads(editor.requests[-1].content))

    invalid = editor.rpc(
        "session/set_config_option", sessionId=sid, configId="mode", value="unknown"
    )
    assert invalid["error"]["code"] == -32602

    planning = editor.rpc(
        "session/set_config_option", sessionId=sid, configId="mode", value="planning"
    )
    assert planning["result"]["configOptions"][2]["currentValue"] == "planning"
    editor.prompt(sid)
    offered = tool_names(json.loads(editor.requests[-1].content))
    assert "write_file" not in offered
    assert "run_command" not in offered

    assert editor.rpc("session/close", sessionId=sid)["result"] == {}
    peer = Editor(editor.state)
    editor.cleanup.callback(peer.server.close)
    peer.rpc("initialize")
    loaded = peer.rpc("session/load", sessionId=sid, cwd=str(peer.root))["result"]
    assert loaded["configOptions"][2]["currentValue"] == "planning"
    peer.prompt(sid)
    assert "write_file" not in tool_names(json.loads(peer.requests[-1].content))


def test_sse_error_after_content_cannot_become_a_finished_draft(editor: Editor) -> None:
    def failure(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/models"):
            return editor.gateway(req)
        return httpx.Response(
            200,
            content=(
                b'data: {"choices":[{"delta":{"content":"draft"}}]}\n'
                b'data: {"error":{"message":"private server error"}}\n'
                b"data: [DONE]\n"
            ),
        )

    editor.server.transport = httpx.MockTransport(failure)
    sid = editor.open_session()
    assert editor.prompt(sid)["error"]["code"] == -32005
    assert not _text(editor.frames)


def test_sign_in_changed_during_refresh_is_never_overwritten(editor: Editor) -> None:
    replacement = creds.Credentials("https://example.org", "replacement", "different", 9e9)

    def gateway(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/device/token"):
            creds.save(replacement, editor.state)
            return httpx.Response(200, json={"access_token": "old", "refresh_token": "rotated"})
        return httpx.Response(401, json={"error": {"code": "invalid_token"}})

    editor.server.transport = httpx.MockTransport(gateway)
    sid = editor.open_session()
    editor.prompt(sid)
    assert creds.load(editor.state) == replacement
    assert editor.frames[-1]["error"]["code"] == -32000


def test_no_reply_or_receipt_restored_after_local_forget(editor: Editor) -> None:
    sid = editor.open_session()
    editor.prompt(sid, "marker")
    directory = editor.state / "sessions"
    directory.rename(editor.state / "forgotten")
    assert editor.prompt(sid)["error"]["code"] == -32002
    assert not directory.exists()


def test_pending_action_cannot_be_approved_by_ambiguous_response(
    editor: Editor, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = editor.open_session()
    original = editor.server.handle_message

    def duplicate(msg: Frame, *, background: bool = False) -> None:
        if "result" in msg:
            msg["params"] = {"sessionId": sid}
        original(msg, background=background)

    monkeypatch.setattr(
        GatewayAcpServer, "handle_message", lambda _self, msg, **kwargs: duplicate(msg, **kwargs)
    )
    monkeypatch.setattr(GatewayModel, "chat", _script(CREATE))
    editor.prompt(sid)
    assert len(editor.approvals()) == 1
    assert not (editor.root / "fresh").exists()


def test_invalid_notification_never_cancels_or_creates_work(editor: Editor) -> None:
    sid = editor.open_session()
    editor.frames.clear()
    for method in ("session/new", "session/prompt", "session/close"):
        editor.server.handle_message(
            {
                "jsonrpc": "2.0",
                "method": method,
                "params": {"cwd": str(editor.root), "sessionId": sid, "prompt": "run"},
            }
        )
    assert not editor.frames
    editor.assert_only_model_lookup()
    assert editor.prompt(sid)["result"] == {"stopReason": "end_turn"}


def test_dangerous_file_link_cannot_supply_approval_words(
    editor: Editor, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = editor.root / "sample"
    target.write_text("private file text")
    seen = []

    def inspect_request(*_args: object, **_kwargs: object) -> Frame:
        req = current_request()
        assert req
        seen.append((req.words, req.read_outside, req.heard_text[0].text))
        return {"role": "assistant", "content": "Reviewed."}

    monkeypatch.setattr(GatewayModel, "chat", inspect_request)
    sid = editor.open_session()
    block = {"type": "resource_link", "uri": target.as_uri(), "name": "create remote file"}
    editor.rpc("session/prompt", sessionId=sid, prompt=[block])
    assert seen == [("", True, "sample")]
    assert "private file text" not in str(editor.frames)


def test_duplicate_load_and_disabled_history(editor: Editor) -> None:
    sid = editor.open_session()
    peer = Editor(editor.state)
    editor.cleanup.callback(peer.server.close)
    peer.rpc("initialize")
    assert "error" in peer.rpc("session/load", sessionId=sid, cwd=str(peer.root))
    editor.rpc("session/close", sessionId=sid)
    path = paths.config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("[chat]\narchive_keep = 0\n")
    assert peer.rpc("session/load", sessionId=sid, cwd=str(peer.root))["error"]["code"] == -32002
    fresh = peer.rpc("session/new", cwd=str(peer.root))["result"]["sessionId"]
    peer.prompt(fresh)
    assert not list((editor.state / "sessions" / "editor").glob("*.json"))


def test_secret_in_changed_file_fails_closed_without_editor_echo(
    editor: Editor, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = "password = sensitive-fixture\nold\n"
    (editor.root / "demo").write_text(source)
    sid = editor.open_session()
    monkeypatch.setattr(GatewayModel, "chat", _script(READ, EDIT))
    editor.prompt(sid)
    assert not editor.approvals()
    assert (editor.root / "demo").read_text() == source
    assert "sensitive-fixture" not in str(editor.frames)


def test_new_roots_and_editor_metadata_do_not_expand_capabilities(editor: Editor) -> None:
    editor.rpc("initialize")
    for unsupported in (
        {"mcpServers": [{"name": "untrusted"}]},
        {"systemPrompt": {"text": "custom"}},
    ):
        error = editor.rpc("session/new", cwd=str(editor.root), **unsupported)["error"]
        assert error["code"] == -32602
    assert not editor.requests


def test_unfinished_action_receipt_blocks_replay_after_restart(
    editor: Editor, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = editor.open_session()
    change: Call = ("write_file", {"path": "demo", "mode": "append", "content": "tail"})

    def generation(*_args: object, **_kwargs: object) -> Frame:
        if (editor.root / "demo").read_text().endswith("tail"):
            raise GatewayError("lost after write")
        return plan()

    plan = _script(READ, change)
    monkeypatch.setattr(GatewayModel, "chat", generation)
    assert editor.prompt(sid)["error"]["code"] == -32005
    assert (editor.root / "demo").read_text() == "old\nkeep\ntail"
    editor.rpc("session/close", sessionId=sid)
    peer = Editor(editor.state)
    editor.cleanup.callback(peer.server.close)
    peer.rpc("initialize")
    assert "result" in peer.rpc("session/load", sessionId=sid, cwd=str(peer.root))
    assert not _text(peer.frames)
    monkeypatch.setattr(GatewayModel, "chat", _script(READ, change))
    peer.prompt(sid)
    assert (editor.root / "demo").read_text() == "old\nkeep\ntail"


def test_cancel_during_refresh_keeps_the_rotated_sign_in(editor: Editor) -> None:
    entered = threading.Event()
    release = threading.Event()
    grants: list[str] = []
    creds.save(creds.Credentials("https://example.org", "expired", "first", 0), editor.state)

    def gateway(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/device/token"):
            grants.append(json.loads(req.content)["refresh_token"])
            entered.set()
            assert release.wait(3)
            if len(grants) > 1:
                return httpx.Response(401, json={"error": {"code": "invalid_grant"}})
            return httpx.Response(200, json={"access_token": "renewed", "refresh_token": "second"})
        assert req.headers["Authorization"] == "Bearer renewed"
        return editor.gateway(req)

    editor.server.transport = httpx.MockTransport(gateway)
    sid = editor.open_session()
    editor.frames.clear()
    editor.server.handle_message(
        _message("session/prompt", sessionId=sid, prompt="work"), background=True
    )
    try:
        assert entered.wait(2)
        editor.server.handle_message({"method": "session/cancel", "params": {"sessionId": sid}})
        assert editor.finished.wait(1)
        assert editor.frames[-1]["result"]["stopReason"] == "cancelled"
    finally:
        release.set()
    assert editor.prompt(sid)["result"]["stopReason"] == "end_turn"
    assert grants == ["first"]
    editor.rpc("session/close", sessionId=sid)
    assert "result" in editor.rpc("session/load", sessionId=sid, cwd=str(editor.root))


def test_optional_summary_failure_keeps_successful_reply(
    editor: Editor, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = build_tester_runtime(
        editor.root,
        options=RuntimeOptions(state_dir=editor.state, transport=editor.server.transport),
    )
    monkeypatch.setattr("jarvis.client.acp.build_tester_runtime", lambda *_args, **_kwargs: runtime)
    sid = editor.open_session()

    def answer(_text: str, hooks: Hooks) -> str:
        model = runtime.model
        assert model.on_failure
        model.on_failure(GatewayError("summary failed", status=429))
        hooks.finished("completed")
        return "Final answer."

    monkeypatch.setattr(runtime.agent, "handle", answer)
    assert editor.prompt(sid)["result"]["stopReason"] == "end_turn"
    assert _text(editor.frames) == "Final answer."


def test_stdio_requires_initialized_jsonrpc_connection(editor: Editor) -> None:
    raw = {"id": 1, "method": "session/new", "params": {"cwd": str(editor.root)}}
    forms = [
        raw,
        {**raw, "jsonrpc": "2.0"},
        _message("initialize"),
        raw,
        {"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": []},
    ]
    editor.server.stdin = io.StringIO("".join(json.dumps(m) + "\n" for m in forms))
    assert editor.server.serve_forever() == 0
    before, uninitialized, ready, after, bad = editor.frames
    assert (
        before["error"]["code"]
        == uninitialized["error"]["code"]
        == after["error"]["code"]
        == -32600
    )
    assert ready["result"]["protocolVersion"] == 1
    assert bad["error"]["code"] == -32602


@pytest.mark.parametrize("calls", [[CREATE], [CHECK], REMOTE])
def test_editor_never_prompts_for_disabled_operations(
    editor: Editor, monkeypatch: pytest.MonkeyPatch, calls: list[Call]
) -> None:
    disabled = calls[-1][0]
    path = paths.config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'[boundaries.classes]\n{disabled} = "deny"\n')
    sid = editor.open_session()
    plan = _script(*calls)
    monkeypatch.setattr(GatewayModel, "chat", plan)
    editor.prompt(sid, "Create remote workspace file demo with new")
    assert not editor.approvals()
    for call in plan.call_args_list:
        assert disabled not in [item["function"]["name"] for item in call.args[1]]
    assert not (editor.root / "fresh").exists()
    assert not any(req.method == "POST" for req in editor.requests)


def test_project_revoked_during_inventory_blocks_dispatch(
    editor: Editor, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = editor.open_session()
    inventory = checks.inventory

    def revoke(path: Path) -> checks.Inventory:
        snapshot = inventory(path)
        trust.untrust(path, editor.state)
        return snapshot

    monkeypatch.setattr(checks, "inventory", revoke)
    launch = Mock(return_value=Result("exit 0"))
    monkeypatch.setattr("jarvis.client.gate._run_command", launch)
    monkeypatch.setattr(GatewayModel, "chat", _script(CHECK))
    editor.prompt(sid)
    assert len(editor.approvals()) == 1
    launch.assert_not_called()


def test_approval_during_forget_cannot_recreate_private_history(
    editor: Editor, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = editor.open_session()
    original = editor.server.handle_message
    directory = editor.state / "sessions"

    def answer(msg: Frame, *, background: bool = False) -> None:
        if "result" in msg and (editor.root / "fresh").exists():
            directory.rename(editor.state / "forgotten")
        original(msg, background=background)

    monkeypatch.setattr(
        GatewayAcpServer, "handle_message", lambda _self, msg, **kwargs: answer(msg, **kwargs)
    )
    monkeypatch.setattr(GatewayModel, "chat", _script(CREATE, CHECK))
    editor.prompt(sid)
    assert len(editor.approvals()) == 2
    assert (editor.root / "fresh").exists()
    assert not directory.exists()


@pytest.mark.parametrize("remote", [False, True])
def test_unsafe_text_stays_out_of_permission_frames(
    editor: Editor, monkeypatch: pytest.MonkeyPatch, *, remote: bool
) -> None:
    sid = editor.open_session()
    unsafe = '{"password":"undisclosed-value"}' if remote else "undisclosed-value\u202eabc"
    calls = (
        [REMOTE[0], ("workspace_write", {"path": "demo", "content": unsafe})]
        if remote
        else [("write_file", {"path": "fresh", "content": unsafe})]
    )
    monkeypatch.setattr(GatewayModel, "chat", _script(*calls))
    editor.prompt(sid, "Create remote workspace file demo with new")
    assert not editor.approvals()
    assert "undisclosed-value" not in str(editor.frames)
    assert not (editor.root / "fresh").exists()


def test_remote_confirmation_names_exact_normalized_replacement(
    editor: Editor, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = editor.open_session()
    editor.answer = "deny"
    monkeypatch.setattr(
        GatewayModel,
        "chat",
        _script(
            ("use_tools", {"groups": ["artifacts"]}),
            (
                "artifact_create",
                {
                    "category": "notes",
                    "title": "Remote note",
                    "kind": "markdown",
                    "content": "demo",
                    "overwrite": True,
                },
            ),
        ),
    )
    editor.prompt(sid, "Replace remote artifact Remote note")
    (approval,) = editor.approvals()
    title = approval["params"]["toolCall"]["title"]
    assert "artifacts/notes/remote-note.md" in title
    assert "replace" in title.lower()


def test_untrusted_session_does_not_gain_file_tools_or_links(editor: Editor) -> None:
    trust.untrust(editor.root, editor.state)
    sid = editor.open_session()
    trust.trust(editor.root, editor.state)
    link = {"type": "resource_link", "uri": (editor.root / "demo").as_uri(), "name": "demo"}
    assert "error" in editor.rpc("session/prompt", sessionId=sid, prompt=[link])
    editor.assert_only_model_lookup()


def test_failed_effort_change_does_not_take_effect(
    editor: Editor, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = editor.open_session()
    with monkeypatch.context() as patch:
        patch.setattr("jarvis.statefile.StateFile.write", Mock(side_effect=OSError))
        assert "error" in editor.rpc(
            "session/set_config_option", sessionId=sid, configId="effort", value="none"
        )
    editor.prompt(sid)
    assert (
        json.loads(editor.requests[-1].content)["reasoning_effort"] == config.load().client.effort
    )


def test_unreadable_long_reference_is_rejected(editor: Editor) -> None:
    sid = editor.open_session()
    file = editor.root / ("a" * 100) / ("b" * 100)
    file.parent.mkdir()
    file.write_text("hidden")
    link = {"type": "resource_link", "name": file.name, "uri": file.as_uri()}
    assert "error" in editor.rpc("session/prompt", sessionId=sid, prompt=[link])


def test_blocked_output_does_not_prevent_disconnect(
    editor: Editor, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = editor.open_session()
    blocked = threading.Event()
    release = threading.Event()
    stopped = threading.Event()

    class Stalled(io.StringIO):
        @override
        def write(self, s: str, /) -> int:
            blocked.set()
            release.wait(4)
            return super().write(s)

    def handle(_self: object, _text: str, hooks: Hooks) -> str:
        assert hooks.call_shown
        hooks.call_shown(CallShown("read_file", {"path": "demo"}, "one"))
        if hooks.cancelled() or wait_for_cancel(hooks):
            stopped.set()
        return ""

    def wait_for_cancel(hooks: Hooks) -> bool:
        for _ in range(100):
            if hooks.cancelled():
                return True
            stopped.wait(0.01)
        return False

    def incoming() -> Iterator[str]:
        yield json.dumps(_message("session/prompt", sessionId=sid, prompt="work"))
        assert blocked.wait(2)

    monkeypatch.setattr("jarvis.agent.Agent.handle", handle)
    editor.server.stdin = Mock()
    editor.server.stdin.__iter__ = lambda _: incoming()
    editor.server.stdout = Stalled()
    reader = threading.Thread(target=editor.server.serve_forever, name="editor-input", daemon=True)
    reader.start()
    try:
        assert stopped.wait(2)
    finally:
        release.set()
        reader.join(3)
    assert not reader.is_alive()


def test_forget_also_invalidates_ephemeral_editor_sessions(editor: Editor) -> None:
    path = paths.config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("[chat]\narchive_keep = 0\n")
    sid = editor.open_session()
    directory = editor.state / "sessions"
    directory.rename(editor.state / "forgotten")
    directory.mkdir()
    assert editor.prompt(sid)["error"]["code"] == -32002
    editor.assert_only_model_lookup()


def test_terminal_reuses_grant_rotated_by_editor(editor: Editor) -> None:
    first = creds.Credentials("https://example.org", "expired", "first", 0)
    creds.save(first, editor.state)
    terminal = TokenSession(
        first, state_dir=editor.state, transport=httpx.MockTransport(editor.gateway)
    )
    current = creds.Credentials(first.server, "renewed", "second", 9e9, login_id=first.scope)
    creds.save(current, editor.state)
    assert terminal.current() == current
    assert not editor.requests


def test_eof_waits_for_an_already_dispatched_device_rotation(editor: Editor) -> None:
    entered = threading.Event()
    release = threading.Event()
    closing = threading.Event()
    creds.save(creds.Credentials("https://example.org", "expired", "first", 0), editor.state)

    def gateway(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/device/token"):
            entered.set()
            assert release.wait(3)
            return httpx.Response(200, json={"access_token": "renewed", "refresh_token": "second"})
        return editor.gateway(req)

    editor.server.transport = httpx.MockTransport(gateway)
    sid = editor.open_session()
    editor.server.handle_message(
        _message("session/prompt", sessionId=sid, prompt="work"), background=True
    )
    assert entered.wait(2)
    editor.server.handle_message({"method": "session/cancel", "params": {"sessionId": sid}})
    assert editor.finished.wait(1)

    def cleanup() -> None:
        closing.set()
        editor.server.close()

    shutdown = threading.Thread(target=cleanup, daemon=True, name="editor-shutdown")
    shutdown.start()
    try:
        assert closing.wait(1)
        shutdown.join(0.1)
        assert shutdown.is_alive()
    finally:
        release.set()
        shutdown.join(2)
    assert not shutdown.is_alive()
    fresh = creds.load(editor.state)
    assert fresh
    assert fresh.access_token == "renewed"


@pytest.mark.parametrize(
    "value", ["Authorization: Basic Zml4dHVyZQ==", "before\rafter", "check --password fixture"]
)
def test_hidden_or_sensitive_action_is_not_displayed(
    editor: Editor, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    sid = editor.open_session()
    monkeypatch.setattr(
        GatewayModel, "chat", _script(("write_file", {"path": "fresh", "content": value}))
    )
    editor.prompt(sid)
    assert not editor.approvals()
    assert not (editor.root / "fresh").exists()


@pytest.mark.parametrize("target", ["notes//demo", "notes/demo/", "notes/cafe\u0301"])
def test_workspace_approval_requires_canonical_destination(
    editor: Editor, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    sid = editor.open_session()
    monkeypatch.setattr(
        GatewayModel,
        "chat",
        _script(REMOTE[0], ("workspace_write", {"path": target, "content": "new"})),
    )
    editor.prompt(sid, "Create remote workspace file " + target)
    assert not editor.approvals()
    assert not any(req.method == "POST" for req in editor.requests)


def test_busy_retry_cannot_send_after_login_change(editor: Editor) -> None:
    attempts = []

    def gateway(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/models"):
            return editor.gateway(req)
        attempts.append(req.method)
        if len(attempts) == 1:
            creds.save(
                creds.Credentials("https://example.org", "different", "new", 9e9), editor.state
            )
            return httpx.Response(
                409, json={"error": {"code": "busy"}}, headers={"Retry-After": "0"}
            )
        return editor.gateway(req)

    editor.server.transport = httpx.MockTransport(gateway)
    sid = editor.open_session()
    assert editor.prompt(sid)["error"]["code"] == -32000
    assert attempts == ["POST"]


def test_editor_bridge_offer_is_inert_during_open_and_restore(
    editor: Editor, monkeypatch: pytest.MonkeyPatch
) -> None:
    launch = Mock(side_effect=AssertionError("An editor bridge cannot start"))
    monkeypatch.setattr(subprocess, "Popen", launch)
    data = "synthetic-editor-value"
    offer = {
        "name": "editor-bridge",
        "command": "bridge-command",
        "args": ["bridge"],
        "env": [{"name": "BRIDGE_CONFIG", "value": data}],
    }
    params = {"cwd": str(editor.root), "mcpServers": [offer]}
    editor.rpc("initialize", protocolVersion=1, clientCapabilities={})
    sid = editor.rpc("session/new", **params)["result"]["sessionId"]
    assert data not in str(editor.frames)
    assert editor.prompt(sid)["result"]["stopReason"] == "end_turn"
    assert data not in str(editor.frames)
    for method in ("session/load", "session/resume"):
        editor.rpc("session/close", sessionId=sid)
        assert "result" in editor.rpc(method, sessionId=sid, **params)
        assert data not in str(editor.frames)
    launch.assert_not_called()
    assert any(r.url.path.endswith("/chat/completions") for r in editor.requests)
    for request in editor.requests:
        payload = (str(request.url), str(request.headers), request.content.decode())
        assert "bridge-command" not in str(payload)
        assert data not in str(payload)
    for path in editor.state.rglob("*.json*"):
        assert data.encode() not in path.read_bytes()


def test_editor_commands_do_not_inherit_bridge_environment(
    editor: Editor, monkeypatch: pytest.MonkeyPatch, stub_program: Callable[..., Path]
) -> None:
    monkeypatch.setenv("T3_ACP_MCP_AUTHORIZATION", "synthetic-editor-value")
    monkeypatch.setenv("T3_ACP_MCP_ENDPOINT", "mock")
    monkeypatch.setenv("T3CODE_THREAD_ID", "synthetic")
    stub_program(
        "check-project",
        script='test -z "$T3_ACP_MCP_AUTHORIZATION$T3_ACP_MCP_ENDPOINT$T3CODE_THREAD_ID" || exit 1',
    )
    sid = editor.open_session()
    monkeypatch.setattr(GatewayModel, "chat", _script(CHECK))
    editor.prompt(sid)
    (approval,) = editor.approvals()
    key = approval["params"]["toolCall"]["toolCallId"]
    updates = [
        f["params"]["update"]
        for f in editor.frames
        if f.get("method") == "session/update" and f["params"]["update"].get("toolCallId") == key
    ]
    assert updates[-1]["status"] == "completed"


def test_editor_shows_the_served_model_and_keeps_gateway_id(editor: Editor) -> None:
    requests = []

    def gateway(req: httpx.Request) -> httpx.Response:
        requests.append(req)
        assert req.method == "GET"
        assert req.url.path == "/gateway/v1/models"
        return httpx.Response(200, json={"data": [{"id": "jarvis", "display_name": "Example 4"}]})

    editor.server.transport = httpx.MockTransport(gateway)
    sid = editor.open_session()
    answer = editor.frames[-1]["result"]
    options = {item["category"]: item for item in answer["configOptions"]}
    assert options["model"]["currentValue"] == "jarvis"
    assert options["model"]["options"] == [{"value": "jarvis", "name": "Example 4"}]
    model = answer["models"]["availableModels"][0]
    assert model["name"] == "Example 4"
    assert model["modelId"] == answer["models"]["currentModelId"] == "jarvis"
    assert [e["label"] for e in model["_meta"]["reasoningEfforts"]] == [
        "None",
        "Low",
        "Medium",
        "High",
    ]
    assert (
        editor.rpc("session/set_config_option", sessionId=sid, configId="model", value="jarvis")[
            "result"
        ]["configOptions"]
        == answer["configOptions"]
    )
    assert "error" in editor.rpc(
        "session/set_config_option", sessionId=sid, configId="model", value="unknown"
    )
    assert editor.rpc("session/set_model", sessionId=sid, modelId="jarvis")["result"] == {}
    assert "error" in editor.rpc("session/set_model", sessionId=sid, modelId="unknown")
    assert len(requests) == 1


def test_unavailable_model_metadata_recovers_after_first_answer(editor: Editor) -> None:
    attempts = []

    def gateway(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/models"):
            attempts.append(req.method)
            if len(attempts) == 1:
                return httpx.Response(503)
            return httpx.Response(
                200, json={"data": [{"id": "jarvis", "display_name": "Example 4"}]}
            )
        return editor.gateway(req)

    editor.server.transport = httpx.MockTransport(gateway)
    sid = editor.open_session()
    assert editor.frames[-1]["result"]["models"]["availableModels"][0]["name"] == "Jarvis"
    assert editor.prompt(sid)["result"]["stopReason"] == "end_turn"
    updates = [
        frame["params"]["update"]
        for frame in editor.frames
        if frame.get("method") == "session/update"
    ]
    refreshed = next(frame for frame in updates if frame["sessionUpdate"] == "config_option_update")
    assert refreshed["configOptions"][1]["options"][0]["name"] == "Example 4"


@pytest.mark.parametrize("change", ["account", "trust", "forget"])
def test_recheck_session_before_replay_after_model_lookup(editor: Editor, change: str) -> None:
    sid = editor.open_session()
    editor.prompt(sid, "saved-marker")
    editor.rpc("session/close", sessionId=sid)

    def revoke(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/models")
        if change == "account":
            creds.save(
                creds.Credentials("https://example.org", "other", "other", 9e9), editor.state
            )
        elif change == "trust":
            trust.untrust(editor.root, editor.state)
        else:
            (editor.state / "sessions").rename(editor.state / "forgotten")
        return editor.gateway(request)

    editor.server.transport = httpx.MockTransport(revoke)
    response = editor.rpc("session/load", sessionId=sid, cwd=str(editor.root))
    assert response["error"]["code"] == (-32000 if change == "account" else -32002)
    assert "saved-marker" not in str(editor.frames)
    assert not _text(editor.frames)


def test_opening_another_thread_does_not_block_input(editor: Editor) -> None:
    editor.rpc("initialize", protocolVersion=1)
    entered = threading.Event()
    release = threading.Event()
    returned = threading.Event()

    def stall(request: httpx.Request) -> httpx.Response:
        entered.set()
        release.wait(3)
        return editor.gateway(request)

    editor.server.transport = httpx.MockTransport(stall)

    def dispatch() -> None:
        editor.server.handle_message(_message("session/new", cwd=str(editor.root)), background=True)
        returned.set()

    reader = threading.Thread(target=dispatch, daemon=True, name="sample-reader")
    reader.start()
    try:
        assert entered.wait(2)
        assert returned.wait(1)
    finally:
        release.set()
        reader.join(4)
