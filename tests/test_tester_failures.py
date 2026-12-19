"""The tester build must fail closed when a gateway refuses or interrupts a request."""

import argparse
import io
import json
from typing import TYPE_CHECKING, override
from unittest.mock import Mock

import httpx
import pytest

from jarvis import cli as user_cli
from jarvis import config, paths
from jarvis.audit import AuditLog
from jarvis.cli import commands as user_commands
from jarvis.client import creds, trust
from jarvis.client.cli import CliContext, cmd_login, cmd_logout, cmd_usage
from jarvis.client.client import (
    DeviceStart,
    EditorTransport,
    GatewayError,
    GatewayModel,
    RemoteWorkspaceClient,
    TokenSession,
    get_usage,
    logout_device,
    poll_device_token,
    refresh_credentials,
    start_device_login,
)
from jarvis.client.gate import (
    CommandGate,
    TrustPrompt,
    ensure_folder_trusted,
    file_operations,
    shell_operation,
)
from jarvis.client.runtime import (
    RuntimeOptions,
    build_tester_runtime,
    run_tester_ask,
)
from jarvis.client.runtime import tester_usage_lines as usage_lines
from jarvis.operations import OperationError
from jarvis.policy import Origin
from jarvis.tui.app import TuiOptions, run_tui
from jarvis.tui.console import TuiConsole
from jarvis.tui.footer import StatusInfo
from jarvis.tui.slash import handle_slash

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from jarvis.model import Delta

SERVER = "https://example.com"
SAVED = creds.Credentials(SERVER, "access", "refresh", 9e9)
START = DeviceStart("device", "ABCD-EFGH", SERVER, "", 15, 2)


def session_for(handler: Callable[[httpx.Request], httpx.Response]) -> TokenSession:
    return TokenSession(SAVED, transport=httpx.MockTransport(handler))


def offline(_request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("offline")


@pytest.mark.parametrize("stream", [True, False])
def test_transport_failures_are_gateway_errors(stream: bool) -> None:
    model = GatewayModel(session_for(offline))
    assert not model.is_loaded()
    with pytest.raises(GatewayError) as caught:
        model.chat([], [], on_delta=(lambda _: None) if stream else None)
    assert caught.value.code == "network"


@pytest.mark.parametrize("payload", [b"data: bad\n", b'data: {"choices":[]}\n', b""])
def test_invalid_or_incomplete_stream_cannot_be_used(payload: bytes) -> None:
    model = GatewayModel(session_for(lambda _: httpx.Response(200, content=payload)))
    with pytest.raises(GatewayError):
        model.chat([], [], on_delta=lambda _: None)


@pytest.mark.parametrize("payload", [b"null", b"[]", b"not json"])
def test_bad_replies_fail_as_gateway_errors(payload: bytes) -> None:
    session = session_for(lambda _: httpx.Response(200, content=payload))
    model = GatewayModel(session)
    assert not model.probe().reachable
    with pytest.raises(GatewayError):
        model.chat([], [])
    with pytest.raises(GatewayError):
        get_usage(session)
    with pytest.raises(GatewayError):
        RemoteWorkspaceClient(session).list_dir()


def test_error_listing_artifacts_does_not_look_like_an_empty_workspace() -> None:
    remote = RemoteWorkspaceClient(session_for(offline))
    with pytest.raises(OperationError):
        remote.list_all("plans")


def test_local_file_tools_never_read_or_write_jarvis_state() -> None:
    creds.save(SAVED)
    root = paths.state_dir().parent
    relative = creds.auth_path().relative_to(root).as_posix()
    ops = {op.name: op for op in file_operations(root)}
    assert not ops["read_file"].run({"path": relative}).ok
    assert not ops["write_file"].run({"path": relative, "content": "bad"}).ok
    assert not ops["list_files"].run({"path": paths.state_dir().name}).ok
    assert "access_token" not in ops["search_files"].run({"query": "access_token"}).text
    assert creds.load() == SAVED


@pytest.mark.parametrize("reason", ["access_denied", "expired_token", "invalid_grant"])
def test_device_refusal_never_persists_tokens(reason: str) -> None:
    def reject(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/device/start":
            return httpx.Response(
                200, json={"user_code": "code", "device_code": "d", "verification_uri": SERVER}
            )
        return httpx.Response(400, json={"error": reason, "error_description": "denied"})

    transport = httpx.MockTransport(reject)
    ctx = CliContext(prompt=lambda _: SERVER, transport=transport, stream=io.StringIO())
    assert cmd_login(argparse.Namespace(), ctx=ctx) == 1
    assert not creds.auth_path().exists()
    with pytest.raises(GatewayError) as caught:
        refresh_credentials(SAVED, transport=transport)
    assert caught.value.code == reason


def test_device_backoff_and_expiry() -> None:
    pauses: list[float] = []
    transport = httpx.MockTransport(lambda _: httpx.Response(400, json={"error": "slow_down"}))
    with pytest.raises(GatewayError) as caught:
        poll_device_token(
            SERVER, START, transport=transport, clock=lambda: sum(pauses), sleep=pauses.append
        )
    assert pauses == [7, 12]
    assert caught.value.code == "expired_token"


def test_offline_sign_in_and_logout() -> None:
    transport = httpx.MockTransport(offline)
    for call in (
        lambda: start_device_login(SERVER, transport=transport),
        lambda: poll_device_token(SERVER, START, transport=transport),
        lambda: refresh_credentials(SAVED, transport=transport),
    ):
        with pytest.raises(GatewayError) as caught:
            call()
        assert caught.value.code == "network"
    assert not logout_device(SAVED, transport=transport)
    ctx = CliContext(transport=transport)
    assert cmd_login(argparse.Namespace(server=SERVER), ctx=ctx) == 1
    creds.save(SAVED)
    args = argparse.Namespace()
    assert cmd_usage(args, ctx=ctx) == 1
    assert args.usage_answer == {}
    assert cmd_logout(args, ctx=ctx) == 0
    assert not args.logout_answer["revoked"]
    assert creds.load() is None
    assert cmd_logout(args, ctx=ctx) == 0
    assert not args.logout_answer["signed_out"]


def test_refresh_once_on_refusal_and_before_expiry() -> None:
    attempts: list[str] = []

    def reply(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/device/token":
            return httpx.Response(200, json={"access_token": "next", "refresh_token": "rotated"})
        attempts.append(request.headers["Authorization"])
        return httpx.Response(401, json={"error": {"type": "invalid_token"}})

    session = session_for(reply)
    with pytest.raises(GatewayError) as denied:
        get_usage(session)
    assert denied.value.status == 401
    assert attempts == ["Bearer access", "Bearer next"]
    assert session.refresh_after_401("access").refresh_token == "rotated"
    elapsed = TokenSession(SAVED, clock=lambda: 9e9, transport=httpx.MockTransport(reply))
    assert elapsed.current().expires_at == pytest.approx(9e9 + 3600, abs=0)
    assert creds.load() == elapsed.current()


def test_stream_assembles_tool_arguments_and_usage() -> None:
    def reply(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["tool_choice"]["function"]["name"] == "list_files"
        call = {"index": 0, "id": "one", "function": {"name": "list_files", "arguments": "{"}}
        events = [
            {"choices": [{"delta": {"tool_calls": [call]}}]},
            {
                "choices": [
                    {
                        "delta": {"tool_calls": [{"index": 0, "function": {"arguments": "}"}}]},
                        "finish_reason": "tool_calls",
                    }
                ]
            },
            {"usage": {"prompt_tokens": 12}, "timings": {"predicted_ms": 25}, "choices": []},
        ]
        chunks = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
        return httpx.Response(200, text=f": keep-alive\n{chunks}data: [DONE]\n")

    deltas: list[Delta] = []
    model = GatewayModel(session_for(reply))
    result = model.chat(
        [], [{"type": "function"}], require_tool="list_files", on_delta=deltas.append
    )
    assert result["tool_calls"] == [
        {"id": "one", "type": "function", "function": {"name": "list_files", "arguments": "{}"}}
    ]
    assert result["usage"]["prompt_tokens"] == 12
    assert result["timings"]["predicted_ms"] == 25
    assert result["finish_reason"] == "tool_calls"
    assert "".join(d.arguments for d in deltas) == "{}"


def test_rejected_operations_never_report_success() -> None:
    session = session_for(lambda _: httpx.Response(403, text="unavailable"))
    assert not GatewayModel(session).probe().reachable
    assert "403" in usage_lines(session)[0]
    with pytest.raises(GatewayError) as caught:
        GatewayModel(session).chat([], [], on_delta=lambda _: None)
    assert caught.value.status == 403
    workspace = RemoteWorkspaceClient(session)
    path = "artifacts/notes/x.md"
    for op in workspace.workspace_operations():
        result = op.run({"path": path, "content": "text"})
        assert not result.ok
        assert not result.acted
    for call in (
        lambda: workspace.create(path, b"x", overwrite=True),
        lambda: workspace.update(path, b"x"),
        lambda: workspace.delete(path),
    ):
        with pytest.raises(OperationError):
            call()


def cancel(_prompt: str) -> str:
    raise EOFError


def test_cancelled_prompts_fail_closed(tmp_path: Path) -> None:
    assert cmd_login(argparse.Namespace(), ctx=CliContext(prompt=cancel)) == 2
    assert cmd_login(argparse.Namespace(), ctx=CliContext(prompt=lambda _: "")) == 2
    assert not ensure_folder_trusted(tmp_path, io=TrustPrompt(prompt=cancel))
    assert not trust.is_trusted(tmp_path)
    assert (
        not shell_operation(tmp_path, CommandGate(prompt=cancel))
        .run({"command": "echo test"})
        .acted
    )
    opts = RuntimeOptions(prompt=cancel)
    assert run_tester_ask("hi", folder=tmp_path, options=opts) == 2
    assert (
        run_tui(
            TuiOptions(
                folder=tmp_path,
                no_voice=True,
                console=TuiConsole(file=io.StringIO(), force_terminal=False),
                prompt_fn=cancel,
            )
        )
        == 2
    )
    trust.trust(tmp_path)
    assert run_tester_ask("hi", folder=tmp_path, options=opts) == 2
    assert (
        run_tui(
            TuiOptions(
                folder=tmp_path,
                no_voice=True,
                console=TuiConsole(file=io.StringIO(), force_terminal=False),
                prompt_fn=cancel,
            )
        )
        == 2
    )


def test_web_read_marks_outside_text_and_reports_refusals(tmp_path: Path) -> None:
    creds.save(SAVED)

    def gateway(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/gateway/v1/web/read"
        if json.loads(request.content)["url"] == SERVER:
            return httpx.Response(200, json={"text": "outside", "ok": True})
        return httpx.Response(403, json={"error": {"message": "refused"}})

    opts = RuntimeOptions(transport=httpx.MockTransport(gateway))
    op = build_tester_runtime(tmp_path, options=opts).registry.get("web_read")
    assert op is not None
    page = op.run({"url": SERVER})
    assert page.origin == Origin.WEB
    assert page.reference == SERVER
    denied = op.run({"url": SERVER + "/denied"})
    assert not denied.ok
    assert not denied.reference


@pytest.mark.parametrize(
    ("command", "code"),
    [
        (["status"], 0),
        (["doctor"], 1),
        (["model"], 1),
        (["usage"], 1),
        (["trust"], 0),
        (["trust", "--remove", "missing"], 1),
        (["update"], 0),
        (["unknown"], 2),
        (["--help"], 0),
    ],
)
def test_signed_out_agent_contract(
    command: list[str], code: int, capsys: pytest.CaptureFixture[str]
) -> None:
    assert user_cli.main(["--agent", *command]) == code
    record = json.loads(capsys.readouterr().out)
    assert record["ok"] is (code == 0)
    assert record["exit"] == code


def test_signed_in_cli_probes_only_models(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    creds.save(SAVED)

    def probe(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/gateway/v1/spotify/status":
            return httpx.Response(200, json={"configured": False, "linked": False})
        assert request.url.path == "/gateway/v1/models"
        return httpx.Response(200, json={"data": [{"id": "test-model", "context_length": 256}]})

    monkeypatch.setattr(user_commands, "TokenSession", lambda *_a, **_kw: session_for(probe))
    assert user_cli.main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["model_reachable"]
    assert user_cli.main(["status", "--agent"]) == 0
    assert json.loads(capsys.readouterr().out)["model"] == "test-model"
    assert user_cli.main(["model", "--agent"]) == 0
    assert json.loads(capsys.readouterr().out)["context"] == 256
    monkeypatch.setattr(user_commands, "TokenSession", lambda *_a, **_kw: session_for(offline))
    assert user_cli.main(["model"]) == 1
    assert user_cli.main(["doctor"]) == 1


def test_trust_listing_rejects_non_paths_and_masks_secrets(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    hidden = "Bearer " + "x" * 24
    folder = str(tmp_path / hidden)
    path = trust.trust_path()
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"folders": ["relative", "", None, folder]}))
    assert trust.trusted_paths() == [folder]
    for flags in ([], ["--agent"]):
        assert user_cli.main(["trust", *flags]) == 0
        assert hidden not in capsys.readouterr().out


def test_trust_hides_named_secrets_in_folder_components(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = tmp_path / "token=example-value" / "project"
    audit_path = tmp_path / "audit.jsonl"
    prompt = TrustPrompt(prompt=lambda _: "y", audit=AuditLog(audit_path))
    assert ensure_folder_trusted(folder, io=prompt)
    assert trust.is_trusted(folder)
    assert "example-value" not in audit_path.read_text()
    for flags in ([], ["--agent"], ["--remove", str(folder)]):
        assert user_cli.main(["trust", *flags]) == 0
        output = capsys.readouterr().out
        assert "example-value" not in output
        assert "project" in output
    assert not trust.is_trusted(folder)


@pytest.mark.parametrize("slug", ["new/", "comments/abc123/post/"])
def test_reddit_read_falls_back_to_scoped_evidence_only(tmp_path: Path, slug: str) -> None:
    creds.save(SAVED)
    calls = []

    def gateway(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, json.loads(request.content)))
        if request.url.path.endswith("read"):
            return httpx.Response(
                200,
                json={
                    "ok": False,
                    "text": "Could not complete the web lookup. Check the query or public URL.",
                },
            )
        return httpx.Response(200, json={"ok": True, "text": "1. Indexed post"})

    opts = RuntimeOptions(transport=httpx.MockTransport(gateway))
    op = build_tester_runtime(tmp_path, options=opts).registry.get("web_read")
    assert op
    result = op.run({"url": f"https://old.reddit.com/r/Coffee/{slug}"})
    assert result.origin == Origin.WEB
    assert "Indexed post" in result.text
    assert "snippet" in result.text.lower()
    assert calls[-1][1]["query"].startswith("site:reddit.com/r/Coffee")
    assert len(calls) == 2
    for address in (
        "https://reddit.com.example.org/r/Coffee/new/",
        "https://example.org/",
        "http://127.0.0.1/",
    ):
        assert not op.run({"url": address}).ok
    assert len(calls) == 5


def test_reddit_limits_are_not_retried(tmp_path: Path) -> None:
    creds.save(SAVED)
    calls = []

    def gateway(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(429, json={"error": {"message": "Usage limit reached"}})

    opts = RuntimeOptions(transport=httpx.MockTransport(gateway))
    op = build_tester_runtime(tmp_path, options=opts).registry.get("web_read")
    assert op
    assert not op.run({"url": "https://www.reddit.com/r/Coffee/new/"}).ok
    assert len(calls) == 1


def test_model_menu_selects_only_advertised_models(tmp_path: Path) -> None:
    sent: list[dict[str, object]] = []

    def backend(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "first", "context_length": 8192},
                        {"id": "second", "context_length": 16384},
                        {"id": "second"},
                        {"id": "bad\nname"},
                        {"id": ""},
                        {},
                    ]
                },
            )
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    model = GatewayModel(session_for(backend))
    windows: list[int] = []
    model.on_context_window = windows.append
    assert model.probe().name == "first"
    ctx = Mock()
    ctx.runtime.model = model
    ctx.status = StatusInfo(str(tmp_path), model="first", context_pct=50)
    ctx.runtime.agent.context_use.return_value = Mock(used=4096, window=16384)
    out = io.StringIO()
    ctx.console = TuiConsole(file=out)
    ctx.prompt_fn = lambda _: "2"
    assert handle_slash("/model", ctx)
    text = out.getvalue()
    assert "1. first" in text
    assert "2. second" in text
    assert "3." not in text
    assert "jarvisctl" not in text
    assert "gateway" not in text
    assert "read-only" not in text
    assert ctx.status.model == "second"
    assert ctx.status.context_pct == 25
    assert windows[-1] == 16384
    assert model.probe().name == "second"
    ctx.prompt_fn = lambda _: "unknown"
    assert handle_slash("/model", ctx)
    model.chat([], [])
    assert sent[0]["model"] == "second"


def test_model_menu_keeps_failure_details_private() -> None:
    ctx = Mock()
    ctx.runtime.model = GatewayModel(session_for(offline))
    ctx.status = StatusInfo("work", model="previous")
    out = io.StringIO()
    ctx.console = TuiConsole(file=out)
    assert handle_slash("/model", ctx)
    assert ctx.status.model == "previous"
    assert "Could not load models" in out.getvalue()
    assert "example.com" not in out.getvalue()


@pytest.mark.parametrize("disabled", ["web_search", "reddit_search", "reddit_read"])
def test_web_read_respects_disabled_reddit_routes(tmp_path: Path, disabled: str) -> None:
    creds.save(SAVED)
    calls = []

    def gateway(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json={"ok": False, "text": "Reddit thread is not archived yet."})

    cfg = config.Config()
    cfg.boundaries.classes[disabled] = "deny"
    opts = RuntimeOptions(transport=httpx.MockTransport(gateway))
    op = build_tester_runtime(tmp_path, cfg=cfg, options=opts).registry.get("web_read")
    assert op
    assert not op.run({"url": "https://old.reddit.com/r/Coffee/comments/abc123/post/"}).ok
    assert calls == ([] if disabled == "reddit_read" else ["/gateway/v1/web/read"])


def test_read_only_sign_in_never_starts_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    creds.save(SAVED)
    send = Mock(return_value=httpx.Response(400, json={"error": "invalid_grant"}))
    session = TokenSession(SAVED, clock=lambda: 9e9, transport=httpx.MockTransport(send))
    monkeypatch.setattr("jarvis.client.creds.os.access", lambda *_args: False)
    with pytest.raises(GatewayError, match="read-only") as problem:
        session.current()
    assert problem.value.code == "storage"
    send.assert_not_called()
    assert creds.load() == SAVED


def test_expired_grant_without_description_gives_recovery_step() -> None:
    transport = httpx.MockTransport(lambda _: httpx.Response(400, json={"error": "invalid_grant"}))
    with pytest.raises(GatewayError, match="jarvis login"):
        refresh_credentials(SAVED, transport=transport)


@pytest.mark.parametrize("kind", ["dns", "connect", "model"])
def test_generation_reconnects_only_before_dispatch(kind: str) -> None:
    attempts: list[bytes] = []
    phases: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        attempts.append(request.content)
        if len(attempts) == 1:
            if kind == "dns":
                raise httpx.ConnectError("temporary failure")
            if kind == "connect":
                raise httpx.ConnectTimeout("no connection")
            return httpx.Response(
                503,
                headers={"Retry-After": "0", "Jarvis-Dispatch": "not-started"},
                json={"error": {"type": "upstream", "message": "Unavailable"}},
            )
        return httpx.Response(200, json={"choices": [{"message": {"content": "Ready."}}]})

    model = GatewayModel(session_for(handle))
    model.on_phase = phases.append
    result = model.chat([{"role": "user", "content": "Example"}], [])
    assert result["content"] == "Ready."
    assert len(attempts) == 2
    assert attempts[0] == attempts[1]
    assert phases == [
        "Requesting model output",
        "Retrying Jarvis request (1/2)",
        "Waiting for model output",
    ]


def test_successive_model_steps_do_not_report_retries() -> None:
    transport = Mock(
        return_value=httpx.Response(200, json={"choices": [{"message": {"content": "Ready."}}]})
    )
    model = GatewayModel(session_for(transport))
    phases: list[str] = []
    model.on_phase = phases.append

    for _ in range(2):
        assert model.chat([], [])["content"] == "Ready."

    assert transport.call_count == 2
    assert phases == ["Requesting model output", "Waiting for model output"] * 2


@pytest.mark.parametrize("error", [httpx.ReadTimeout, httpx.WriteError, httpx.RemoteProtocolError])
def test_transport_after_dispatch_is_never_replayed(error: type[httpx.HTTPError]) -> None:
    transport = Mock(side_effect=error("private details"))
    model = GatewayModel(session_for(transport))
    with pytest.raises(GatewayError) as failure:
        model.chat([], [], on_delta=lambda _: None)
    assert failure.value.code == "network"
    assert "private details" not in str(failure.value)
    transport.assert_called_once()


@pytest.mark.parametrize("editor", [True, False])
def test_response_body_connect_error_never_replays_partial_stream(*, editor: bool) -> None:
    class Cut(httpx.SyncByteStream):
        @override
        def __iter__(self) -> Iterator[bytes]:
            yield b'data: {"choices":[{"delta":{"content":"part"}}]}\n\n'
            raise httpx.ConnectError("already open")

    transport = Mock(return_value=httpx.Response(200, stream=Cut()))
    session = session_for(transport)
    if editor:
        session.transport = EditorTransport(session.transport)
    model = GatewayModel(session)
    received: list[str] = []
    with pytest.raises(GatewayError):
        model.chat([], [], on_delta=lambda d: received.append(d.text))
    assert received == ([] if editor else ["part"])
    transport.assert_called_once()


def test_warning_output_error_does_not_interrupt_generation() -> None:
    warning = Mock(side_effect=OSError("output unavailable"))
    response = httpx.Response(
        200,
        headers={"X-Jarvis-Usage-Warning": "sample at 80%"},
        content=b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
        b"data: [DONE]\n\n",
    )
    send = Mock(return_value=response)
    model = GatewayModel(session_for(send), on_warning=warning)
    pieces: list[str] = []
    assert model.chat([], [], on_delta=lambda d: pieces.append(d.text))["content"] == "ok"
    assert pieces == ["ok"]
    send.assert_called_once()
    warning.assert_called_once()


def test_dynamic_page_uses_indexed_public_links_without_query(tmp_path: Path) -> None:
    creds.save(SAVED)
    calls = []

    def gateway(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content))
        if request.url.path.endswith("/read"):
            return httpx.Response(
                200,
                json={"ok": False, "text": "This page has no readable text. Try another source."},
            )
        return httpx.Response(
            200,
            json={
                "ok": True,
                "text": "1. Release notes\n   https://example.org/news/update/123\n   Details",
            },
        )

    opts = RuntimeOptions(transport=httpx.MockTransport(gateway))
    op = build_tester_runtime(tmp_path, options=opts).registry.get("web_read")
    assert op
    result = op.run({"url": "https://example.org/news/update?private=unused#fragment"})
    assert result.ok
    assert result.origin == Origin.WEB
    assert "snippets" in result.text
    assert not result.reference
    assert "Release notes" in result.text
    assert calls[-1]["query"].startswith("site:example.org/news/update")
    assert "unused" not in str(calls[-1])
    assert "fragment" not in str(calls[-1])


@pytest.mark.parametrize(
    "address",
    [
        "https://name@site.example/news",
        "https://site.example:8443/news",
        "https://127.0.0.1/news",
        "https://host.local/news",
        "https://host.internal/news",
        "https://site.example/share/token123",
        "https://site.example/notes/a%2Fb",
        "https://site.example/news/%2Fhidden",
        "https://old.reddit.com/r/private/unlisted/",
    ],
)
def test_dynamic_page_does_not_search_private_addresses(tmp_path: Path, address: str) -> None:
    creds.save(SAVED)
    send = Mock(
        return_value=httpx.Response(
            200, json={"ok": False, "text": "This page has no readable text."}
        )
    )
    opts = RuntimeOptions(transport=httpx.MockTransport(send))
    op = build_tester_runtime(tmp_path, options=opts).registry.get("web_read")
    assert op
    assert not op.run({"url": address}).ok
    send.assert_called_once()


@pytest.mark.parametrize("disable_search", [True, False])
def test_dynamic_page_keeps_search_boundaries(tmp_path: Path, *, disable_search: bool) -> None:
    creds.save(SAVED)
    cfg = config.Config()
    if disable_search:
        cfg.boundaries.classes["web_search"] = "deny"
    calls = []

    def gateway(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content))
        if request.url.path.endswith("/read"):
            return httpx.Response(
                200, json={"ok": False, "text": "This page has no readable text."}
            )
        return httpx.Response(
            200,
            json={
                "ok": True,
                "text": (
                    "1. Other site\n   https://example.org.evil.test/news/update/123\n"
                    "   Wrong site\n2. Other section\n   https://example.org/news/updates/123\n"
                    "   Wrong path"
                ),
            },
        )

    opts = RuntimeOptions(transport=httpx.MockTransport(gateway))
    op = build_tester_runtime(tmp_path, cfg=cfg, options=opts).registry.get("web_read")
    assert op
    result = op.run({"url": "https://example.org/news/update", "find": "private phrase"})
    assert not result.ok
    assert "Wrong" not in result.text
    assert len(calls) == (1 if disable_search else 2)
    if not disable_search:
        assert "private phrase" not in str(calls[-1])
        assert "after:" in calls[-1]["query"]


def test_dynamic_article_keeps_only_its_own_entry(tmp_path: Path) -> None:
    creds.save(SAVED)
    calls = []

    def gateway(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content))
        if request.url.path.endswith("/read"):
            return httpx.Response(
                200, json={"ok": False, "text": "This page has no readable text."}
            )
        return httpx.Response(
            200,
            json={
                "ok": True,
                "text": (
                    "Results for 'query':\n"
                    "1. Older\n   https://example.org/product/news/update/112/old\n   Wrong item\n"
                    "2. Release\n   https://example.org/product/news/update/11/name\n   New details"
                ),
            },
        )

    opts = RuntimeOptions(transport=httpx.MockTransport(gateway))
    op = build_tester_runtime(tmp_path, options=opts).registry.get("web_read")
    assert op
    result = op.run({"url": "https://example.org/product/news/update/11/private-slug"})
    assert result.ok
    assert "New details" in result.text
    assert "Wrong item" not in result.text
    assert calls[-1]["query"] == "site:example.org/product/news/update/11"
    assert "private-slug" not in str(calls[-1])
    assert "after:" not in calls[-1]["query"]
    assert len(calls) == 2


def test_dynamic_page_stops_at_search_limit(tmp_path: Path) -> None:
    creds.save(SAVED)
    requests = []

    def gateway(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        if request.url.path.endswith("/read"):
            return httpx.Response(
                200, json={"ok": False, "text": "This page has no readable text."}
            )
        return httpx.Response(429, json={"error": {"message": "Usage limit reached"}})

    opts = RuntimeOptions(transport=httpx.MockTransport(gateway))
    op = build_tester_runtime(tmp_path, options=opts).registry.get("web_read")
    assert op
    result = op.run({"url": "https://example.org/blog"})
    assert not result.ok
    assert "Usage limit reached" in result.text
    assert requests == ["/gateway/v1/web/read", "/gateway/v1/web/search"]


def test_dynamic_listing_recovers_when_engines_reject_path_query(tmp_path: Path) -> None:
    creds.save(SAVED)
    calls = []

    def gateway(request: httpx.Request) -> httpx.Response:
        args = json.loads(request.content)
        calls.append(args)
        if request.url.path.endswith("/read"):
            return httpx.Response(
                200, json={"ok": False, "text": "This page has no readable text."}
            )
        if "after:" in args["query"]:
            return httpx.Response(
                200, json={"ok": False, "text": "Search is unavailable right now."}
            )
        return httpx.Response(
            200,
            json={
                "ok": True,
                "text": (
                    "1. Other\n   https://example.org/product/news/other\n   Wrong section\n"
                    "2. Update\n   https://example.org/product/news/update/5\n   Release notes"
                ),
            },
        )

    opts = RuntimeOptions(transport=httpx.MockTransport(gateway))
    op = build_tester_runtime(tmp_path, options=opts).registry.get("web_read")
    assert op
    result = op.run({"url": "https://example.org/product/news/update?secret=1", "find": "private"})
    assert result.ok
    assert "Release notes" in result.text
    assert "Wrong section" not in result.text
    assert len(calls) == 3
    assert calls[-1] == {"query": "site:example.org product news update patch notes", "count": 5}
