"""Client requests cross the shared gate, including failures before the operation runs."""

import base64
import io
import json
import os
import shutil
import sys
import threading
import time
from argparse import Namespace
from contextlib import nullcontext
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock

import httpx
import pytest
from PIL import Image

from jarvis import config
from jarvis.agent import Hooks
from jarvis.audit import digest_text
from jarvis.cli.commands import cmd_tools
from jarvis.client.client import GatewayError, RemoteWorkspaceClient, TokenSession
from jarvis.client.gate import preview_browser, run_local_command
from jarvis.client.preview import snapshot
from jarvis.client.recovery import Journal
from jarvis.model import Delta
from jarvis.operations import (
    ArgumentError,
    Result,
    UncertainOutcomeError,
    current_request,
    request_scope,
    validate_args,
)
from jarvis.policy import Origin, action_hash
from jarvis.tui import app
from jarvis.tui.app import TuiOptions, run_tui
from jarvis.tui.composer import SLASH_COMMANDS
from jarvis.tui.console import TuiConsole
from jarvis.tui.modes import PermissionMode, next_mode

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping
    from pathlib import Path

    from jarvis.agent.hooks import CallShown
from jarvis.client import checks, creds, project, trust
from jarvis.client.gate import CommandGate, file_operations
from jarvis.client.runtime import (
    RuntimeOptions,
    build_tester_runtime,
)
from jarvis.client.runtime import TesterRuntime as ClientRuntime

type Call = tuple[str, dict[str, Any]]
READ: Call = ("read_file", {"path": "widget.py"})
EDIT: Call = ("write_file", {"path": "widget.py", "mode": "edit", "find": "old", "content": "new"})


@pytest.fixture
def runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ClientRuntime:
    monkeypatch.setattr("jarvis.client.runtime.preview_browser", lambda _: "synthetic")
    root = tmp_path / "root"
    root.mkdir()
    trust.trust(root, tmp_path)
    creds.save(
        creds.Credentials("https://example.org", "access", "refresh", 9e9), state_dir=tmp_path
    )
    (root / "widget.py").write_bytes(b"old\r\nkeep\r\n")
    return build_tester_runtime(
        root,
        options=RuntimeOptions(
            state_dir=tmp_path,
            transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json={"data": [{"id": "test"}]})
            ),
            prompt=lambda _: "n",
        ),
    )


def _script(*calls: Call, final: str = "Finished.", correction: str = "") -> Mock:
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
        for i, (name, args) in enumerate(calls)
    ]
    replies = [final, correction] if correction else [final]
    return Mock(
        side_effect=[*messages, *({"role": "assistant", "content": text} for text in replies)]
    )


def drive(
    runtime: ClientRuntime, *calls: Call, prompt: str = "Repair the component"
) -> list[CallShown]:
    runtime.model.chat = _script(*calls)
    shown: list[CallShown] = []
    runtime.agent.handle(prompt, Hooks(call_shown=shown.append))
    return shown


def test_completion_lead_does_not_double_count_a_write(runtime: ClientRuntime) -> None:
    runtime.gate.yolo = True
    final = "Done. I edited widget.py and read it back."
    runtime.model.chat = _script(READ, EDIT, READ, final=final)
    assert runtime.agent.handle("Repair the component", Hooks()) == final
    assert (runtime.folder / "widget.py").read_bytes() == b"new\r\nkeep\r\n"
    assert isinstance(runtime.model.chat, Mock)
    assert runtime.model.chat.call_count == 4


def test_completion_lead_cannot_hide_a_failed_command(runtime: ClientRuntime) -> None:
    runtime.gate.yolo = True
    command: Call = ("run_command", {"command": "exit 1"})
    final = "Done. The build is green."
    correction = "The build failed."
    runtime.model.chat = _script(READ, EDIT, command, final=final, correction=correction)
    assert runtime.agent.handle("Repair the component and check the build", Hooks()) == correction
    assert (runtime.folder / "widget.py").read_bytes() == b"new\r\nkeep\r\n"
    assert isinstance(runtime.model.chat, Mock)
    assert runtime.model.chat.call_count == 5


def test_completion_lead_cannot_hide_a_second_failed_edit(runtime: ClientRuntime) -> None:
    runtime.gate.yolo = True
    other = runtime.folder / "other.py"
    other.write_text("different")
    second: Call = ("write_file", {**EDIT[1], "path": "other.py"})
    final = "Done. I edited other.py."
    correction = "The second edit failed."
    runtime.model.chat = _script(
        READ, EDIT, ("read_file", {"path": "other.py"}), second, final=final, correction=correction
    )
    assert runtime.agent.handle("Repair both files", Hooks()) == correction
    assert (runtime.folder / "widget.py").read_bytes() == b"new\r\nkeep\r\n"
    assert other.read_text() == "different"
    assert isinstance(runtime.model.chat, Mock)
    assert runtime.model.chat.call_count == 6


@pytest.mark.parametrize("mode", ["ask", "auto", "yolo"])
@pytest.mark.parametrize("source", ["list", "first", "later", "owner", "read"])
def test_real_gate_edits_discovered_file(runtime: ClientRuntime, mode: str, source: str) -> None:
    runtime.gate.yolo = mode == "yolo"
    if mode == "ask":
        runtime.gate.confirm_edit = lambda _: True
    calls: list[Call] = []
    if source == "list":
        calls.append(("list_files", {}))
    if source == "later":
        (runtime.folder / "alpha").write_text("old")
    if source in {"first", "later"}:
        calls.append(("search_files", {"query": "old"}))
    correction: Call = ("write_file", {**EDIT[1], "find": "new", "content": "fixed"})
    drive(
        runtime,
        *calls,
        READ,
        EDIT,
        READ,
        correction,
        prompt="Repair widget.py" if source == "owner" else "Repair the component",
    )
    assert (runtime.folder / "widget.py").read_bytes() == b"fixed\r\nkeep\r\n"


def test_editor_prose_does_not_authorize_another_path(runtime: ClientRuntime) -> None:
    runtime.registry.local_cli = False
    (runtime.folder / "other").write_text("old widget.py")
    shown = drive(runtime, ("search_files", {"query": "old"}), READ, EDIT, EDIT)
    assert (runtime.folder / "widget.py").read_bytes().startswith(b"old")
    writes = [x for x in shown if x.op == "write_file"]
    assert len(writes) == 2
    assert all(x.text and not x.ok for x in writes)
    outcomes = [
        r
        for r in map(json.loads, (runtime.folder.parent / "audit.jsonl").read_text().splitlines())
        if r["event"] == "tool_outcome"
    ]
    assert [r["outcome"] for r in outcomes] == ["ok", "ok", "denied", "repeated"]
    assert len({r["attempt"] for r in outcomes}) == 4
    assert not any(r["started"] for r in outcomes[2:])
    assert "widget" not in str(outcomes)


def test_editor_prose_even_after_listing_and_same_leaf(runtime: ClientRuntime) -> None:
    runtime.registry.local_cli = False
    (runtime.folder / "other").write_text("Change widget.py")
    drive(runtime, ("list_files", {}), READ, ("read_file", {"path": "other"}), EDIT)
    assert (runtime.folder / "widget.py").read_bytes().startswith(b"old")
    (runtime.folder / "sub").mkdir()
    (runtime.folder / "sub/widget.py").write_text("old")
    drive(
        runtime,
        ("list_files", {}),
        ("read_file", {"path": "sub/widget.py"}),
        ("write_file", {**EDIT[1], "path": "sub/widget.py"}),
    )
    assert (runtime.folder / "sub/widget.py").read_text() == "old"


def test_no_implicit_overwrite_or_stale_write(runtime: ClientRuntime) -> None:
    path = runtime.folder / "widget.py"
    drive(runtime, ("write_file", {"path": "widget.py", "content": "rewrite"}))
    assert path.read_bytes() == b"old\r\nkeep\r\n"

    def change(_: str) -> bool:
        path.write_bytes(b"old\r\nelse\r\n")
        return True

    runtime.gate.confirm_edit = change
    drive(runtime, READ, EDIT)
    assert path.read_bytes() == b"old\r\nelse\r\n"


@pytest.mark.parametrize("race", ["appeared", "parent", "readonly", "revoked"])
def test_commit_rechecks_permission_and_identity(runtime: ClientRuntime, race: str) -> None:
    folder = runtime.folder / "dir"
    folder.mkdir()
    path = folder / "new"
    if race != "appeared":
        path.write_bytes(b"old")

    def change(_: str) -> bool:
        if race == "appeared":
            path.write_bytes(b"someone")
        elif race == "parent":
            folder.rename(runtime.folder / "moved")
            folder.mkdir()
            path.write_bytes(b"old")
        elif race == "readonly":
            path.chmod(0o400)
        else:
            trust.untrust(runtime.folder, runtime.folder.parent)
        return True

    runtime.gate.confirm_edit = change
    write = runtime.registry.get("write_file")
    assert write
    request = {"path": "dir/new", "content": "new"}
    if race != "appeared":
        request.update(mode="edit", find="old")
    assert not write.run(request).ok
    assert path.read_bytes() == (b"someone" if race == "appeared" else b"old")


def test_paginate_escaped_text(runtime: ClientRuntime) -> None:
    text = "<é> " * 9000 + "\r\nlast"
    (runtime.folder / "long").write_bytes(text.encode())
    read = runtime.registry.get("read_file")
    assert read
    delivered = ""
    while len(delivered) < len(text):
        result = read.run({"path": "long", "offset": len(delivered)})
        assert result.ok
        assert result.text
        assert "revision" in result.note
        assert (
            len(result.text.replace("<", "&lt;").replace(">", "&gt;")) + len(result.note) + 30
            <= 20000
        )
        delivered += result.text
    assert delivered == text


def test_auto_requires_read_for_existing_file(runtime: ClientRuntime) -> None:
    drive(runtime, EDIT)
    assert (runtime.folder / "widget.py").read_bytes().startswith(b"old")


def test_deliberate_replacement_requires_reason_and_review(tmp_path: Path) -> None:
    (tmp_path / "file").write_bytes(b"keep")
    gate = CommandGate(yolo=True)
    write = next(op for op in file_operations(tmp_path, gate=gate) if op.name == "write_file")
    args = {"path": "file", "content": "a" * 500 + "end", "mode": "write"}
    assert not write.run(args).ok
    args["reason"] = "New format"
    assert not write.run(args).ok
    gate.confirm_edit = lambda diff: "keep" in diff and "end" in diff and "New format" in diff
    assert write.run(args).ok


def test_first_search_hit_can_be_reviewed(runtime: ClientRuntime) -> None:
    runtime.gate.confirm_edit = lambda _: True
    drive(runtime, ("search_files", {"query": "old"}), EDIT)
    assert (runtime.folder / "widget.py").read_bytes().startswith(b"new")


def test_blocked_command_stays_blocked_after_unrelated_write(runtime: ClientRuntime) -> None:
    (runtime.folder / "other").write_text("echo sample")
    command: Call = ("run_command", {"command": "echo sample"})
    shown = drive(
        runtime,
        ("read_file", {"path": "other"}),
        command,
        ("write_file", {"path": "own", "content": "ok"}),
        command,
    )
    assert len([c for c in shown if c.op == "run_command" and c.text and not c.ok]) == 2
    events = [
        json.loads(row) for row in (runtime.folder.parent / "audit.jsonl").read_text().splitlines()
    ]
    assert [
        r["outcome"] for r in events if r["event"] == "tool_outcome" and r["op"] == "run_command"
    ] == ["denied", "repeated"]


def test_malformed_attempt_has_one_masked_terminal_record(runtime: ClientRuntime) -> None:
    calls = drive(runtime, ("write_file", {}), ("unknown_private", {}))
    assert len(calls) == 2
    assert all(c.text and not c.ok for c in calls)
    events = [
        json.loads(row) for row in (runtime.folder.parent / "audit.jsonl").read_text().splitlines()
    ]
    assert [(r["op"], r["outcome"]) for r in events if r["event"] == "tool_outcome"] == [
        ("write_file", "invalid"),
        ("other", "denied"),
    ]


def test_undo_requires_unchanged_postimage(runtime: ClientRuntime) -> None:
    path = runtime.folder / "widget.py"
    drive(runtime, READ, EDIT)
    assert path.read_bytes().startswith(b"new")
    undo: Call = ("write_file", {"path": path.name, "mode": "restore", "content": ""})
    drive(runtime, READ, undo)
    assert path.read_bytes() == b"old\r\nkeep\r\n"
    drive(runtime, READ, EDIT)
    path.write_bytes(b"new\r\nother")
    drive(runtime, READ, undo)
    assert path.read_bytes() == b"new\r\nother"


def test_uncertain_intent_cannot_replay_append(runtime: ClientRuntime) -> None:
    path = runtime.folder / "widget.py"
    action: Call = ("write_file", {"path": path.name, "mode": "append", "content": "tail"})
    drive(runtime, READ, action)
    assert path.read_bytes().endswith(b"tail")
    runtime.gate.journal.interrupted()
    drive(runtime, READ, action)
    assert path.read_bytes().count(b"tail") == 1


def test_list_and_search_continuations(runtime: ClientRuntime) -> None:
    for i in range(202):
        (runtime.folder / f"asset{i:03}").write_text("marker")
    for name, args, expected, count in (
        ("list_files", {}, 203, 200),
        ("search_files", {"query": "marker"}, 202, 100),
    ):
        op = runtime.registry.get(name)
        assert op
        first = op.run(args)
        assert len(first.text.splitlines()) == count
        assert f"offset={count}" in first.note
        second = op.run({**args, "offset": count})
        assert not set(first.text.splitlines()).intersection(second.text.splitlines())
        assert len(second.text.splitlines()) == min(expected - count, count)


@pytest.mark.parametrize("trusted", [True, False])
def test_capabilities_and_guides(runtime: ClientRuntime, *, trusted: bool) -> None:

    state = runtime.folder.parent
    if not trusted:
        trust.untrust(runtime.folder, state)
    requests: list[dict[str, Any]] = []

    def answer(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("models"):
            return httpx.Response(200, json={"data": [{"id": "test"}]})
        requests.append(json.loads(req.content))
        return httpx.Response(
            200, json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]}
        )

    client = build_tester_runtime(
        runtime.folder,
        options=RuntimeOptions(
            project_access=trusted, state_dir=state, transport=httpx.MockTransport(answer)
        ),
    )
    client.agent.handle("Describe a plan without making changes.", Hooks())
    prompt = requests[0]["messages"][0]["content"]
    if trusted:
        local_os = {"win32": "Windows", "darwin": "macOS", "linux": "Linux"}.get(
            sys.platform, sys.platform
        )
        assert f"Local OS: {local_os}" in prompt
        assert ("shell: cmd.exe" if os.name == "nt" else "shell: /bin/sh") in prompt
    assert "Complete the authorized goal" in prompt
    assert "leave the project unchanged" in prompt
    assert "permission controls" in prompt
    assert "preserve local edits" in prompt
    assert "Never weaken, skip or delete tests" in prompt
    assert "performance" not in prompt
    assert ("Local project access: available" in prompt) == trusted
    assert ("Local project access: unavailable" in prompt) != trusted
    names = {r["function"]["name"] for r in requests[0]["tools"]}
    assert ("write_file" in names) == trusted
    assert "read_guide" not in names
    guide = client.registry.get("read_guide")
    if trusted:
        assert guide
        repair = guide.run({"id": "project_repair"})
        assert repair.ok
        assert "performance" in repair.text
        assert "requirement changed" in repair.text
        with pytest.raises(ArgumentError):
            validate_args(guide, {"id": "../private"})
    else:
        assert not guide
        assert "already available" not in str(requests[0]["tools"])


def test_remote_edits_bind_read_and_keep_bytes(tmp_path: Path) -> None:

    sent: list[dict[str, Any]] = []
    revision = "b" * 64

    def handle(req: httpx.Request) -> httpx.Response:
        if req.method == "GET":
            return httpx.Response(
                200,
                json={"path": "a", "content": "before", "truncated": False, "revision": revision},
            )
        sent.append(json.loads(req.content))
        if req.url.path.endswith("update"):
            return httpx.Response(409, json={"error": {"code": "stale", "message": "Conflict"}})
        return httpx.Response(200, json={"path": "a", "size": 5})

    workspace = RemoteWorkspaceClient(
        TokenSession(
            creds.Credentials("https://example.org", "a", "r", 9e9),
            state_dir=tmp_path,
            transport=httpx.MockTransport(handle),
        )
    )
    ops = {op.name: op for op in workspace.workspace_operations()}
    write = ops["workspace_write"]
    args = validate_args(write, {"path": "a", "content": "  x\r\n"})
    assert write.run(args).ok
    assert sent == [{"path": "a", "content": "  x\r\n", "overwrite": False}]
    assert not write.run({**args, "overwrite": True}).ok
    read = ops["workspace_read"].run({"path": "a"})
    assert revision in read.note
    assert not write.run({**args, "overwrite": True}).ok
    assert sent[1] == {"path": "a", "content": "  x\r\n", "revision": revision}
    assert not ops["workspace_delete"].run({"path": "a"}).ok
    assert len(sent) == 2


@pytest.mark.parametrize(
    ("status", "marker", "retry"),
    [
        (409, False, True),
        (503, True, True),
        (503, False, False),
        (429, True, False),
        (522, True, False),
    ],
)
def test_generation_retry_needs_positive_evidence(
    runtime: ClientRuntime, status: int, *, marker: bool, retry: bool
) -> None:

    calls: list[str] = []

    def handle(req: httpx.Request) -> httpx.Response:
        calls.append(req.url.path)
        if len(calls) == 1:
            return httpx.Response(
                status,
                headers={
                    "Retry-After": "0",
                    **({"Jarvis-Dispatch": "not-started"} if marker else {}),
                },
                json={"error": {"code": "busy", "message": "Busy"}},
            )
        return httpx.Response(
            200, json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]}
        )

    runtime.session.transport = httpx.MockTransport(handle)
    if retry:
        assert runtime.model.chat([], [])["content"] == "ok"
        assert len(calls) == 2
    else:
        with pytest.raises(GatewayError):
            runtime.model.chat([], [])
        assert len(calls) == 1


def test_direct_check_does_not_accept_shell_pipeline(runtime: ClientRuntime) -> None:
    command = runtime.registry.get("run_command")
    assert command
    runtime.gate.yolo = True
    assert not command.run({"command": "false | true", "mode": "check"}).ok
    result = command.run({"command": "false", "mode": "check"})
    assert not result.ok
    assert result.exit_code == 1
    assert "failed" in runtime.gate.journal.summary()
    assert command.run({"command": "true", "mode": "check"}).ok
    assert "failed" in runtime.gate.journal.summary()


def test_bounded_output_and_timeout(runtime: ClientRuntime) -> None:

    huge = run_local_command("printf %090000d 1; echo err >&2; exit 7", runtime.folder)
    assert huge.exit_code == 7
    assert huge.truncated
    assert "err" in huge.text
    timeout = run_local_command("echo touched > touch; sleep 5", runtime.folder, timeout_s=1)
    assert (runtime.folder / "touch").exists()
    assert timeout.uncertain
    assert timeout.acted
    assert not timeout.ok


def test_changes_invalidate_direct_check(runtime: ClientRuntime) -> None:
    command = runtime.registry.get("run_command")
    assert command
    runtime.gate.yolo = True
    assert command.run({"command": "true", "mode": "check"}).ok
    assert "verified" in runtime.gate.journal.summary()
    (runtime.folder / "untracked").write_text("new")
    runtime.refresh()
    assert "unverified" in runtime.gate.journal.summary()


def test_preview_requires_isolated_fresh_handles(runtime: ClientRuntime) -> None:
    ops = {op["function"]["name"] for op in runtime.registry.tool_schemas(("preview",))}
    assert {"preview_open", "preview_inspect", "preview_interact", "preview_close"} <= ops
    inspect = runtime.registry.get("preview_inspect")
    assert inspect
    assert not inspect.run({"handle": "expired"}).ok


def test_snapshot_has_distinct_immutable_bytes(runtime: ClientRuntime, tmp_path: Path) -> None:

    build = runtime.folder / "dist"
    build.mkdir()
    hashes = []
    for i in range(3):
        (build / "index.html").write_text(f"page{i}")
        hashes.append(snapshot(build, tmp_path / f"copy{i}"))
    assert len(set(hashes)) == 3
    assert [(tmp_path / f"copy{i}" / "index.html").read_text() for i in range(3)] == [
        "page0",
        "page1",
        "page2",
    ]
    (build / "private").symlink_to(runtime.folder / "widget.py")
    with pytest.raises(ValueError, match="link"):
        snapshot(build, tmp_path / "bad")


def test_approval_refusal_cannot_move_to_shell(runtime: ClientRuntime) -> None:
    runtime.gate.confirm_edit = lambda _: False
    runtime.gate.allow_all = True
    drive(runtime, READ, EDIT, ("run_command", {"command": "echo change > widget.py"}))
    assert (runtime.folder / "widget.py").read_bytes() == b"old\r\nkeep\r\n"


def test_relevant_read_frees_stale_edit(runtime: ClientRuntime) -> None:
    drive(runtime, EDIT, READ, EDIT)
    assert (runtime.folder / "widget.py").read_bytes() == b"new\r\nkeep\r\n"


def test_partial_read_cannot_replace_whole_file(runtime: ClientRuntime) -> None:
    runtime.gate.confirm_edit = lambda _: True
    drive(
        runtime,
        ("read_file", {"path": "widget.py", "lines": 1}),
        (
            "write_file",
            {"path": "widget.py", "content": "new", "mode": "write", "reason": "rewrite"},
        ),
    )
    assert (runtime.folder / "widget.py").read_bytes() == b"old\r\nkeep\r\n"


def test_checkpoint_reconciles_a_crash_without_duplicate_effect(runtime: ClientRuntime) -> None:
    journal = runtime.gate.journal
    path = runtime.folder / "widget.py"
    journal.begin(
        "write_file", "intent", path=path.name, before=path.read_bytes(), after=b"appended"
    )
    path.write_bytes(b"appended")
    fresh = Journal(runtime.folder, runtime.folder.parent)
    fresh.bind(journal.session)
    assert fresh.actions[-1]["status"] == "ok"
    with pytest.raises(ValueError, match="Already recorded"):
        fresh.begin("write_file", "intent", path=path.name)


def test_runtime_does_not_trust_generated_success_text(runtime: ClientRuntime) -> None:
    runtime.gate.yolo = True
    drive(runtime, ("run_command", {"command": "echo verified", "mode": "shell"}))
    assert runtime.gate.journal.checks
    assert all(row["status"] == "unverified" for row in runtime.gate.journal.checks.values())


def test_runner_matches_observations_to_current_build(runtime: ClientRuntime) -> None:
    journal = runtime.gate.journal
    request = {"metric": "y", "expected": 640, "requirement": "scroll"}
    for measured, stale, status in [
        (0, False, "failed"),
        (640, True, "failed"),
        (640, False, "verified"),
    ]:
        row = journal.measure(request, {"y": measured}, "a" * 64, "b" * 64, stale=stale)
        assert row["status"] == status
    assert row["expected"] == 640
    assert row["actual"] == 640
    assert row["scope"] == "y"
    journal.invalidate()
    assert row["status"] == "unverified"


def test_preview_group_blocks_when_isolation_is_missing(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("jarvis.client.gate.shutil.which", lambda _: None)
    view = runtime.registry.get("preview_open")
    assert view
    dest = runtime.folder / "dist"
    dest.mkdir()
    (dest / "index.html").write_text("hello")
    assert not view.run({"path": "dist"}).ok
    assert "blocked" in runtime.gate.journal.summary()


def test_denied_approval_stays_final_after_other_edits(runtime: ClientRuntime) -> None:
    calls: list[str] = []

    def approve(action: str) -> bool:
        calls.append(action)
        return "widget.py" not in action

    runtime.gate.confirm_edit = approve
    drive(runtime, READ, EDIT, ("write_file", {"path": "other.txt", "content": "other"}), EDIT)
    assert len(calls) == 2
    assert (runtime.folder / "widget.py").read_bytes().startswith(b"old")


def test_listing_revision_cannot_be_replaced_before_review(runtime: ClientRuntime) -> None:
    target = runtime.folder / "widget.py"
    original = runtime.registry.get("list_files")
    assert original

    def swap(call: CallShown) -> None:
        if call.op == "list_files" and call.text:
            target.write_bytes(b"old\r\nelse\r\n")

    runtime.gate.confirm_edit = lambda _: True
    runtime.model.chat = Mock(
        side_effect=[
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
            for i, (name, args) in enumerate([("list_files", {}), EDIT])
        ]
        + [{"role": "assistant", "content": "done"}]
    )
    runtime.agent.handle("Repair the component", Hooks(call_shown=swap))
    assert target.read_bytes() == b"old\r\nelse\r\n"


def test_read_only_cannot_run_model_side_effects(runtime: ClientRuntime) -> None:
    safe = build_tester_runtime(
        runtime.folder,
        options=RuntimeOptions(
            state_dir=runtime.folder.parent, read_only=True, transport=runtime.session.transport
        ),
    )
    assert safe.registry.get("read_file")
    assert not any(
        safe.registry.get(name)
        for name in (
            "write_file",
            "run_command",
            "workspace_write",
            "artifact_create",
            "spotify_play",
            "preview_open",
        )
    )
    drive(safe, READ, EDIT)
    assert (runtime.folder / "widget.py").read_bytes() == b"old\r\nkeep\r\n"


def test_committed_diff_is_bound_to_the_edit(runtime: ClientRuntime) -> None:
    calls = drive(runtime, READ, EDIT)
    done = next(c for c in calls if c.op == "write_file" and c.text)
    assert done.change == ("old\r\nkeep\r\n", "new\r\nkeep\r\n")


@pytest.mark.parametrize(
    "brief",
    [
        "Design the checkout for a new event site.",
        "Redesign our booking flow to work on small phones.",
    ],
)
def test_design_requests_can_select_local_guide(runtime: ClientRuntime, brief: str) -> None:
    guide = runtime.registry.get("read_guide")
    assert guide
    assert "frontend_design" in guide.parameters["properties"]["id"]["enum"]
    calls = drive(
        runtime,
        ("use_tools", {"groups": ["guides"]}),
        ("read_guide", {"id": "frontend_design"}),
        prompt=brief,
    )
    result = next(call for call in calls if call.op == "read_guide" and call.text)
    assert result.ok
    assert result.text
    assert len(result.text) < 2048
    assert (runtime.folder / "widget.py").read_bytes() == b"old\r\nkeep\r\n"


def test_client_procedures_are_routed_not_global(runtime: ClientRuntime) -> None:
    guides = runtime.registry.get("read_guide")
    assert guides
    assert "documentation" in guides.parameters["properties"]["id"]["enum"]
    assert "frontend_design" not in {
        row["function"]["name"] for row in runtime.registry.tool_schemas(())
    }
    unrelated = drive(runtime, prompt="What is one plus one?")
    assert unrelated == []
    selected = drive(
        runtime,
        ("use_tools", {"groups": ["guides"]}),
        ("read_guide", {"id": "documentation"}),
        prompt="Update the guide using the implementation.",
    )
    assert any(c.op == "read_guide" and c.ok and c.text for c in selected)


@pytest.mark.parametrize(
    ("target", "react", "apple"),
    [
        ("web", False, False),
        ("react", True, False),
        ("apple", False, True),
        ("react_apple", True, True),
    ],
)
def test_frontend_guide_uses_only_matching_sections(
    runtime: ClientRuntime, target: str, *, react: bool, apple: bool
) -> None:
    guide = runtime.registry.get("read_guide")
    assert guide
    args = validate_args(guide, {"id": "frontend_design", "target": target})
    text = guide.run(args).text
    assert ("React" in text) == react
    assert ("Apple" in text) == apple
    assert not any(
        name in runtime.registry.names() for name in ("apple_design", "react_performance")
    )


def test_failed_resume_keeps_current_session(runtime: ClientRuntime) -> None:
    journal = runtime.gate.journal
    journal.checkpoint({"words": "initial request"})
    original = journal.session
    other = journal.directory.parent / ("a" * 12)
    other.mkdir()
    (other / "task.json").write_text("{}")
    for _ in range(2):
        with pytest.raises(ValueError, match="different project"):
            journal.bind(other.name)
        assert journal.session == original
        assert journal.snapshot == {"words": "initial request"}


def test_private_receipts_reject_links(runtime: ClientRuntime) -> None:
    journal = runtime.gate.journal
    journal.directory.parent.mkdir(parents=True, exist_ok=True)
    other = runtime.folder / "public"
    other.mkdir()
    journal.directory.symlink_to(other)
    with pytest.raises(ValueError, match="recovery"):
        journal.checkpoint({"words": "private"})
    assert not list(other.iterdir())


def test_disabled_preview_is_not_offered(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("jarvis.client.gate.shutil.which", lambda _: None)
    monkeypatch.setattr("jarvis.client.runtime.preview_browser", preview_browser)
    client = build_tester_runtime(runtime.folder, options=runtime.options)
    assert not client.registry.get("preview_open")
    assert "preview" not in {group.name for group in client.registry.groups()}


@pytest.mark.parametrize("mode", ["auto", "yolo", "yolofr"])
def test_exact_whole_file_is_a_replacement(runtime: ClientRuntime, mode: str) -> None:
    runtime.gate.auto_edit = mode == "auto"
    runtime.gate.yolo = mode != "auto"
    runtime.gate.yolofr = runtime.registry.yolofr = mode == "yolofr"
    path = runtime.folder / "widget.py"
    before = path.read_bytes()
    drive(
        runtime,
        READ,
        (
            "write_file",
            {"mode": "edit", "path": path.name, "find": before.decode(), "content": "new"},
        ),
    )
    assert path.read_bytes() == b"new"


def test_duplicate_attempt_has_a_terminal_record_without_dispatch(runtime: ClientRuntime) -> None:
    calls = [
        {
            "id": str(i),
            "type": "function",
            "function": {"name": "read_file", "arguments": json.dumps(READ[1])},
        }
        for i in range(2)
    ]
    runtime.model.chat = Mock(
        side_effect=[
            {"role": "assistant", "content": "", "tool_calls": calls},
            {"role": "assistant", "content": "Finished."},
        ]
    )
    runtime.agent.handle("Read widget.py", Hooks())
    events = [
        json.loads(line)
        for line in (runtime.folder.parent / "audit.jsonl").read_text().splitlines()
    ]
    receipts = [event for event in events if event["event"] == "tool_outcome"]
    assert sorted((e["outcome"], e["started"]) for e in receipts) == [
        ("ok", True),
        ("repeated", False),
    ]
    assert len({event["attempt"] for event in receipts}) == 2


@pytest.mark.parametrize("review", [True, False])
def test_denied_replacement_cannot_be_rephrased_or_redirected(
    runtime: ClientRuntime, *, review: bool
) -> None:
    runtime.gate.yolo = False
    if review:
        runtime.gate.review_edit = lambda _: False
    path = runtime.folder / "widget.py"
    before = path.read_bytes()
    replace: Call = (
        "write_file",
        {"path": "widget.py", "mode": "write", "content": "new\r\nkeep\r\n", "reason": "rewrite"},
    )
    calls = drive(
        runtime,
        READ,
        replace,
        ("write_file", {**EDIT[1], "path": "./widget.py"}),
        ("run_command", {"command": "printf changed > widget.py"}),
    )
    assert path.read_bytes() == before
    assert all(not c.ok for c in calls if c.text and c.op in {"run_command", "write_file"})


def test_rerun_a_check_after_resume_and_edit(runtime: ClientRuntime) -> None:
    runtime.gate.yolo = True
    check: Call = ("run_command", {"command": "true", "mode": "check"})
    drive(runtime, check)
    journal = runtime.gate.journal
    fresh = Journal(runtime.folder, runtime.folder.parent)
    fresh.bind(journal.session)
    runtime.gate.journal = fresh
    drive(runtime, READ, EDIT, check)
    assert [a["op"] for a in fresh.actions if a["status"] == "ok"] == [
        "run_command",
        "write_file",
        "run_command",
    ]


def test_preview_refuses_protected_subtree(
    runtime: ClientRuntime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    build = runtime.folder / "dist"
    protected = build / "state"
    protected.mkdir(parents=True)
    (build / "index.html").write_text("page")
    (protected / "private.txt").write_text("synthetic")
    monkeypatch.setattr("jarvis.paths.protected_dirs", lambda: (protected,))
    with pytest.raises(ValueError, match="protected"):
        snapshot(build, tmp_path / "out")


def test_preview_typing_rejects_copied_file_text(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = "copied from the project"
    (runtime.folder / "source").write_text(text)
    invoke = Mock(return_value=Result("should not run"))
    monkeypatch.setattr("jarvis.client.preview.Previews._action", invoke)
    drive(
        runtime,
        ("read_file", {"path": "source"}),
        ("use_tools", {"groups": ["preview"]}),
        ("preview_interact", {"handle": "1" * 16, "action": "type", "ref": "@e1", "text": text}),
    )
    invoke.assert_not_called()


@pytest.mark.parametrize("body", [b"{}", b"not JSON", b'{"path":"wrong","size":3}'])
def test_remote_mutation_needs_a_matching_receipt(runtime: ClientRuntime, body: bytes) -> None:
    runtime.session.transport = httpx.MockTransport(lambda _req: httpx.Response(200, content=body))
    with pytest.raises(UncertainOutcomeError):
        runtime.workspace.create_file("file", "abc")
    runtime.workspace.observed["file"] = ("a" * 64, True)
    with pytest.raises(UncertainOutcomeError):
        runtime.workspace.delete_file("file")


def test_remote_conflict_is_dispatched_and_allows_fresh_read(runtime: ClientRuntime) -> None:
    methods = []

    def serve(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "test"}]})
        methods.append(req.method)
        if req.method == "GET":
            return httpx.Response(
                200, json={"path": "demo", "content": "a", "revision": "a" * 64, "truncated": False}
            )
        return httpx.Response(409, json={"error": {"code": "stale", "message": "Conflict"}})

    runtime.session.transport = httpx.MockTransport(serve)
    read: Call = ("workspace_read", {"path": "demo"})
    drive(
        runtime,
        ("use_tools", {"groups": ["workspace"]}),
        read,
        ("workspace_write", {"path": "demo", "content": "b", "overwrite": True}),
        read,
        prompt="Edit the remote workspace file demo",
    )
    assert methods == ["GET", "POST", "GET"]
    records = [
        json.loads(line)
        for line in (runtime.folder.parent / "audit.jsonl").read_text().splitlines()
    ]
    receipt = next(
        r for r in records if r["event"] == "tool_outcome" and r["op"] == "workspace_write"
    )
    assert receipt["started"]
    assert receipt["authorization"] == "allowed"
    assert receipt["outcome"] == "stale"


def test_failed_check_cannot_confirm_a_verified_claim(runtime: ClientRuntime) -> None:
    runtime.gate.yolo = True
    call = {
        "id": "1",
        "type": "function",
        "function": {
            "name": "run_command",
            "arguments": json.dumps({"command": "false", "mode": "check"}),
        },
    }
    claim = "I verified the interaction."
    runtime.model.chat = Mock(
        side_effect=[
            {"role": "assistant", "content": "", "tool_calls": [call]},
            *[{"role": "assistant", "content": claim}] * 2,
        ]
    )
    reply = runtime.agent.handle("Check this interaction", Hooks())
    assert claim not in reply


def test_resume_retains_unfinished_brief_as_data(runtime: ClientRuntime) -> None:
    journal = runtime.gate.journal
    journal.checkpoint({"words": "append one row", "steers": ["keep header"]})
    journal.interrupted()
    fresh = Journal(runtime.folder, runtime.folder.parent)
    fresh.bind(journal.session)
    fresh.checkpoint({"words": "continue"})
    runtime.gate.journal = fresh
    runtime.refresh()
    assert "append one row" in json.dumps(fresh.snapshot)
    assert "keep header" in json.dumps(fresh.snapshot)


def test_recovery_normalizes_replayed_paths(runtime: ClientRuntime) -> None:
    drive(runtime, READ, ("write_file", {"path": "widget.py", "mode": "append", "content": "tail"}))
    runtime.gate.journal.interrupted()
    drive(
        runtime, READ, ("write_file", {"path": "./widget.py", "mode": "append", "content": "tail"})
    )
    assert (runtime.folder / "widget.py").read_bytes().count(b"tail") == 1


@pytest.mark.parametrize("later", [False, True])
def test_remote_read_and_change_need_two_model_messages(
    runtime: ClientRuntime, *, later: bool
) -> None:
    methods = []

    def serve(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "test"}]})
        methods.append(req.method)
        if req.method == "GET":
            return httpx.Response(
                200,
                json={
                    "path": "demo",
                    "content": "a",
                    "revision": "a" * 64,
                    "truncated": False,
                    "conditional_delete": True,
                },
            )
        return httpx.Response(200, json={"deleted": "demo"})

    runtime.session.transport = httpx.MockTransport(serve)
    calls = [
        {
            "id": str(i),
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)},
        }
        for i, (name, args) in enumerate(
            [
                ("use_tools", {"groups": ["workspace"]}),
                ("workspace_read", {"path": "demo"}),
                ("workspace_delete", {"path": "demo"}),
            ]
        )
    ]
    runtime.model.chat = Mock(
        side_effect=[
            {"role": "assistant", "content": "", "tool_calls": group}
            for group in [calls[:1], calls[1:], *([calls[-1:]] if later else [])]
        ]
        + [{"role": "assistant", "content": "Finished."}]
    )
    runtime.agent.handle("Delete the remote file demo", Hooks())
    assert methods == (["GET", "POST"] if later else ["GET"])


def test_cut_call_terminates_without_a_write(runtime: ClientRuntime) -> None:
    call = {
        "id": "1",
        "type": "function",
        "function": {"name": "write_file", "arguments": '{"path":"widget.py","content":"'},
    }
    runtime.model.chat = Mock(
        side_effect=[
            {"role": "assistant", "content": "", "tool_calls": [call], "finish_reason": "length"},
            {"role": "assistant", "content": "Stopped."},
        ]
    )
    runtime.agent.handle("Change widget.py", Hooks())
    rows = [
        json.loads(line)
        for line in (runtime.folder.parent / "audit.jsonl").read_text().splitlines()
    ]
    assert [(r["outcome"], r["started"]) for r in rows if r["event"] == "tool_outcome"] == [
        ("invalid", False)
    ]


def test_remote_replacement_review_states_exact_destination(runtime: ClientRuntime) -> None:
    labels = []
    runtime.gate.confirm_edit = lambda label: labels.append(label) or False
    op = runtime.registry.get("artifact_create")
    assert op
    assert not op.run(
        {
            "category": "notes",
            "title": "Remote note",
            "kind": "markdown",
            "content": "demo",
            "overwrite": True,
        }
    ).ok
    assert labels
    assert "Replace remote artifact" in labels[0]
    assert "artifacts/notes/remote-note.md" in labels[0]


def test_read_only_tool_listing_uses_registry(
    runtime: ClientRuntime, capsys: pytest.CaptureFixture[str]
) -> None:

    assert cmd_tools(Namespace(folder=str(runtime.folder), read_only=True)) == 0
    names = capsys.readouterr().out.splitlines()
    assert "read_file" in names
    assert not {
        "write_file",
        "run_command",
        "artifact_create",
        "workspace_write",
        "preview_open",
    }.intersection(names)


def test_untrusted_editor_cannot_keep_stale_admission(runtime: ClientRuntime) -> None:
    trust.untrust(runtime.folder, runtime.folder.parent)
    fresh = build_tester_runtime(
        runtime.folder,
        options=RuntimeOptions(
            state_dir=runtime.folder.parent, project_access=True, channel="editor"
        ),
    )
    read = fresh.registry.get("read_file")
    assert not read or not read.run(READ[1]).ok


def test_recovery_full_prevents_folder_creation(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("jarvis.client.recovery.MAX_ACTIONS", 0)
    drive(runtime, ("write_file", {"path": "missing/sub/file", "content": "new"}))
    assert not (runtime.folder / "missing").exists()


def test_approved_bytes_survive_staged_file_swap(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = Journal.begin

    def swap(
        self: Journal,
        operation: str,
        key: str,
        *,
        path: str = "",
        before: bytes | None = None,
        after: bytes | None = None,
    ) -> None:
        original(self, operation, key, path=path, before=before, after=after)
        for staged in runtime.folder.glob(".jarvis-*"):
            staged.unlink()
            staged.write_text("unapproved")

    monkeypatch.setattr(Journal, "begin", swap)
    drive(runtime, READ, EDIT)
    assert (runtime.folder / "widget.py").read_bytes() in {b"old\r\nkeep\r\n", b"new\r\nkeep\r\n"}


def test_commands_respect_digest_privacy() -> None:

    event = digest_text({"event": "tester_yolo_command", "command": "private command"})
    assert "private command" not in json.dumps(event)
    assert event["command_chars"] == 15


def test_detached_pipe_does_not_extend_check_timeout(runtime: ClientRuntime) -> None:

    start = time.monotonic()
    result = run_local_command(
        "setsid sleep 4 & wait_for_nothing=true", runtime.folder, timeout_s=1
    )
    assert time.monotonic() - start < 3
    assert result.uncertain


@pytest.mark.parametrize("claim", ["I verified the interaction.", "I tested the interaction."])
@pytest.mark.parametrize("command", ["true", "false"])
def test_process_exit_never_certifies_interactions(
    runtime: ClientRuntime, command: str, claim: str
) -> None:
    runtime.gate.yolo = True
    call = {
        "id": "1",
        "type": "function",
        "function": {
            "name": "run_command",
            "arguments": json.dumps({"command": command, "mode": "check"}),
        },
    }
    runtime.model.chat = Mock(
        side_effect=[
            {"role": "assistant", "content": "", "tool_calls": [call]},
            *[{"role": "assistant", "content": claim}] * 2,
        ]
    )
    assert claim not in runtime.agent.handle("Check this interaction", Hooks())


@pytest.mark.parametrize("touch", [False, True])
def test_old_build_opened_after_edit_cannot_verify(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch, *, touch: bool
) -> None:
    runtime.gate.yolo = True
    dist = runtime.folder / "dist"
    dist.mkdir()
    script = runtime.folder / "build.py"
    script.write_text("from pathlib import Path\nPath('dist/index.html').write_text('page')\n")
    cmd = runtime.registry.get("run_command")
    assert cmd
    assert cmd.run({"command": f"'{sys.executable}' build.py", "mode": "check"}).ok
    monkeypatch.setattr("jarvis.client.preview.launch_preview", lambda *_: Mock(poll=lambda: None))
    monkeypatch.setattr(
        "jarvis.client.preview._View.observe",
        lambda *_: json.dumps({"measurements": {"width": 320}}),
    )
    open_view = runtime.registry.get("preview_open")
    inspect = runtime.registry.get("preview_inspect")
    assert inspect
    assert open_view
    try:
        for stale in [False, True]:
            if stale:
                (runtime.folder / "widget.py").write_text("changed after build")
                if touch:
                    assert cmd.run({"command": "touch dist/index.html", "mode": "check"}).ok
            opened = open_view.run({"path": "dist"})
            handle = opened.note.split()[2].strip(".")
            checked = inspect.run(
                {"handle": handle, "requirement": "width", "metric": "width", "expected": 320}
            )
            assert checked.ok != stale
    finally:
        runtime.agent.release_operations()


def test_cannot_publish_over_read_only_owner_file(runtime: ClientRuntime) -> None:
    path = runtime.folder / "widget.py"
    path.chmod(0o466)
    drive(runtime, READ, EDIT)
    assert path.read_bytes() == b"old\r\nkeep\r\n"


def test_read_only_mode_is_fixed() -> None:
    mode = PermissionMode("read_only")
    assert mode.label == "Read-only"
    assert next_mode(mode) is mode


def test_undo_normalizes_the_same_file(runtime: ClientRuntime) -> None:
    drive(runtime, READ, EDIT)
    drive(runtime, READ, ("write_file", {"path": "./widget.py", "mode": "restore", "content": ""}))
    assert (runtime.folder / "widget.py").read_bytes() == b"old\r\nkeep\r\n"


def test_rewrite_cannot_copy_display_escapes_into_source(runtime: ClientRuntime) -> None:
    path = runtime.folder / "list.jsx"
    original = "const ids = rows.map(row => row.id)\nconst size = 2\n"
    path.write_text(original)
    runtime.gate.confirm_edit = lambda _: True
    replacement = original.replace("=>", "=&gt;").replace("2", "3")
    calls = drive(
        runtime,
        ("read_file", {"path": path.name}),
        (
            "write_file",
            {"mode": "write", "path": path.name, "content": replacement, "reason": "restructure"},
        ),
    )
    assert path.read_text() == original
    assert any(c.text and "literal" in c.text and not c.ok for c in calls)
    drive(
        runtime,
        ("read_file", {"path": path.name}),
        (
            "write_file",
            {"mode": "edit", "path": path.name, "find": "size = 2", "content": "size = 3"},
        ),
    )
    assert path.read_text() == original.replace("2", "3")


def test_intentional_entities_are_preserved_exactly(runtime: ClientRuntime) -> None:
    path = runtime.folder / "example.html"
    original = "<p>&lt;example&gt;</p>\n"
    path.write_text(original)
    runtime.gate.confirm_edit = lambda _: True
    replacement = "<main>&lt;example&gt; &amp; more</main>\n"
    drive(
        runtime,
        ("read_file", {"path": path.name}),
        (
            "write_file",
            {"mode": "write", "path": path.name, "content": replacement, "reason": "show code"},
        ),
    )
    assert path.read_text() == replacement


def test_stale_page_and_bad_continuations_report_the_gap(runtime: ClientRuntime) -> None:
    read = runtime.registry.get("read_file")
    listing = runtime.registry.get("list_files")
    assert read
    assert listing
    path = {"path": "widget.py"}
    assert read.run({**path, "from_line": 2}).text == "keep\r\n"
    for rest in (
        {"offset": 1, "from_line": 1},
        {"offset": 99},
        {"from_line": 99},
        {"revision": "c" * 64},
    ):
        assert not read.run({**path, **rest}).ok
    assert not listing.run({"revision": "a" * 64}).ok
    runtime.gate.budget = 192
    assert not listing.run({}).ok


def test_expired_recovery_and_full_budgets(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    journal = runtime.gate.journal
    journal.checkpoint({"words": "a" * 150000})
    assert journal.snapshot["partial"]
    assert len(journal.snapshot["words"]) == 4096
    journal.completed()
    journal.begin("write_file", "key", path="item", before=b"before", after=b"after")
    journal.finish("ok")
    file = journal.directory / journal.actions[0]["before"]
    assert journal.restore("item", b"after") == b"before"
    file.write_bytes(b"wrong")
    with pytest.raises(ValueError, match="matching preimage"):
        journal.restore("item", b"after")
    os.utime(file, (1, 1))
    Journal(runtime.folder, runtime.folder.parent)
    assert not file.exists()
    monkeypatch.setattr("jarvis.client.recovery.MAX_BYTES", 1)
    with pytest.raises(ValueError, match="limit reached"):
        journal.begin("write_file", "next", path="item", before=b"after", after=b"next")
    assert len(journal.actions) == 1
    monkeypatch.setattr("jarvis.client.recovery.MAX_CHECKS", 1)
    with pytest.raises(ValueError, match="more checks"):
        journal.measure(
            {"requirement": "page", "metric": "x", "expected": 0},
            {"x": 0},
            "source",
            "build",
            stale=False,
        )
    monkeypatch.setattr("jarvis.client.recovery.MAX_STATE", 12)
    with pytest.raises(ValueError, match="record is full"):
        journal.save()


def test_interrupted_action_with_no_matching_postimage_stays_pending(
    runtime: ClientRuntime,
) -> None:
    journal = runtime.gate.journal
    registered = Mock()
    journal.on_intent = registered
    journal.begin("write_file", "item", path="widget.py", after=b"expected")
    registered.assert_called_once_with()
    fresh = Journal(runtime.folder, runtime.folder.parent)
    fresh.bind(journal.session)
    assert fresh.actions[0]["status"] == "pending"
    fresh.begin("write_file", "another", path="widget.py")
    fresh.finish("ok")
    assert fresh.actions[0]["status"] == "pending"
    fresh.begin("write_file", "unrelated", path="other")
    fresh.finish("ok")
    with pytest.raises(ValueError, match="matching preimage"):
        fresh.restore("missing", b"")


@pytest.mark.parametrize("status", [409, 403, 503])
def test_remote_artifact_conflicts_and_unknown_receipts(
    runtime: ClientRuntime, status: int
) -> None:
    dest = "artifacts/notes/plan.md"
    runtime.workspace.observed[dest] = ("a" * 64, True)
    runtime.session.transport = httpx.MockTransport(
        lambda _: httpx.Response(status, json={"error": {"message": "Unavailable"}})
    )
    update = runtime.registry.get("artifact_update")
    assert update
    args = {"path": dest, "content": "Plan\n"}
    if status == 503:
        with pytest.raises(UncertainOutcomeError):
            update.run(args)
        assert runtime.gate.journal.actions[-1]["status"] == "uncertain"
    else:
        result = update.run(args)
        assert not result.ok
        assert result.dispatched
        assert result.category == ("stale" if status == 409 else "blocked")
        assert runtime.gate.journal.actions[-1]["status"] == "failed"
        runtime.gate.journal.begin("run_command", "other")


@pytest.mark.parametrize(
    "override",
    [
        {"binary": True},
        {"truncated": True},
        {"truncated": None},
        {"content": "<" * 50000},
        {"revision": ""},
        {"path": "different"},
    ],
)
def test_incomplete_workspace_reads_are_not_edit_baselines(
    runtime: ClientRuntime, override: dict[str, object]
) -> None:
    data = {"path": "a", "content": "text", "revision": "a" * 64, "truncated": False, **override}
    runtime.session.transport = httpx.MockTransport(lambda _: httpx.Response(200, json=data))
    read = runtime.registry.get("workspace_read")
    assert read
    result = read.run({"path": "a"})
    assert not result.ok or result.truncated or "unavailable" in result.note
    assert not runtime.workspace.observed


def test_old_workspace_supports_updates_but_not_unchecked_deletes(runtime: ClientRuntime) -> None:
    remote = runtime.workspace
    remote.observed["doc"] = ("a" * 64, False)
    with pytest.raises(GatewayError, match="conditional deletion"):
        remote.delete_file("doc")
    remote.observed["doc"] = ("a" * 64, False)
    with pytest.raises(GatewayError, match="Revision changed"):
        remote.update_file("doc", "new", revision="b" * 64)
    read = runtime.registry.get("workspace_read")
    listing = runtime.registry.get("workspace_list")
    assert read
    assert listing
    runtime.session.transport = httpx.MockTransport(
        lambda _: httpx.Response(404, json={"error": "missing"})
    )
    assert not read.run({"path": "doc"}).ok
    assert not listing.run({}).ok


@pytest.mark.parametrize("end", ["", "data: {invalid}\n\n"])
def test_partial_stream_is_not_retried(runtime: ClientRuntime, end: str) -> None:
    delta = {"choices": [{"delta": {"content": "partial"}}]}
    calls = []

    def handle(req: httpx.Request) -> httpx.Response:
        calls.append(req.url.path)
        return httpx.Response(200, text=": keep alive\n\ndata: " + json.dumps(delta) + "\n\n" + end)

    runtime.session.transport = httpx.MockTransport(handle)
    delivered = []
    with pytest.raises(GatewayError):
        runtime.model.chat([], [], on_delta=delivered.append)
    assert delivered
    assert len(calls) == 1


def test_busy_deadline_is_final_and_a_command_reports_inventory_gaps(
    runtime: ClientRuntime,
) -> None:
    requests = []

    def busy(req: httpx.Request) -> httpx.Response:
        requests.append(req.url.path)
        return httpx.Response(409, headers={"Retry-After": "15"}, json={"error": {"code": "busy"}})

    runtime.session.transport = httpx.MockTransport(busy)
    with pytest.raises(GatewayError):
        runtime.model.chat([], [], timeout_s=1)
    assert len(requests) == 1
    command = runtime.registry.get("run_command")
    assert command
    refused = command.run({"mode": "check", "command": "true"})
    assert not refused.ok
    assert "blocked" in runtime.gate.journal.summary()
    runtime.gate.yolo = True
    (runtime.folder / "node_modules").mkdir()
    result = command.run({"mode": "check", "command": "true"})
    assert result.ok
    assert "Inventory incomplete" in result.note
    assert not command.run({"mode": "check", "command": "sh"}).ok
    assert not command.run({"mode": "check", "command": "missing-fixture-program"}).ok


def test_rewrite_detects_one_changed_copy_of_a_repeated_line(runtime: ClientRuntime) -> None:
    path = runtime.folder / "demo.js"
    line = "items.map(x => x);\n"
    path.write_text(line * 2)
    runtime.gate.confirm_edit = lambda _: True
    drive(
        runtime,
        ("read_file", {"path": path.name}),
        (
            "write_file",
            {
                "path": path.name,
                "mode": "write",
                "content": line + line.replace(">", "&gt;"),
                "reason": "rewrite",
            },
        ),
    )
    assert path.read_text() == line * 2


def test_exact_edit_can_intentionally_show_markup(runtime: ClientRuntime) -> None:
    page = runtime.folder / "example.html"
    page.write_text("Example\n<section>\n")
    drive(
        runtime,
        ("read_file", {"path": page.name}),
        (
            "write_file",
            {"path": page.name, "mode": "edit", "find": "<section>", "content": "&lt;section&gt;"},
        ),
    )
    assert page.read_text() == "Example\n&lt;section&gt;\n"


@pytest.mark.parametrize("channel", ["interactive", "one-shot", "editor"])
@pytest.mark.parametrize("denied", [False, True])
def test_reddit_tools_obey_local_boundaries(
    runtime: ClientRuntime, channel: str, *, denied: bool
) -> None:
    calls: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/gateway/v1/models":
            assert request.method == "GET"
            return httpx.Response(200, json={"data": [{"id": "test"}]})
        calls.append(request.url.path)
        return httpx.Response(200, json={"ok": True, "text": "post_id abc"})

    cfg = config.Config()
    names = {"reddit_search", "reddit_read"}
    if denied:
        cfg.boundaries.classes.update(dict.fromkeys(names, "deny"))
    client = build_tester_runtime(
        runtime.folder,
        cfg=cfg,
        options=RuntimeOptions(
            state_dir=runtime.folder.parent,
            channel=channel,
            transport=httpx.MockTransport(handle),
            read_only=True,
        ),
    )
    drive(client, ("reddit_search", {"query": "coffee"}), ("reddit_read", {"post_id": "abc"}))
    if denied:
        assert not calls
        assert names.isdisjoint(client.registry.names())
    else:
        assert calls == ["/gateway/v1/reddit/search", "/gateway/v1/reddit/read"]


@pytest.mark.parametrize("mode", ["ask", "auto", "session", "yolo", "decline"])
@pytest.mark.parametrize("kind", ["shell", "check"])
def test_command_output_can_supply_the_next_cli_command(
    runtime: ClientRuntime, mode: str, kind: str
) -> None:
    runtime.gate.yolo = mode == "yolo"
    runtime.gate.allow_all = mode == "session"
    if mode == "ask":
        runtime.gate.confirm_edit = lambda _: True
    approve = Mock(side_effect=["y", "n" if mode == "decline" else "y"])
    runtime.gate.confirm_command = approve
    follow = "echo project check complete"
    calls = drive(
        runtime,
        ("run_command", {"command": f"printf '%s\\n' '{follow}'"}),
        ("run_command", {"command": follow, "mode": kind}),
        prompt="Run the project checks",
    )
    completed = [call for call in calls if call.op == "run_command" and call.text]
    first, second = completed
    assert first.ok
    assert first.text
    assert follow in first.text
    assert approve.call_count == (0 if mode in {"session", "yolo"} else 2)
    assert second.ok == (mode != "decline")
    if mode == "decline":
        assert second.reason == "denied"
    if second.ok:
        assert second.text
        assert "project check complete" in second.text
    assert len(runtime.gate.journal.actions) == (1 if mode == "decline" else 2)


def test_cli_command_matching_shell_and_local_file_runs_in_yolo(runtime: ClientRuntime) -> None:
    runtime.gate.yolo = True
    follow = "echo project check complete"
    (runtime.folder / "notes").write_text(follow)
    calls = drive(
        runtime,
        ("run_command", {"command": f"printf '%s\\n' '{follow}'"}),
        ("read_file", {"path": "notes"}),
        ("run_command", {"command": follow}),
    )
    assert calls[-1].ok
    assert len(runtime.gate.journal.actions) == 2


def test_cli_command_matching_shell_and_web_keeps_web_origin(runtime: ClientRuntime) -> None:
    runtime.gate.yolo = True
    follow = "echo project check complete"

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/gateway/v1/models":
            return httpx.Response(200, json={"data": [{"id": "test"}]})
        assert request.url.path == "/gateway/v1/web/read"
        return httpx.Response(200, json={"ok": True, "text": follow})

    runtime.session.transport = httpx.MockTransport(handle)
    calls = drive(
        runtime,
        ("run_command", {"command": f"printf '%s\\n' '{follow}'"}),
        ("web_read", {"url": "https://example.org/docs"}),
        ("run_command", {"command": follow}),
    )
    assert not calls[-1].ok
    assert len(runtime.gate.journal.actions) == 1
    audit = (runtime.folder.parent / "audit.jsonl").read_text().splitlines()
    rejected = [event for event in map(json.loads, audit) if event["event"] == "tool_rejected"]
    assert [event["origin"] for event in rejected] == ["web"]


def test_step_limit_after_read_only_command_is_incomplete(runtime: ClientRuntime) -> None:
    cfg = config.Config(chat=config.ChatConfig(max_steps=1))
    client = build_tester_runtime(
        runtime.folder,
        cfg=cfg,
        yolo=True,
        options=RuntimeOptions(
            channel="editor", state_dir=runtime.folder.parent, transport=runtime.session.transport
        ),
    )
    client.model.chat = Mock(
        return_value={
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "read",
                    "type": "function",
                    "function": {
                        "name": "run_command",
                        "arguments": json.dumps({"command": "echo hello"}),
                    },
                }
            ],
        }
    )
    outcomes: list[str] = []
    reply = client.agent.handle("Inspect the project", Hooks(finished=outcomes.append))
    assert outcomes == ["failed"]
    assert "made a change" not in reply
    assert "command" in reply.lower()
    assert (runtime.folder / "widget.py").read_bytes() == b"old\r\nkeep\r\n"


def test_cli_honors_configured_generation_timeout(runtime: ClientRuntime) -> None:
    cfg = config.Config(coding=config.CodingConfig(request_timeout_s=49))
    client = build_tester_runtime(
        runtime.folder,
        cfg=cfg,
        options=RuntimeOptions(
            state_dir=runtime.folder.parent, transport=runtime.session.transport
        ),
    )
    assert client.model.request_timeout_s == 49


def test_editor_yolo_records_shell_target_and_blocked_check(runtime: ClientRuntime) -> None:
    runtime.registry.local_cli = False
    runtime.gate.yolo = True
    shown = drive(
        runtime,
        ("run_command", {"command": "echo widget.py"}),
        READ,
        EDIT,
        ("run_command", {"command": "echo check", "mode": "check"}),
    )
    assert (runtime.folder / "widget.py").read_bytes() == b"old\r\nkeep\r\n"
    assert not shown[-1].ok
    events = [
        json.loads(line)
        for line in (runtime.folder.parent / "audit.jsonl").read_text().splitlines()
    ]
    receipts = [e for e in events if e["event"] == "tool_outcome"]
    assert [r["reason"] for r in receipts[-2:]] == ["outside_target", "edit_denied"]
    assert receipts[-2]["source"] == "shell"
    assert not any(r["started"] for r in receipts[-2:])
    assert any(r["status"] == "blocked" for r in runtime.gate.journal.checks.values())


def test_cli_guidance_matches_available_operations(runtime: ClientRuntime) -> None:
    cfg = config.Config.model_validate(
        {
            "boundaries": {
                "classes": dict.fromkeys(
                    ("web_read", "web_search", "reddit_search", "reddit_read"), "deny"
                )
            }
        }
    )
    client = build_tester_runtime(
        runtime.folder,
        cfg=cfg,
        yolo=True,
        options=RuntimeOptions(
            state_dir=runtime.folder.parent, transport=runtime.session.transport
        ),
    )
    client.model.chat = Mock(return_value={"role": "assistant", "content": "Ready."})
    client.agent.handle("Inspect the project", Hooks())
    prompt = client.model.chat.call_args.args[0][0]["content"]
    assert all(word not in prompt for word in cfg.boundaries.classes)
    assert "list_files" in prompt
    assert "mode=edit" in prompt
    assert "mode=check" in prompt


def test_editor_denied_edit_removes_unusable_command_from_next_request_step(
    runtime: ClientRuntime,
) -> None:
    runtime.registry.local_cli = False
    runtime.gate.yolo = True
    drive(runtime, ("run_command", {"command": "echo widget.py"}), READ, EDIT)
    assert isinstance(runtime.model.chat, Mock)
    offered = runtime.model.chat.call_args.args[1]
    names = {tool["function"]["name"] for tool in offered}
    assert "run_command" not in names
    assert not names.intersection({"serve_site", "web_search", "reddit_search", "web_read"})
    assert "read_file" in names
    drive(runtime, ("run_command", {"command": "echo next"}))
    assert runtime.gate.journal.actions[-1]["status"] == "ok"
    assert isinstance(runtime.model.chat, Mock)
    assert "run_command" in {
        tool["function"]["name"] for tool in runtime.model.chat.call_args_list[0].args[1]
    }


def test_command_exit_does_not_prove_tests_ran(runtime: ClientRuntime) -> None:
    runtime.gate.yolo = True
    command = runtime.registry.get("run_command")
    assert command
    result = command.run({"command": "echo 0 tests", "mode": "check"})
    assert result.exit_code == 0
    assert "0 project changes" in result.note
    assert "test" in result.note.lower()
    assert all(row["kind"] == "exit" for row in runtime.gate.journal.checks.values())


def test_tool_limit_reports_failure_even_after_a_successful_read(runtime: ClientRuntime) -> None:
    client = build_tester_runtime(
        runtime.folder,
        cfg=config.Config(chat=config.ChatConfig(max_tool_calls=1)),
        yolo=True,
        options=RuntimeOptions(
            channel="editor", state_dir=runtime.folder.parent, transport=runtime.session.transport
        ),
    )
    calls = [
        {"id": str(n), "type": "function", "function": {"name": op, "arguments": json.dumps(args)}}
        for n, (op, args) in enumerate([READ, EDIT])
    ]
    client.model.chat = Mock(
        side_effect=[{"role": "assistant", "content": "", "tool_calls": [call]} for call in calls]
        + [{"role": "assistant", "content": "The repair is incomplete."}] * 3
    )
    outcomes: list[str] = []
    records: list[dict[str, object]] = []
    client.agent.handle(
        "Repair the project", Hooks(finished=outcomes.append, recorded=records.append)
    )
    assert all(row["event"] != "model_error" for row in records)
    assert any(row["event"] == "tool_budget" for row in records)
    assert (runtime.folder / "widget.py").read_bytes() == b"old\r\nkeep\r\n"
    assert outcomes == ["failed"]


def test_cli_continues_past_chat_limits(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 0.0
    monkeypatch.setattr(runtime.agent, "_clock", lambda: now)
    calls: list[Call] = []
    for index in range(42):
        name = f"item{index}.txt"
        (runtime.folder / name).write_text("sample")
        calls.append(("read_file", {"path": name}))
    script = _script(*calls)

    def advance(*args: object, **kwargs: object) -> object:
        nonlocal now
        now += 30
        return script(*args, **kwargs)

    monkeypatch.setattr(runtime.model, "chat", advance)
    assert runtime.agent.handle("Inspect all items", Hooks()) == "Finished."
    assert script.call_count == 43


def test_late_client_reply_cannot_complete_request(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = build_tester_runtime(
        runtime.folder,
        options=RuntimeOptions(
            channel="editor", state_dir=runtime.folder.parent, transport=runtime.session.transport
        ),
    )
    now = 0.0

    def delayed(*_args: object, **_kwargs: object) -> dict[str, str]:
        nonlocal now
        now += 3601
        return {"role": "assistant", "content": "late reply"}

    monkeypatch.setattr(runtime.agent, "_clock", lambda: now)
    monkeypatch.setattr(runtime.model, "chat", delayed)
    outcomes: list[str] = []
    reply = runtime.agent.handle("Inspect this project", Hooks(finished=outcomes.append))
    assert outcomes == ["failed"]
    assert "late reply" not in reply


def test_cold_gateway_respects_configured_timeout(runtime: ClientRuntime) -> None:
    waits = []

    def cold(req: httpx.Request) -> httpx.Response:
        if req.method == "GET":
            return httpx.Response(200, json={"data": []})
        waits.append(req.extensions["timeout"]["read"])
        return httpx.Response(
            200, json={"choices": [{"message": {"role": "assistant", "content": "Ready."}}]}
        )

    client = build_tester_runtime(
        runtime.folder,
        cfg=config.Config(coding=config.CodingConfig(request_timeout_s=49)),
        options=RuntimeOptions(
            state_dir=runtime.folder.parent, transport=httpx.MockTransport(cold)
        ),
    )
    client.agent.handle("Hello", Hooks())
    assert len(waits) == 1
    assert 0 < waits[0] <= 49


def test_summary_retry_uses_remaining_client_time(runtime: ClientRuntime) -> None:
    runtime.model.chat = Mock(return_value={"role": "assistant", "content": "Ready."})
    runtime.agent.handle("First message", Hooks())
    runtime.agent.handle("Second message", Hooks())
    summary = Mock(return_value={"content": "Summary."})
    runtime.model.chat = summary
    for remaining in (0.0, 17.0):
        with request_scope(foreign=False, time_left=lambda left=remaining: left):
            assert runtime.agent.compact(everything=True) is (remaining > 0)
    summary.assert_called_once()
    assert summary.call_args.kwargs["timeout_s"] == pytest.approx(17.0)


def test_cli_omits_disabled_project_operations(runtime: ClientRuntime) -> None:
    denied = ("list_files", "read_file", "search_files", "write_file", "run_command")
    cfg = config.Config.model_validate({"boundaries": {"classes": dict.fromkeys(denied, "deny")}})
    client = build_tester_runtime(
        runtime.folder,
        cfg=cfg,
        yolo=True,
        options=RuntimeOptions(
            state_dir=runtime.folder.parent, transport=runtime.session.transport
        ),
    )
    client.model.chat = Mock(return_value={"role": "assistant", "content": "Ready."})
    client.agent.handle("Inspect this project", Hooks())
    prompt = client.model.chat.call_args.args[0][0]["content"]
    assert all(word not in prompt for word in (*denied, "mode=edit", "mode=check"))


@pytest.mark.parametrize("stream", [False, True])
def test_gateway_rejects_late_generation_before_delivery(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch, *, stream: bool
) -> None:
    now = 0.0

    def late(_: httpx.Request) -> httpx.Response:
        nonlocal now
        now = 50.0
        if stream:
            return httpx.Response(
                200, text='data: {"choices":[{"delta":{"content":"late"}}]}\n\ndata: [DONE]\n\n'
            )
        return httpx.Response(200, json={"choices": [{"message": {"content": "late"}}]})

    monkeypatch.setattr("jarvis.client.client.time", Mock(monotonic=lambda: now))
    runtime.session.transport = httpx.MockTransport(late)
    delivered: list[object] = []
    with pytest.raises(GatewayError, match="deadline"):
        runtime.model.chat([], [], timeout_s=49, on_delta=delivered.append if stream else None)
    assert not delivered


def test_remote_receipts_distinguish_withheld_reads(runtime: ClientRuntime) -> None:
    requests = []

    def handle(req: httpx.Request) -> httpx.Response:
        if req.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "test"}]})
        requests.append(req.url.path)
        return httpx.Response(200, json={"ok": True, "text": "sample"})

    cfg = config.Config()
    cfg.boundaries.classes["reddit_read"] = "deny"
    client = build_tester_runtime(
        runtime.folder,
        cfg=cfg,
        options=RuntimeOptions(
            state_dir=runtime.folder.parent, transport=httpx.MockTransport(handle)
        ),
    )
    drive(
        client,
        ("reddit_search", {"query": "coffee"}),
        ("web_read", {"url": "https://old.reddit.com/r/Coffee/comments/abc123/post/"}),
    )
    assert requests == ["/gateway/v1/reddit/search"]
    events = [
        json.loads(line)
        for line in (runtime.folder.parent / "audit.jsonl").read_text().splitlines()
    ]
    receipts = [e for e in events if e["event"] == "tool_outcome"]
    assert [(r["environment"], r["started"]) for r in receipts] == [
        ("remote", True),
        ("remote", False),
    ]


def test_stream_deadline_between_deltas_in_one_event(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 0.0
    delivered: list[object] = []

    def slow_callback(delta: object) -> None:
        nonlocal now
        delivered.append(delta)
        now = 50.0

    monkeypatch.setattr("jarvis.client.client.time", Mock(monotonic=lambda: now))
    event = {"choices": [{"delta": {"reasoning_content": "thinking", "content": "late"}}]}
    runtime.session.transport = httpx.MockTransport(
        lambda _: httpx.Response(200, text=f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n")
    )
    with pytest.raises(GatewayError, match="deadline"):
        runtime.model.chat([], [], timeout_s=49, on_delta=slow_callback)
    assert len(delivered) == 1
    assert getattr(delivered[0], "thinking", False)


def test_payload_preparation_consumes_request_time(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 0.0

    def prepare(body: object) -> object:
        nonlocal now
        now = 50.0
        return body

    monkeypatch.setattr("jarvis.client.client.time", Mock(monotonic=lambda: now))
    monkeypatch.setattr("jarvis.client.client.unbroken_json", prepare)
    send = Mock(
        return_value=httpx.Response(200, json={"choices": [{"message": {"content": "late"}}]})
    )
    runtime.session.transport = httpx.MockTransport(send)
    with pytest.raises(GatewayError, match="deadline"):
        runtime.model.chat([], [], timeout_s=49)
    send.assert_not_called()


@pytest.mark.parametrize("blocked", [True, False])
def test_answer_only_step_distinguishes_pending_work(
    runtime: ClientRuntime, *, blocked: bool
) -> None:
    client = build_tester_runtime(
        runtime.folder,
        cfg=config.Config(chat=config.ChatConfig(max_steps=2)),
        yolo=True,
        options=RuntimeOptions(
            channel="editor", state_dir=runtime.folder.parent, transport=runtime.session.transport
        ),
    )
    calls = [
        {"id": str(n), "type": "function", "function": {"name": op, "arguments": json.dumps(args)}}
        for n, (op, args) in enumerate([READ, EDIT])
    ]
    client.model.chat = Mock(
        side_effect=[
            {"role": "assistant", "content": "", "tool_calls": calls[:1]},
            {
                "role": "assistant",
                "content": "I read the file.",
                "tool_calls": calls[1:] if blocked else [],
            },
        ]
    )
    outcomes: list[str] = []
    client.agent.handle("Inspect the project", Hooks(finished=outcomes.append))
    assert outcomes == ["failed" if blocked else "completed"]
    assert (runtime.folder / "widget.py").read_bytes() == b"old\r\nkeep\r\n"


def test_stale_continuation_can_restart_from_first_page(runtime: ClientRuntime) -> None:
    stale: Call = ("read_file", {"path": "widget.py", "offset": 1, "revision": "c" * 64})
    shown = drive(runtime, READ, stale, READ)
    assert [event.ok for event in shown if event.text is not None] == [True, False, True]


def test_command_receipts_show_mode_and_project_changes(runtime: ClientRuntime) -> None:
    runtime.gate.yolo = True
    drive(
        runtime,
        ("run_command", {"command": "echo ok > receipt.txt"}),
        ("run_command", {"command": "echo ok", "mode": "check"}),
    )
    events = map(json.loads, (runtime.folder.parent / "audit.jsonl").read_text().splitlines())
    rows = [e for e in events if e["event"] == "tool_outcome" and e["op"] == "run_command"]
    assert [e["exit_code"] for e in rows] == [0, 0]
    assert [(e["mode"], e["changes"], e["incomplete"]) for e in rows] == [
        ("shell", 1, False),
        ("check", 0, False),
    ]


@pytest.mark.parametrize("stream", [True, False])
def test_no_response_headers_before_deadline(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch, *, stream: bool
) -> None:
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def delayed(_: httpx.Request) -> httpx.Response:
        started.set()
        release.wait(2)
        finished.set()
        return httpx.Response(200, json={"choices": [{"message": {"content": "late"}}]})

    clock = Mock(monotonic=lambda: 50.0 if started.is_set() else 0.0)
    monkeypatch.setattr("jarvis.client.client.time", clock)
    runtime.session.transport = httpx.MockTransport(delayed)
    try:
        with pytest.raises(GatewayError, match="deadline"):
            runtime.model.chat([], [], timeout_s=49, on_delta=Mock() if stream else None)
        assert started.is_set()
        assert not finished.is_set()
    finally:
        release.set()
        assert finished.wait(3)


@pytest.mark.parametrize("guide", ["read_guide", "use_tools"])
def test_guidance_respects_partial_tool_denials(runtime: ClientRuntime, guide: str) -> None:
    denied = [guide, "web_read", "reddit_read", "reddit_search"]
    cfg = config.Config.model_validate({"boundaries": {"classes": dict.fromkeys(denied, "deny")}})
    client = build_tester_runtime(
        runtime.folder,
        cfg=cfg,
        options=RuntimeOptions(
            state_dir=runtime.folder.parent, transport=runtime.session.transport
        ),
    )
    client.model.chat = Mock(return_value={"role": "assistant", "content": "Done."})
    client.agent.handle("Inspect", Hooks())
    search = client.registry.get("web_search")
    assert search
    prompt = client.model.chat.call_args.args[0][0]["content"]
    assert all(name not in prompt + search.description + search.first_note for name in denied)


@pytest.mark.parametrize("stream", [True, False])
def test_partial_gateway_body_stops_at_deadline(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch, *, stream: bool
) -> None:
    waiting = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def body() -> Iterator[bytes]:
        yield b"data: " if stream else b"{"
        waiting.set()
        release.wait(2)
        finished.set()
        yield b"late"

    clock = Mock(monotonic=lambda: 50.0 if waiting.is_set() else 0.0)
    monkeypatch.setattr("jarvis.client.client.time", clock)
    runtime.session.transport = httpx.MockTransport(lambda _: httpx.Response(200, content=body()))
    delivered = Mock()
    try:
        with pytest.raises(GatewayError, match="deadline"):
            runtime.model.chat([], [], timeout_s=49, on_delta=delivered if stream else None)
        assert waiting.is_set()
        assert not finished.is_set()
        delivered.assert_not_called()
    finally:
        release.set()
        assert finished.wait(3)


@pytest.mark.parametrize("stream", [True, False])
def test_gateway_joins_bytes_across_reads(runtime: ClientRuntime, *, stream: bool) -> None:
    data = b'{"choices":[{"message":{"content":"done"}}]}'
    if stream:
        data = b'data: {"choices":[{"delta":{"content":"done"}}]}\n\ndata: [DONE]\n\n'
    runtime.session.transport = httpx.MockTransport(
        lambda _: httpx.Response(200, content=iter([data[:10], data[10:]]))
    )
    delivered = Mock()
    answer = runtime.model.chat([], [], timeout_s=5, on_delta=delivered if stream else None)
    assert answer["content"] == "done"
    assert delivered.call_count == int(stream)


def test_reader_cannot_inherit_request_callbacks(runtime: ClientRuntime) -> None:
    caller = threading.get_ident()
    threads: set[int] = set()

    def cancelled() -> bool:
        threads.add(threading.get_ident())
        return False

    def respond(_: httpx.Request) -> httpx.Response:
        assert threading.get_ident() != caller
        assert current_request() is None
        return httpx.Response(200, json={"choices": [{"message": {"content": "done"}}]})

    runtime.session.transport = httpx.MockTransport(respond)
    with request_scope(foreign=False, cancelled=cancelled):
        assert runtime.model.chat([], [], timeout_s=5)["content"] == "done"
    assert threads == {caller}


def test_editor_created_file_can_name_itself_without_authorizing_other_targets(
    runtime: ClientRuntime,
) -> None:
    runtime.registry.local_cli = False
    runtime.gate.yolo = True
    create: Call = ("write_file", {"path": "start.ts", "content": "// start.ts widget.py\nold"})
    read: Call = ("read_file", {"path": "start.ts"})
    edit: Call = ("write_file", {**EDIT[1], "path": "start.ts"})
    drive(runtime, create, read, edit, READ, EDIT)
    assert (runtime.folder / "start.ts").read_text().endswith("new")
    assert (runtime.folder / "widget.py").read_bytes().startswith(b"old")


def test_editor_denial_cannot_redirect_to_another_script(runtime: ClientRuntime) -> None:
    runtime.registry.local_cli = False
    runtime.gate.yolo = True
    (runtime.folder / "source").write_text("Edit widget.py")
    drive(
        runtime,
        ("read_file", {"path": "source"}),
        READ,
        EDIT,
        ("write_file", {"path": "alternate.py", "content": "new"}),
    )
    assert not (runtime.folder / "alternate.py").exists()


def test_preview_resolves_entry_and_reports_missing_build(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    op = runtime.registry.get("preview_open")
    assert op
    missing = op.run({"path": "dist"})
    assert not missing.ok
    assert "index.html" in missing.text
    (runtime.folder / "index.html").write_text("hello")
    view = Mock()
    view.observe.return_value = "observed"
    factory = Mock(return_value=view)
    monkeypatch.setattr("jarvis.client.preview._View", factory)
    op.run({"path": "index.html"})
    assert factory.call_args.args[1] == runtime.folder


def test_bulk_stops_and_invalid_check_stages_never_launch(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = Mock(return_value=Result("launched"))
    monkeypatch.setattr("jarvis.client.gate._run_command", run)
    command = runtime.registry.get("run_command")
    assert command
    runtime.gate.yolo = True
    for mode in ("shell", "check"):
        for value in ("pkill -f example", "killall example", "echo done && pkill example"):
            assert not command.run({"command": value, "mode": mode}).ok
    result = command.run({"command": "true && pwd | cat", "mode": "check"})
    assert not result.ok
    assert "separate" in result.text
    run.assert_not_called()


def test_session_distinguishes_unreadable_login_from_logout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved = creds.Credentials("https://example.org", "access", "refresh", 9e9)
    creds.save(saved, tmp_path)
    session = TokenSession(saved, state_dir=tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(type(tmp_path), "read_text", Mock(side_effect=PermissionError()))
        with pytest.raises(GatewayError, match="read") as failure:
            session.current()
        assert failure.value.code != "invalid_token"
    assert session.current() == saved
    creds.clear(tmp_path)
    with pytest.raises(GatewayError, match="jarvis login"):
        session.current()


def test_long_new_file_appends_exact_chunks_without_reading_back(runtime: ClientRuntime) -> None:
    runtime.gate.yolo = True
    chunks = ["first\n" * 600, "middle\n" * 600, "last\n" * 600]
    calls: list[Call] = [
        (
            "write_file",
            {"path": "site.css", "content": part, "mode": "create" if not n else "append"},
        )
        for n, part in enumerate(chunks)
    ]
    shown = drive(runtime, *calls)
    assert (runtime.folder / "site.css").read_text() == "".join(chunks)
    assert all(c.ok for c in shown)
    assert len(runtime.gate.journal.actions) == 3


def test_write_schema_budgets_parts_before_generation(runtime: ClientRuntime) -> None:
    write = runtime.registry.get("write_file")
    assert write
    assert "append" in write.description
    assert '"mode":"append"' in write.description
    assert '"mode":"create"' in write.description
    offered = write.tool_schema()["function"]["parameters"]
    assert offered["properties"]["content"]["maxLength"] <= 3000
    with pytest.raises(ArgumentError, match="too long"):
        validate_args(write, {"path": "large", "content": "x" * (256 * 1024 + 1)})


def test_append_continuation_rechecks_external_change(runtime: ClientRuntime) -> None:
    write = runtime.registry.get("write_file")
    assert write
    path = runtime.folder / "notes"
    runtime.gate.yolo = True
    with request_scope(foreign=False):
        assert write.run({"path": "notes", "content": "one"}).ok
        path.write_text("changed")
        assert not write.run({"path": "notes", "mode": "append", "content": "two"}).ok
    assert path.read_text() == "changed"


def test_append_continuation_does_not_cross_requests(runtime: ClientRuntime) -> None:
    runtime.gate.yolo = True
    drive(runtime, ("write_file", {"path": "notes", "content": "one"}))
    drive(runtime, ("write_file", {"path": "notes", "mode": "append", "content": "two"}))
    assert (runtime.folder / "notes").read_text() == "one"


def test_chunk_after_inspection_and_append_uses_last_committed_bytes(
    runtime: ClientRuntime,
) -> None:
    runtime.gate.yolo = True
    drive(
        runtime,
        ("write_file", {"path": "notes", "content": "one"}),
        ("read_file", {"path": "notes"}),
        ("write_file", {"path": "notes", "mode": "append", "content": "two"}),
        ("write_file", {"path": "notes", "mode": "append", "content": "three"}),
    )
    assert (runtime.folder / "notes").read_text() == "onetwothree"


def test_chunk_continuation_still_asks_before_each_edit(runtime: ClientRuntime) -> None:
    confirm = Mock(side_effect=[True, False])
    runtime.gate.confirm_edit = confirm
    drive(
        runtime,
        ("write_file", {"path": "notes", "content": "one"}),
        ("write_file", {"path": "notes", "mode": "append", "content": "two"}),
    )
    assert confirm.call_count == 2
    assert (runtime.folder / "notes").read_text() == "one"


def test_search_can_target_a_single_file_or_folder(runtime: ClientRuntime) -> None:
    folder = runtime.folder / "src"
    folder.mkdir()
    (folder / "one.css").write_text("old")
    (folder / "two.css").write_text("old")
    search = runtime.registry.get("search_files")
    assert search
    for path, count in (("src/one.css", 1), ("src", 2), (".", 3)):
        args = validate_args(search, {"path": path, "query": "old"})
        found = search.run(args)
        assert found.ok
        assert len(found.text.splitlines()) == count
        assert "src/one.css" in found.text
    assert not search.run({"path": "..", "query": "old"}).ok


def test_oversized_complete_call_is_automatically_split_before_publication(
    runtime: ClientRuntime,
) -> None:
    raw = "line\r\n" * 1200 + "🪴" * 7300 + "\nend"
    review = Mock(return_value=True)
    runtime.gate.confirm_edit = review
    calls = drive(runtime, ("write_file", {"path": "notes", "content": raw}))
    target = runtime.folder / "notes"
    assert target.read_bytes() == raw.encode()
    assert all(c.ok for c in calls)
    assert review.call_count == 1
    assert len(runtime.gate.journal.actions) == 1


def test_preview_observation_needs_no_assertion_and_keeps_usable_handle(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    (runtime.folder / "index.html").write_text("hello")
    monkeypatch.setattr("jarvis.client.preview.launch_preview", lambda *_: Mock(poll=lambda: None))
    monkeypatch.setattr(
        "jarvis.client.preview._View.observe",
        lambda *_: json.dumps({"measurements": {"width": 390}}),
    )
    opened = runtime.registry.get("preview_open")
    inspect = runtime.registry.get("preview_inspect")
    close = runtime.registry.get("preview_close")
    assert opened
    assert inspect
    assert close
    try:
        handle = opened.run({"path": "."}).note.split()[2].strip(".")
        result = inspect.run({"handle": handle, "metric": "width"})
        assert result.ok
        assert not runtime.gate.journal.checks
        fresh = result.note.split()[2].strip(".")
        assert fresh != handle
        malformed = inspect.run({"handle": fresh, "metric": "width", "expected": 390})
        assert not malformed.ok
        assert "requirement" in malformed.text
        assert close.run({"handle": fresh}).ok
    finally:
        runtime.agent.release_operations()


def test_frontend_guide_requests_loopback_and_port_allocation(runtime: ClientRuntime) -> None:
    guide = runtime.registry.get("read_guide")
    assert guide
    content = guide.run({"id": "frontend_design"}).text
    assert "127.0.0.1" in content
    assert "port: 0" in content
    assert "server.port" in content
    assert "example.com" in content
    assert "invented URLs" in content
    assert "sticky" in content
    assert "scroll-margin" in content
    for requirement in ("semantic HTML", "local assets", "placeholder links", "serve_site"):
        assert requirement in content


def test_write_chunks_keep_utf8_and_line_boundaries() -> None:
    data = ("a" * 2440 + "\r\n" + "x🪴" * 8000 + "end").encode()
    parts = list(project.chunks(data))
    assert parts[0].endswith(b"\r\n")
    assert all(0 < len(part) <= 3000 for part in parts)
    assert "".join(part.decode() for part in parts) == data.decode()


def test_interrupted_chunk_never_publishes_partial_file(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = runtime.folder / "widget.py"
    original = target.read_bytes()
    chunks = project.chunks

    def stop_after_one(data: bytes) -> Iterator[bytes]:
        yield next(chunks(data))
        raise OSError("interrupted")

    monkeypatch.setattr(project, "chunks", stop_after_one)
    runtime.gate.yolo = True
    calls = drive(runtime, READ, ("write_file", {**EDIT[1], "content": "x" * 7500}))
    assert any(call.text and not call.ok for call in calls)
    assert target.read_bytes() == original
    assert not list(runtime.folder.glob(".jarvis-*"))


def test_preview_accepts_references_as_displayed(runtime: ClientRuntime) -> None:
    op = runtime.registry.get("preview_interact")
    assert op
    for ref in ("e28", "@e28"):
        validate_args(op, {"handle": "1" * 16, "action": "click", "ref": ref})
    with pytest.raises(ArgumentError):
        validate_args(op, {"handle": "1" * 16, "action": "click", "ref": "e12suffix"})


@pytest.mark.parametrize("mode", ["ask", "auto", "yolo"])
def test_interactive_site_uses_approval_and_stops_on_exit(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setattr("jarvis.client.runtime.site_runtime", lambda _: "/tools/bun")
    server = Mock()
    server.poll.return_value = None
    start = Mock(return_value=(server, 54321))
    monkeypatch.setattr("jarvis.client.preview.start_site", start)
    client = build_tester_runtime(
        runtime.folder,
        yolo=mode == "yolo",
        options=RuntimeOptions(
            channel="interactive",
            state_dir=runtime.folder.parent,
            transport=runtime.session.transport,
        ),
    )
    site = runtime.folder / "public"
    site.mkdir()
    (site / "index.html").write_text("hello")
    approve = Mock(return_value="y")
    client.gate.confirm_command = approve
    if mode == "ask":
        client.gate.confirm_edit = lambda _: True
    shown = drive(client, ("serve_site", {"path": "public"}))
    assert any(c.ok and c.text and "http://127.0.0.1:54321/" in c.text for c in shown)
    assert approve.call_count == int(mode != "yolo")
    start.assert_called_once()
    client.agent.release_operations()
    server.terminate.assert_called_once()


@pytest.mark.parametrize(
    "scenario",
    ["read-only", "editor", "one-shot", "no-project", "no-command", "no-preview", "denied"],
)
def test_site_is_only_offered_in_authorized_interactive_sessions(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    monkeypatch.setattr("jarvis.client.runtime.site_runtime", lambda _: "/tools/bun")
    deny = {"no-command": "run_command", "no-preview": "preview_open", "denied": "serve_site"}.get(
        scenario
    )
    cfg = config.Config.model_validate({"boundaries": {"classes": {deny: "deny"} if deny else {}}})
    client = build_tester_runtime(
        runtime.folder,
        cfg=cfg,
        options=RuntimeOptions(
            channel=scenario if scenario in {"one-shot", "editor"} else "interactive",
            state_dir=runtime.folder.parent,
            transport=runtime.session.transport,
            project_access=scenario != "no-project",
            read_only=scenario == "read-only",
        ),
    )
    assert client.registry.get("serve_site") is None


def test_site_rechecks_trust_denial_and_public_contents(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("jarvis.client.runtime.site_runtime", lambda _: "/tools/bun")
    start = Mock()
    monkeypatch.setattr("jarvis.client.preview.start_site", start)
    client = build_tester_runtime(
        runtime.folder,
        options=RuntimeOptions(
            channel="interactive",
            state_dir=runtime.folder.parent,
            transport=runtime.session.transport,
        ),
    )
    op = client.registry.get("serve_site")
    assert op
    for invalid in ({}, {"path": ".", "port": 1}, {"path": ".", "host": "example.org"}):
        with pytest.raises(ArgumentError):
            validate_args(op, invalid)
    site = client.folder / "public"
    site.mkdir()
    (site / "index.html").write_text("hi")
    assert not op.run({"path": "public"}).ok
    client.gate.yolo = True
    with request_scope(foreign=False) as req:
        req.blocked.add("write_file")
        assert not op.run({"path": "public"}).ok
    client.gate.allowed = lambda: False
    assert not op.run({"path": "public"}).ok
    client.gate.allowed = lambda: True
    (site / "private.txt").write_text("private")
    assert not op.run({"path": "public"}).ok
    assert not op.run({"path": ".."}).ok
    start.assert_not_called()


def test_preview_accepts_broken_anchor_metric(runtime: ClientRuntime) -> None:
    inspect = runtime.registry.get("preview_inspect")
    assert inspect
    opened = runtime.registry.get("preview_open")
    assert opened
    assert "one call at a time" in opened.description
    assert "plain HTML" in inspect.description
    args = {"handle": "f" * 16, "metric": "brokenAnchorCount"}
    assert validate_args(inspect, args) == args
    example = {**args, "metric": "exampleLinkCount"}
    assert validate_args(inspect, example) == example


def test_exact_edit_of_own_new_file_uses_only_matching_bytes(runtime: ClientRuntime) -> None:
    runtime.gate.yolo = True
    write = runtime.registry.get("write_file")
    assert write
    path = runtime.folder / "notes"
    edit = {"path": "notes", "mode": "edit", "find": "two", "content": "three"}
    with request_scope(foreign=False):
        assert write.run({"path": "notes", "content": "one "}).ok
        assert write.run({"path": "notes", "mode": "append", "content": "two"}).ok
        assert write.run(edit).ok
        assert path.read_text() == "one three"
        assert write.run({**edit, "find": "one three"}).ok
        assert path.read_text() == "three"
        assert not write.run({**edit, "find": "one three"}).ok
        path.write_text("new two")
        assert not write.run(edit).ok
    with request_scope(foreign=False):
        assert not write.run(edit).ok
    assert path.read_text() == "new two"


def test_local_chunk_receipt_explains_continuation_and_revision(runtime: ClientRuntime) -> None:
    write = runtime.registry.get("write_file")
    read = runtime.registry.get("read_file")
    assert write
    assert read
    runtime.gate.yolo = True
    with request_scope(foreign=False):
        for mode in ("create", "append"):
            result = write.run({"path": "notes", "mode": mode, "content": "part"})
            assert result.ok
            assert '"mode":"append"' in result.note
            assert "find" in result.note
        assert "read_file only" in read.run({"path": "notes"}).note
        mixed = write.run({"path": "notes", "mode": "append", "find": "part", "content": "x"})
        assert not mixed.ok
        assert "mode=append" in mixed.text
        assert (runtime.folder / "notes").read_text() == "partpart"


def test_serve_uses_the_exact_entry_after_reading_its_own_text(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("jarvis.client.runtime.site_runtime", lambda _: "/tools/bun")
    start = Mock(return_value=(Mock(), 51000))
    monkeypatch.setattr("jarvis.client.preview.start_site", start)
    client = build_tester_runtime(
        runtime.folder,
        yolo=True,
        options=RuntimeOptions(
            channel="interactive",
            state_dir=runtime.folder.parent,
            transport=runtime.session.transport,
        ),
    )
    op = client.registry.get("serve_site")
    assert op
    path = "public/index.html"
    try:
        calls = drive(
            client,
            ("write_file", {"path": path, "content": "A public page"}),
            ("read_file", {"path": path}),
            ("serve_site", {"path": path}),
        )
        assert any(c.op == "serve_site" and c.ok and c.text for c in calls)
        start.assert_called_once()
        (client.folder / "widget.py").write_text("Try public/index.html")
        calls = drive(client, READ, ("serve_site", {"path": path}))
        assert any(c.op == "serve_site" and not c.ok for c in calls)
        start.assert_called_once()
        assert "public/index.html" in op.description
        assert isinstance(client.model.chat, Mock)
        system = client.model.chat.call_args_list[0].args[0][0]["content"]
        assert "before shell commands" in system
        assert "list_files" in system
    finally:
        client.agent.release_operations()


def test_boolean_append_uses_the_same_chunk_guards(runtime: ClientRuntime) -> None:
    runtime.gate.yolo = True
    append = {"path": "notes", "append": True, "content": "part two"}
    calls = drive(
        runtime,
        ("write_file", {"path": "notes", "content": "part one "}),
        ("write_file", append),
    )
    assert all(c.ok for c in calls)
    path = runtime.folder / "notes"
    assert path.read_text() == "part one part two"
    for invalid in (append, {**append, "mode": "write"}, {**append, "append": "true"}):
        calls = drive(runtime, ("write_file", invalid))
        assert any(not c.ok for c in calls)
        assert path.read_text() == "part one part two"


def test_interactive_preview_delivers_pixels_to_model_only(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    read, write = os.pipe()
    with os.fdopen(write, "wb") as sender:
        png = io.BytesIO()
        Image.new("RGB", (96, 72), "navy").save(png, "PNG")
        sender.write(base64.b64encode(png.getvalue()) + b'\t{"measurements":{}}\n')
    child = Mock(poll=lambda: None, stdout=os.fdopen(read, "rb"), stdin=io.BytesIO())
    monkeypatch.setattr("jarvis.client.preview.launch_preview", lambda *_: child)
    (runtime.folder / "index.html").write_text("<h1>Demo</h1>")
    client = build_tester_runtime(
        runtime.folder,
        options=RuntimeOptions(
            channel="interactive",
            state_dir=runtime.folder.parent,
            transport=runtime.session.transport,
        ),
    )
    try:
        calls = drive(
            client, ("use_tools", {"groups": ["preview"]}), ("preview_open", {"path": "."})
        )
        assert isinstance(client.model.chat, Mock)
        messages = client.model.chat.call_args.args[0]
        images = [
            part["image_url"]["url"]
            for message in messages
            if isinstance(message.get("content"), list)
            for part in message["content"]
            if part.get("type") == "image_url"
        ]
        assert len(images) == 1
        assert images[0].startswith("data:image/png;base64,")
        assert not any("base64" in (call.text or "") for call in calls)
        assert "base64" not in (runtime.folder.parent / "audit.jsonl").read_text()
    finally:
        client.agent.release_operations()


@pytest.mark.parametrize("denied", ["preview_open", "preview_interact", "read_guide", "use_tools"])
def test_optional_tools_only_advertise_reachable_capabilities(
    runtime: ClientRuntime, denied: str
) -> None:
    cfg = config.Config.model_validate({"boundaries": {"classes": {denied: "deny"}}})
    client = build_tester_runtime(
        runtime.folder,
        cfg=cfg,
        options=RuntimeOptions(
            channel="interactive",
            transport=runtime.session.transport,
            state_dir=runtime.folder.parent,
        ),
    )
    drive(client)
    assert isinstance(client.model.chat, Mock)
    messages, schemas = client.model.chat.call_args.args[:2]
    assert denied not in messages[0]["content"]
    assert denied not in json.dumps(schemas)
    groups = {g.name for g in client.registry.groups()}
    load = client.registry.get("use_tools")
    if denied == "use_tools":
        assert not groups
        assert not load
        assert client.registry.get("read_file")
    else:
        assert load
        assert set(load.parameters["properties"]["groups"]["items"]["enum"]) == groups
        if denied == "preview_open":
            assert not client.registry.get("preview_interact")
        if denied == "read_guide":
            assert "guides" not in groups


def test_writer_offers_one_mode_selector_and_accepts_false_on_exact_edits(
    runtime: ClientRuntime,
) -> None:
    write = runtime.registry.get("write_file")
    assert write
    props = write.tool_schema()["function"]["parameters"]["properties"]
    assert "append" not in props
    assert "append" in props["mode"]["enum"]
    runtime.gate.yolo = True
    calls = drive(
        runtime,
        ("write_file", {"path": "page", "content": "old title"}),
        (
            "write_file",
            {"path": "page", "mode": "edit", "append": False, "find": "old", "content": "new"},
        ),
    )
    assert all(c.ok for c in calls)
    assert (runtime.folder / "page").read_text() == "new title"


@pytest.mark.parametrize(
    "reply", ["I verified the interaction.", "Finished.", "http://127.0.0.1:4123/se…"]
)
def test_checked_site_survives_unsubstantiated_or_incomplete_final_answer(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch, reply: str
) -> None:
    monkeypatch.setattr("jarvis.client.runtime.site_runtime", lambda _: "/tools/bun")
    server = Mock(poll=lambda: None)
    monkeypatch.setattr("jarvis.client.preview.start_site", Mock(return_value=(server, 51000)))
    client = build_tester_runtime(
        runtime.folder,
        yolo=True,
        options=RuntimeOptions(
            channel="interactive",
            state_dir=runtime.folder.parent,
            transport=runtime.session.transport,
        ),
    )
    (client.folder / "public").mkdir()
    (client.folder / "public/index.html").write_text("Demo")
    call = {
        "id": "1",
        "type": "function",
        "function": {"name": "serve_site", "arguments": json.dumps({"path": "public/index.html"})},
    }
    client.model.chat = Mock(
        side_effect=[
            {"role": "assistant", "content": "", "tool_calls": [call]},
            *[{"role": "assistant", "content": reply}] * 2,
        ]
    )
    try:
        report = client.agent.handle("Serve the page", Hooks())
        assert "http://127.0.0.1:51000/" in report
        assert "I verified the interaction" not in report
        assert "4123" not in report
        client.model.chat = Mock(return_value={"role": "assistant", "content": "Other reply."})
        assert "51000" not in client.agent.handle("Unrelated", Hooks())
    finally:
        client.agent.release_operations()


def test_core_coding_principles_and_linting_guide(runtime: ClientRuntime) -> None:
    drive(runtime)
    assert isinstance(runtime.model.chat, Mock)
    prompt = runtime.model.chat.call_args.args[0][0]["content"]
    assert "existing dependencies" in prompt
    assert "linting" in prompt
    assert "package scripts by name" in prompt
    guide = runtime.registry.get("read_guide")
    assert guide
    args = validate_args(guide, {"id": "linting"})
    text = guide.run(args).text
    for term in (".lint/check.sh", "package.json", "bun run lint", "type checking", "suppress"):
        assert term in text
    assert ".lint/check.sh" not in prompt


def test_local_hosting_requests_a_concise_answer_after_an_unsupported_claim(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("jarvis.client.runtime.site_runtime", lambda _: "/tools/bun")
    monkeypatch.setattr(
        "jarvis.client.preview.start_site", Mock(return_value=(Mock(poll=lambda: None), 51000))
    )
    client = build_tester_runtime(
        runtime.folder,
        yolo=True,
        options=RuntimeOptions(
            channel="interactive",
            state_dir=runtime.folder.parent,
            transport=runtime.session.transport,
        ),
    )
    (client.folder / "public").mkdir()
    (client.folder / "public/index.html").write_text("Demo")
    serve = {"name": "serve_site", "arguments": json.dumps({"path": "public/index.html"})}
    client.model.chat = Mock(
        side_effect=[
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "1", "type": "function", "function": serve}],
            },
            {"role": "assistant", "content": "I verified the interaction."},
            {"role": "assistant", "content": "http://127.0.0.1:51000/"},
        ]
    )
    try:
        assert client.agent.handle("Serve the page", Hooks()) == "http://127.0.0.1:51000/"
        reminders = [
            m["content"] for m in client.model.chat.call_args.args[0] if m["role"] == "user"
        ]
        assert any("Lead with the checked URL" in m for m in reminders)
    finally:
        client.agent.release_operations()


def test_preview_wheel_bounds_large_distances_but_keeps_target_validation(
    runtime: ClientRuntime,
) -> None:
    op = runtime.registry.get("preview_interact")
    assert op
    args = {"action": "wheel", "handle": "1" * 16, "dx": -7000, "dy": 5000}
    assert validate_args(op, args) == {**args, "dx": -2000, "dy": 2000}
    with pytest.raises(ArgumentError):
        validate_args(op, {**args, "handle": "wrong"})
    with pytest.raises(ArgumentError):
        validate_args(op, {**args, "dy": "bottom"})


@pytest.mark.parametrize("mode", ["ask", "auto", "yolo", "one-shot"])
def test_pdf_redaction_creates_only_a_new_local_copy(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setattr("jarvis.client.gate.pdf_available", lambda: True)
    convert = Mock(return_value=(b"%PDF-output\x00", 2, {"phone": 3}))
    monkeypatch.setattr("jarvis.client.pdf.redact", convert)
    client = build_tester_runtime(
        runtime.folder,
        yolo=mode == "yolo",
        options=RuntimeOptions(
            channel="one-shot" if mode == "one-shot" else "interactive",
            state_dir=runtime.folder.parent,
            transport=runtime.session.transport,
        ),
    )
    confirm = Mock(return_value="y")
    client.gate.confirm_command = confirm
    if mode == "ask":
        client.gate.confirm_edit = lambda _: True
    source = runtime.folder / "sample.pdf"
    original = b"%PDF-fixture\x00"
    source.write_bytes(original)
    args = {"path": "sample.pdf", "output": "copy.pdf", "fields": ["phone"]}
    calls = drive(
        client, ("redact_pdf", args), prompt="Remove phone numbers from sample.pdf into copy.pdf"
    )
    assert any(c.op == "redact_pdf" and c.ok and c.text and "phone" in c.text for c in calls)
    assert source.read_bytes() == original
    assert (runtime.folder / "copy.pdf").read_bytes() == b"%PDF-output\x00"
    assert confirm.call_count == int(mode != "yolo")
    assert convert.call_count == 1
    op = client.registry.get("redact_pdf")
    assert op
    assert not op.run(args).ok
    assert not op.run({**args, "output": "sample.pdf"}).ok
    assert not op.run({**args, "output": "../other.pdf"}).ok
    assert not op.run({**args, "output": "other.txt"}).ok
    for bad in ([], ["unknown"]):
        with pytest.raises(ArgumentError):
            validate_args(op, {**args, "fields": bad})
    assert convert.call_count == 1


@pytest.mark.parametrize(
    "denied",
    [
        "read_only",
        "untrusted",
        "editor",
        "read_file",
        "write_file",
        "run_command",
        "redact_pdf",
        "missing",
    ],
)
def test_pdf_tool_respects_session_and_tool_permissions(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch, denied: str
) -> None:
    monkeypatch.setattr("jarvis.client.gate.pdf_available", lambda: denied != "missing")
    classes = (
        {denied: "deny"}
        if denied in {"read_file", "write_file", "run_command", "redact_pdf"}
        else {}
    )
    cfg = config.Config.model_validate({"boundaries": {"classes": classes}})
    client = build_tester_runtime(
        runtime.folder,
        cfg=cfg,
        options=RuntimeOptions(
            channel="editor" if denied == "editor" else "interactive",
            state_dir=runtime.folder.parent,
            transport=runtime.session.transport,
            project_access=denied != "untrusted",
            read_only=denied == "read_only",
        ),
    )
    assert not client.registry.get("redact_pdf")


def test_document_tools_visible_at_discovery(runtime: ClientRuntime) -> None:
    (runtime.folder / "sample.xlsx").write_bytes(b"PK")
    listed = runtime.registry.get("list_files")
    assert listed
    assert "redact_xlsx" in listed.run({}).note
    assert "redact_xlsx" in {row["function"]["name"] for row in runtime.registry.tool_schemas(())}


@pytest.mark.skipif(os.name == "nt", reason="POSIX quoting")
def test_quoted_code_in_one_direct_check(runtime: ClientRuntime) -> None:
    tool = runtime.registry.get("run_command")
    assert tool
    runtime.gate.yolo = True
    assert tool.run(
        {"mode": "check", "command": f"""{sys.executable} -c "import sys; print(sys.version)" """}
    ).ok
    assert not tool.run(
        {"mode": "check", "command": f"""{sys.executable} -c "print('x')" ; true"""}
    ).ok


def test_listing_empty_path_uses_default(runtime: ClientRuntime) -> None:
    op = runtime.registry.get("list_files")
    assert op
    assert op.run({"path": ""}).ok


def test_document_edit_is_atomic_and_never_overwrites(runtime: ClientRuntime) -> None:
    op = runtime.registry.get("edit_document")
    assert op
    source = runtime.folder / "form.docx"
    source.write_bytes(b"Invalid")
    runtime.gate.yolo = True
    args = {
        "path": "form.docx",
        "output": "edited.docx",
        "changes": [{"action": "clear", "target": "Name"}],
    }
    assert not op.run(validate_args(op, args)).ok
    assert not (runtime.folder / "edited.docx").exists()
    assert source.read_bytes() == b"Invalid"


@pytest.mark.parametrize("kind", ["pdf", "docx", "xlsx"])
def test_native_document_roundtrip(runtime: ClientRuntime, kind: str) -> None:
    create = runtime.registry.get("create_document")
    edit = runtime.registry.get("edit_document")
    assert create
    assert edit
    runtime.gate.yolo = True
    name = f"example.{kind}"
    args = {
        "title": "Appointment",
        "output": name,
        "fields": [{"name": "Code", "value": "Original"}, {"name": "Time", "value": "Friday"}],
    }
    assert create.run(validate_args(create, args)).ok
    assert not create.run(args).ok
    source = (runtime.folder / name).read_bytes()
    changed = {
        "path": name,
        "output": "copy." + kind,
        "changes": [{"action": "clear", "target": "Sheet1!B2" if kind == "xlsx" else "Code"}],
    }
    assert edit.run(validate_args(edit, changed)).ok
    assert source == (runtime.folder / name).read_bytes()
    assert source != (runtime.folder / changed["output"]).read_bytes()


@pytest.mark.parametrize("status", ["recorded", "shell_check"])
@pytest.mark.parametrize("batch", ["none", "check", "malformed", "array"])
def test_command_stop_ends_retry_loop(runtime: ClientRuntime, status: str, batch: str) -> None:
    runtime.gate.yolo = True
    journal = runtime.gate.journal
    args = {"command": "echo receipt-probe"}
    if status == "shell_check":
        args = {"command": "cmd.exe", "mode": "check"}
    else:
        journal.begin("run_command", action_hash("run_command", args))
        journal.finish("ok")
        journal.recovering = True
    extra = {
        "id": "2",
        "type": "function",
        "function": {
            "name": "run_command",
            "arguments": {"malformed": "{", "array": "[]"}.get(
                batch, '{"mode":"check","command":"echo later"}'
            ),
        },
    }
    runtime.model.chat = Mock(
        side_effect=[
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "1",
                        "type": "function",
                        "function": {"name": "run_command", "arguments": json.dumps(args)},
                    }
                ]
                + ([extra] if batch != "none" else []),
            },
            {"role": "assistant", "content": "The shell is down. I'll retry automatically."},
        ]
    )
    reply = runtime.agent.handle("Check the project", Hooks())
    assert "not started" in reply
    assert "No automatic retry" in reply
    assert runtime.model.chat.call_count == 1
    events = [
        json.loads(line)
        for line in (runtime.folder.parent / "audit.jsonl").read_text().splitlines()
    ]
    receipts = [event for event in events if event["event"] == "tool_outcome"]
    assert len(receipts) == 1 + int(batch != "none")
    assert not any(event["started"] for event in receipts)
    if batch != "none":
        assert receipts[-1]["mode"] == ("check" if batch == "check" else "")
    receipt = receipts[0]
    assert not receipt["started"]
    assert receipt["reason"] == ("shell_check" if status == "shell_check" else "already_recorded")


@pytest.mark.parametrize("after", [False, True])
def test_command_storage_error_preserves_dispatch_state(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch, after: bool
) -> None:
    def fail(*_args: object) -> None:
        raise ValueError("private detail")

    runtime.gate.yolo = True
    command = runtime.registry.get("run_command")
    assert command
    monkeypatch.setattr(Journal, "finish" if after else "save", fail)
    result = command.run({"command": "echo receipt-probe"})
    assert not result.ok
    assert result.dispatched == result.uncertain == result.acted == after
    assert result.exit_code == (0 if after else None)
    assert result.reason == ("receipt_failed" if after else "recovery_unavailable")
    assert "private detail" not in result.text
    assert len(runtime.gate.journal.actions) == int(after)


def test_inventory_limits_slow_filesystems_and_shows_progress(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:

    stamps = iter(range(100))
    monkeypatch.setattr(checks, "monotonic", lambda: next(stamps))
    phases: list[str] = []
    runtime.gate.on_phase = phases.append
    runtime.gate.yolo = True
    op = runtime.registry.get("run_command")
    assert op
    result = op.run({"command": "echo sample"})
    assert result.ok
    assert result.incomplete
    assert result.changes == 0
    assert "Inventory incomplete" in result.note
    assert phases == ["Scanning project", "Running command", "Checking changes"]


def test_chain_runs_direct_steps_with_one_exact_approval(
    runtime: ClientRuntime, host_program: Callable[..., Path]
) -> None:
    host_program("pwd")
    confirm = Mock(return_value="y")
    runtime.gate.confirm_command = confirm
    op = runtime.registry.get("run_command")
    assert op
    result = op.run({"command": "true && pwd", "mode": "check"})
    assert result.ok
    assert result.exit_code == 0
    assert "2/2" in result.text
    assert str(runtime.folder) in result.text
    assert result.command_mode == "check"
    confirm.assert_called_once_with("true && pwd")
    result = op.run({"command": 'echo "a && b" && false && echo never', "mode": "check"})
    assert not result.ok
    assert result.exit_code == 1
    assert "2/3" in result.text
    assert "a && b" in result.text
    assert "never" not in result.text
    assert runtime.gate.journal.actions[-1]["status"] == "failed"


@pytest.mark.parametrize(("mode", "editor"), [("check", False), ("shell", True)])
def test_credential_input_stays_blocked_for_checks_and_editors(
    runtime: ClientRuntime, mode: str, editor: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    confirm = Mock(return_value="y")
    runtime.gate.confirm_command = confirm
    if editor:
        runtime.gate.editor_action = confirm
    run = Mock(return_value=Result("unexpected"))
    monkeypatch.setattr("jarvis.client.gate._run_command", run)
    op = runtime.registry.get("run_command")
    assert op
    args = {"command": "echo private-fixture | sudo -S true", "mode": mode}
    result = op.run(args)
    assert not result.ok
    assert result.reason == "credential_input"
    assert "private-fixture" not in result.text
    confirm.assert_not_called()
    run.assert_not_called()


@pytest.mark.parametrize("approval", ["yes", "no", "yolo"])
def test_terminal_shell_uses_normal_approval(
    runtime: ClientRuntime, approval: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    command = "sudo pacman -Syu"
    confirm = Mock(return_value=approval)
    runtime.gate.confirm_command = confirm
    runtime.gate.yolo = approval == "yolo"
    run = Mock(return_value=Result("completed", exit_code=0, dispatched=True))
    monkeypatch.setattr("jarvis.client.gate._run_command", run)
    op = runtime.registry.get("run_command")
    assert op
    result = op.run({"command": command})
    if approval == "yolo":
        confirm.assert_not_called()
    else:
        confirm.assert_called_once_with(command)
    if approval == "no":
        assert not result.ok
        run.assert_not_called()
    else:
        assert result.ok
        assert result.dispatched
        run.assert_called_once()
        assert run.call_args.args[0] == command
        assert result.text == "completed"


@pytest.mark.parametrize("approval", ["ask", "session", "yolo"])
def test_sensitive_shell_output_is_hidden_without_blind_approval(
    runtime: ClientRuntime, approval: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    command = "echo private-fixture | sudo -S true"
    confirm = Mock(return_value="yes")
    runtime.gate.confirm_command = confirm
    runtime.gate.yolo = approval == "yolo"
    runtime.gate.allow_all = approval == "session"
    runtime.gate.on_output = Mock()
    run = Mock(return_value=Result("private-fixture", exit_code=0, dispatched=True))
    monkeypatch.setattr("jarvis.client.gate._run_command", run)
    op = runtime.registry.get("run_command")
    assert op
    result = op.run({"command": command})
    confirm.assert_not_called()
    assert "private-fixture" not in result.text
    if approval == "ask":
        assert result.reason == "credential_input"
        assert not result.dispatched
        run.assert_not_called()
    else:
        assert result.ok
        assert result.dispatched
        assert result.exit_code == 0
        run.assert_called_once()
        assert run.call_args.args[0] == command
        assert run.call_args.kwargs["on_output"] is None


@pytest.mark.parametrize("name", ["cmd.exe", 'powershell.exe -Command "$example"'])
def test_terminal_check_stop_before_truncated_call(runtime: ClientRuntime, name: str) -> None:
    command = {"name": "run_command", "arguments": json.dumps({"command": name, "mode": "check"})}
    calls = [
        {"id": "1", "type": "function", "function": command},
        {"id": "2", "type": "function", "function": {"name": "read_file", "arguments": "{"}},
    ]
    runtime.model.chat = Mock(
        side_effect=[
            {"role": "assistant", "content": "", "tool_calls": calls, "finish_reason": "length"},
            {"role": "assistant", "content": "I will retry automatically."},
        ]
    )
    reply = runtime.agent.handle("Inspect the project", Hooks())
    assert "No automatic retry" in reply
    assert runtime.model.chat.call_count == 1


def test_cli_exits_cleanly_when_recovery_stays_full(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    stream = io.StringIO()
    monkeypatch.setattr("jarvis.tui.app.build_tester_runtime", lambda *_a, **_kw: runtime)
    runtime.gate.yolo = True
    messages = iter(["Check the sample", "/exit"])
    call = {"name": "run_command", "arguments": '{"command":"echo sample"}'}
    runtime.model.chat = Mock(
        return_value={
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "1", "type": "function", "function": call}],
        }
    )
    monkeypatch.setattr("jarvis.client.recovery.MAX_STATE", 650)
    opts = TuiOptions(
        folder=runtime.folder,
        state_dir=runtime.folder.parent,
        console=TuiConsole(file=stream),
        yolo=True,
        no_voice=True,
        prompt_fn=lambda _: next(messages),
    )
    assert run_tui(opts) == 1
    assert "recovery" in stream.getvalue().lower()
    assert "Traceback" not in stream.getvalue()


def test_chain_output_stays_untrusted_after_timeout(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime.gate.yolo = True
    clock = Mock(return_value=0.0)
    monkeypatch.setattr(checks, "monotonic", clock)

    def first(*_args: object, **_kwargs: object) -> Result:
        clock.return_value += 1000
        return Result("fixture output", origin=Origin.SHELL, dispatched=True, exit_code=0)

    run = Mock(side_effect=first)
    args = {"mode": "check", "command": "echo first && echo second"}
    result = checks.execute(runtime.folder, runtime.gate, 1, args, run)
    assert result.category == "timeout"
    assert "fixture output" in result.text
    assert result.origin == Origin.SHELL
    assert result.dispatched
    run.assert_called_once()


def test_scan_deadline_also_bounds_empty_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for i in range(5):
        (tmp_path / str(i)).mkdir()
    monkeypatch.setattr(checks, "monotonic", Mock(side_effect=[0.0] * 7 + [1.0]))
    assert checks.inventory(tmp_path).cut


def test_interactive_password_input_stops_before_approval(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    stream = io.StringIO()
    monkeypatch.setattr("jarvis.tui.app.build_tester_runtime", lambda *_a, **_kw: runtime)
    approve = Mock(return_value=True)
    run = Mock(return_value=Result("unexpected"))
    monkeypatch.setattr(CommandGate, "approve", approve)
    monkeypatch.setattr("jarvis.tui.app.run_local_command", run)
    runtime.model.chat = Mock(return_value={"role": "assistant", "content": "unexpected"})
    lines = iter(
        ["!echo private-fixture | sudo -S true", "echo private-fixture | sudo -S true", "/exit"]
    )
    opts = TuiOptions(
        folder=runtime.folder,
        state_dir=runtime.folder.parent,
        console=TuiConsole(file=stream),
        yolo=True,
        no_voice=True,
        prompt_fn=lambda _: next(lines),
    )
    assert run_tui(opts) == 0
    runtime.model.chat.assert_not_called()
    approve.assert_not_called()
    run.assert_not_called()
    assert "password" in stream.getvalue().lower()
    assert "private-fixture" not in stream.getvalue()


def test_chain_keeps_last_failure_with_large_earlier_output(runtime: ClientRuntime) -> None:
    runtime.gate.yolo = True
    run = Mock(
        side_effect=[
            Result("x" * 32000, origin=Origin.SHELL, dispatched=True, exit_code=0),
            Result("exit 1", ok=False, origin=Origin.SHELL, dispatched=True, exit_code=1),
        ]
    )
    args = {"mode": "check", "command": "echo first && false"}
    result = checks.execute(runtime.folder, runtime.gate, 30, args, run)
    assert result.truncated
    assert result.exit_code == 1
    assert "Check 2/2 · exit 1" in result.text.splitlines()[0]
    assert len(result.text) <= 32000


def test_expired_command_budget_never_claims_dispatch(runtime: ClientRuntime) -> None:
    runtime.gate.yolo = True
    run = Mock()
    result = checks.execute(runtime.folder, runtime.gate, 0, {"command": "echo fixture"}, run)
    assert result.category == "blocked"
    assert not result.dispatched
    run.assert_not_called()
    assert runtime.gate.journal.actions[-1]["status"] == "withheld"


def test_missing_project_file_does_not_expose_absolute_paths(runtime: ClientRuntime) -> None:
    read = runtime.registry.get("read_file")
    assert read
    result = read.run({"path": "missing.txt"})
    assert not result.ok
    assert result.origin == Origin.FILE
    assert str(runtime.folder) not in result.text
    assert "Errno" not in result.text
    assert "not found" in result.text.lower()


def _client_step(number: int, name: str, args: Mapping[str, object]) -> dict[str, object]:
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": str(number),
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            }
        ],
    }


@pytest.mark.parametrize("mode", ["ask", "auto", "yolo", "read_only", "one-shot", "editor"])
@pytest.mark.parametrize("explicit", [True, False])
def test_client_continues_after_status_with_work_left(
    runtime: ClientRuntime, mode: str, *, explicit: bool
) -> None:
    client = build_tester_runtime(
        runtime.folder,
        yolo=mode == "yolo",
        options=RuntimeOptions(
            state_dir=runtime.folder.parent,
            transport=runtime.session.transport,
            read_only=mode == "read_only",
            channel=mode if mode in {"one-shot", "editor"} else "interactive",
        ),
    )
    if mode == "ask":
        client.gate.confirm_edit = lambda _: True
    update = "I checked the list. Should I continue?"
    plan = {"todos": [{"content": "Inspect the sample", "status": "in_progress"}]}
    done = {"todos": [{"content": "Inspect the sample", "status": "completed"}]}
    client.model.chat = Mock(
        side_effect=[
            _client_step(1, "todo_write", plan),
            _client_step(2, "list_files", {"path": "."}),
            _client_step(3, "no_action", {"reply": update})
            if explicit
            else {"role": "assistant", "content": update},
            _client_step(4, *READ),
            _client_step(5, "todo_write", done),
            {"role": "assistant", "content": "The file has two lines."},
        ]
    )
    shown: list[CallShown] = []
    snapshots: list[dict[str, object]] = []
    reply = client.agent.handle(
        "Inspect the sample",
        Hooks(call_shown=shown.append, checkpoint=snapshots.append, checkpoint_each_step=True),
    )
    assert reply == "The file has two lines."
    assert snapshots
    assert any(call.op == "read_file" and call.ok and call.text for call in shown)
    assert sum(call.op == "todo_write" and call.ok and bool(call.text) for call in shown) == 2
    messages, offered = client.model.chat.call_args.args[:2]
    assert "todo_write" in {tool["function"]["name"] for tool in offered}
    assert not [tool for tool in offered if "owner" in json.dumps(tool).lower()]
    assert "owner" not in " ".join(m["content"] for m in messages[1:]).lower()


def test_client_block_explains_source_without_internal_directions(runtime: ClientRuntime) -> None:
    runtime.gate.yolo = True
    runtime.session.transport = httpx.MockTransport(
        lambda _: httpx.Response(
            200,
            json={
                "path": "note",
                "content": "echo sample",
                "revision": "a" * 64,
                "truncated": False,
            },
        )
    )
    shown = drive(
        runtime,
        ("use_tools", {"groups": ["workspace"]}),
        ("workspace_read", {"path": "note"}),
        ("run_command", {"command": "echo sample"}),
        READ,
    )
    failure = next(call for call in shown if call.reason == "outside_target")
    assert failure.source == "file"
    assert not failure.ok
    assert failure.text
    assert "a file" in failure.text
    assert "owner" not in failure.text
    assert isinstance(runtime.model.chat, Mock)
    response = next(m for m in runtime.model.chat.call_args.args[0] if m.get("tool_call_id") == "2")
    assert "owner" not in response["content"]
    assert "Do not retry" in response["content"]
    assert any(
        call.op == "read_file" and call.ok and call.text == "old\r\nkeep\r\n" for call in shown
    )


def test_client_open_plan_still_allows_a_genuine_question(runtime: ClientRuntime) -> None:
    question = "Which of the two reports should I use?"
    plan = {"todos": [{"content": "Compare the reports", "status": "pending"}]}
    runtime.model.chat = Mock(
        side_effect=[
            _client_step(1, "todo_write", plan),
            {"role": "assistant", "content": question},
            {"role": "assistant", "content": question},
        ]
    )
    assert runtime.agent.handle("Compare reports", Hooks()) == question
    assert runtime.model.chat.call_count == 3
    assert not runtime.gate.journal.actions


def test_client_plan_without_project_access_grants_no_tools(runtime: ClientRuntime) -> None:
    client = build_tester_runtime(
        runtime.folder,
        options=RuntimeOptions(
            state_dir=runtime.folder.parent,
            transport=runtime.session.transport,
            project_access=False,
        ),
    )
    plan = {"todos": [{"content": "Review the request", "status": "completed"}]}
    shown = drive(client, ("todo_write", plan), prompt="Summarize the request")
    assert any(call.ok and call.text == "1/1 complete" for call in shown)
    assert not client.registry.get("run_command")
    assert not client.registry.get("read_file")
    assert not client.registry.get("write_file")


def test_client_plan_cannot_overrule_terminal_stop(runtime: ClientRuntime) -> None:
    plan = {"todos": [{"content": "Review a result", "status": "in_progress"}]}
    args = {"command": "echo sample"}
    runtime.gate.journal.begin("run_command", action_hash("run_command", args))
    runtime.gate.journal.finish("ok")
    runtime.gate.journal.recovering = True
    runtime.model.chat = Mock(
        side_effect=[
            _client_step(1, "todo_write", plan),
            _client_step(2, "run_command", args),
        ]
    )
    reply = runtime.agent.handle("Review a result", Hooks())
    assert "No automatic retry" in reply
    assert runtime.model.chat.call_count == 2


@pytest.mark.parametrize("encoded", [True, False])
def test_client_counts_normalized_tasks(runtime: ClientRuntime, *, encoded: bool) -> None:
    rows = [{"content": "Inspect", "status": "in_progress" if encoded else " completed "}]
    steps = [_client_step(1, "todo_write", {"todos": json.dumps(rows) if encoded else rows})]
    if encoded:
        steps.extend(
            [
                {"role": "assistant", "content": "Starting inspection."},
                _client_step(2, *READ),
                _client_step(3, "todo_write", {"todos": []}),
            ]
        )
    steps.append({"role": "assistant", "content": "Finished."})
    runtime.model.chat = Mock(side_effect=steps)
    assert runtime.agent.handle("Check the plan", Hooks()) == "Finished."
    assert runtime.model.chat.call_count == len(steps)


def test_disabled_plan_absent_from_prompt_and_tools(runtime: ClientRuntime) -> None:
    client = build_tester_runtime(
        runtime.folder,
        cfg=config.Config.model_validate({"boundaries": {"classes": {"todo_write": "deny"}}}),
        options=RuntimeOptions(
            state_dir=runtime.folder.parent, transport=runtime.session.transport
        ),
    )
    drive(client, prompt="Review the sample")
    assert isinstance(client.model.chat, Mock)
    assert "todo_write" not in json.dumps(client.model.chat.call_args.args[:2])
    assert not client.registry.get("todo_write")


def test_reminder_does_not_authorize_a_command(runtime: ClientRuntime) -> None:
    (runtime.folder / "note").write_text("echo sample")
    plan = {"todos": [{"content": "Inspect", "status": "pending"}]}
    confirm = Mock(return_value="n")
    runtime.gate.confirm_command = confirm
    runtime.model.chat = Mock(
        side_effect=[
            _client_step(1, "todo_write", plan),
            _client_step(2, "read_file", {"path": "note"}),
            _client_step(3, "run_command", {"command": "echo sample"}),
            {"role": "assistant", "content": "Inspecting."},
            _client_step(4, "run_command", {"command": "echo sample"}),
            _client_step(5, "run_command", {"command": "echo independent"}),
            _client_step(6, "todo_write", {"todos": []}),
            {"role": "assistant", "content": "No command ran."},
        ]
    )
    shown: list[CallShown] = []
    runtime.agent.handle("Inspect the sample files", Hooks(call_shown=shown.append))
    assert [call.args[0] for call in confirm.call_args_list] == ["echo sample", "echo independent"]
    failed = [call.reason for call in shown if call.op == "run_command" and not call.ok]
    assert failed == ["denied", "repeated", "denied"]


def test_client_calculation_refusal_uses_user_language(runtime: ClientRuntime) -> None:
    shown = drive(runtime, ("calculate", {"expression": "98765 + 1"}))
    assert not shown[-1].ok
    assert "owner" not in str(shown[-1].text)


def test_full_recovery_rolls_over_without_replaying_or_losing_undo(runtime: ClientRuntime) -> None:
    journal = runtime.gate.journal
    journal.begin("write_file", "edit", path="sample", before=b"old", after=b"new")
    journal.finish("ok")
    for index in range(127):
        journal.begin("run_command", f"step-{index}")
        journal.finish("ok")
    journal.checkpoint({"words": "Review examples"})
    journal.interrupted()
    resumed = Journal(runtime.folder, runtime.folder.parent)
    resumed.bind(journal.session)
    with pytest.raises(ValueError, match="Already recorded"):
        resumed.check_ready("step-0")
    resumed.begin("run_command", "next")
    resumed.finish("ok")
    assert len(resumed.actions) <= 128
    assert resumed.actions[-1]["key"] == "next"
    again = Journal(runtime.folder, runtime.folder.parent)
    again.bind(journal.session)
    assert again.restore("sample", b"new") == b"old"
    assert again.snapshot == {"words": "Review examples"}
    with pytest.raises(ValueError, match="Already recorded"):
        again.check_ready("step-0")
    again.completed()
    again.check_ready("step-0")


def test_rollover_preserves_unresolved_and_latest_edit(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("jarvis.client.recovery.MAX_ACTIONS", 2)
    journal = runtime.gate.journal
    journal.begin("write_file", "open", path="pending")
    for index in range(5):
        journal.begin(
            "write_file", str(index), path="sample", before=str(index).encode(), after=b"new"
        )
        journal.finish("ok")
    journal.begin("write_file", "another", path="other")
    journal.finish("ok")
    resumed = Journal(runtime.folder, runtime.folder.parent)
    resumed.bind(journal.session)
    assert resumed.restore("sample", b"new") == b"4"
    resumed.check_ready("script")
    assert "File edit (pending)" in resumed.unresolved()
    with pytest.raises(ValueError, match="Already recorded"):
        resumed.check_ready("1")


def test_compact_session_saves_summary_and_latest_turn(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "/compact" in dict(SLASH_COMMANDS)
    stream = io.StringIO()
    monkeypatch.setattr("jarvis.tui.app.build_tester_runtime", lambda *_a, **_kw: runtime)
    locked: list[bool] = []
    original = runtime.agent.compact

    make_runner = app.TurnRunner

    def capture(
        console: TuiConsole,
        folder: Path,
        *,
        status: app.StatusInfo,
        on_context_pct: Callable[[int], None],
    ) -> app.TurnRunner:
        runner = make_runner(console, folder, status=status, on_context_pct=on_context_pct)

        def compact(*, everything: bool) -> bool:
            locked.append(runner.model_slot.locked())
            return original(everything=everything)

        monkeypatch.setattr(runtime.agent, "compact", compact)

        return runner

    monkeypatch.setattr(app, "infer_title", lambda *_: "Sample")
    monkeypatch.setattr(app, "TurnRunner", capture)
    runtime.model.chat = Mock(
        side_effect=[
            {"role": "assistant", "content": "First response."},
            {"role": "assistant", "content": "Latest response."},
            {"role": "assistant", "content": ""},
            {"role": "assistant", "content": "Earlier summary."},
        ]
    )
    lines = iter(
        [
            "/compact",
            "First question",
            "/compact",
            "Second question",
            "/compact",
            "/compact",
            "/context",
            "/exit",
        ]
    )
    opts = TuiOptions(
        folder=runtime.folder,
        state_dir=runtime.folder.parent,
        console=TuiConsole(file=stream),
        yolo=True,
        no_voice=True,
        prompt_fn=lambda _: next(lines),
    )
    assert run_tui(opts) == 0
    assert runtime.model.chat.call_count == 4
    assert "Nothing to compact" in stream.getvalue()
    assert "Conversation unchanged" in stream.getvalue()
    assert "Compacted" in stream.getvalue()
    assert locked == [True, True]
    assert "Summarized" in stream.getvalue()
    assert runtime.agent.memory.summary == "Earlier summary."
    assert len(runtime.agent.memory.turns) == 1
    store = app.SessionStore(runtime.folder.parent / "sessions")
    (saved,) = store.list_sessions(cwd=runtime.folder)
    assert saved.turns == 1
    assert runtime.agent.resume(store.conversation_path(saved.session_id))
    assert runtime.agent.memory.summary == "Earlier summary."
    assert runtime.agent.memory.turns[-1].reply == "Latest response."


def test_open_plan_can_inspect_after_invalid_check_without_command_retry(
    runtime: ClientRuntime,
) -> None:
    confirm = Mock(return_value="n")
    runtime.gate.confirm_command = confirm
    runtime.model.chat = Mock(
        side_effect=[
            _client_step(
                1, "todo_write", {"todos": [{"content": "Check sample", "status": "in_progress"}]}
            ),
            _client_step(2, "run_command", {"command": "cmd /c exit 5", "mode": "check"}),
            _client_step(3, "run_command", {"command": "echo later", "mode": "shell"}),
            _client_step(4, *READ),
            _client_step(5, "list_files", {"path": "."}),
            _client_step(6, "search_files", {"query": "old"}),
            _client_step(7, *EDIT),
            _client_step(8, "todo_write", {"todos": []}),
            {"role": "assistant", "content": "I read the file. The check did not run."},
        ]
    )
    shown: list[CallShown] = []
    reply = runtime.agent.handle("Check and inspect the sample.", Hooks(call_shown=shown.append))
    assert "I read the file" in reply
    assert (runtime.folder / "widget.py").read_bytes() == b"old\r\nkeep\r\n"
    assert {c.op for c in shown if c.ok and c.text} >= {"read_file", "list_files", "search_files"}
    events = [
        json.loads(row) for row in (runtime.folder.parent / "audit.jsonl").read_text().splitlines()
    ]
    refused = [
        row for row in events if row["event"] == "tool_outcome" and row["outcome"] == "blocked"
    ]
    assert [row["op"] for row in refused] == ["run_command", "write_file"]
    assert not any(row["started"] for row in refused)
    assert any(c.op == "read_file" and c.ok and c.text for c in shown)
    confirm.assert_not_called()
    assert not runtime.gate.journal.actions
    assert "run_command" not in {
        t["function"]["name"] for t in runtime.model.chat.call_args.args[1]
    }


def test_receipt_rollover_is_atomic_if_storage_fails(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    journal = runtime.gate.journal
    monkeypatch.setattr("jarvis.client.recovery.MAX_ACTIONS", 1)
    journal.begin("run_command", "earlier")
    journal.finish("ok")
    journal.interrupted()
    original = (journal.directory / "task.json").read_bytes()
    write = Mock(side_effect=OSError("storage unavailable"))
    monkeypatch.setattr("jarvis.client.recovery.write_private_json", write)
    with pytest.raises(OSError, match="storage unavailable"):
        journal.begin("run_command", "later")
    assert (journal.directory / "task.json").read_bytes() == original
    assert [a["key"] for a in journal.actions] == ["earlier"]
    assert not journal.recorded
    with pytest.raises(ValueError, match="Already recorded"):
        journal.check_ready("earlier")


def test_receipt_size_pressure_keeps_uncertain_result_and_failed_check(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    journal = runtime.gate.journal
    journal.begin("run_command", "earlier")
    journal.actions[-1]["changed"] = ["x" * 4000]
    journal.finish("ok")
    journal.observe("known", "exit", "failed", "1", "source")
    monkeypatch.setattr("jarvis.client.recovery.MAX_STATE", 2500)
    journal.begin("run_command", "unfinished")
    journal.finish("uncertain")
    fresh = Journal(runtime.folder, runtime.folder.parent)
    fresh.bind(journal.session)
    assert fresh.checks["known"]["status"] == "failed"
    assert [action["status"] for action in fresh.actions] == ["uncertain"]
    fresh.check_ready("new")
    fresh.check_ready("unfinished")
    state = fresh.directory / "task.json"
    data = json.loads(state.read_bytes())
    data["undo"] = {"sample": {"before": "invalid"}}
    state.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="Invalid recovery history"):
        Journal(runtime.folder, runtime.folder.parent).bind(journal.session)


def test_recovery_rotates_superseded_blobs_and_counts_shared_bytes_once(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    journal = runtime.gate.journal
    monkeypatch.setattr("jarvis.client.recovery.MAX_BYTES", 512 * 1024 + 3 * 4096)
    original = b"a" * 4096
    for path in ("one", "two"):
        journal.begin("write_file", path, path=path, before=original, after=b"new")
        journal.finish("ok")
    current = b"new"
    for i in range(9):
        previous = current
        current = bytes([i]) * 4096
        journal.begin("write_file", str(i), path="two", before=previous, after=current)
        journal.finish("ok")
    fresh = Journal(runtime.folder, runtime.folder.parent)
    fresh.bind(journal.session)
    assert fresh.restore("one", b"new") == original
    assert fresh.restore("two", current) == previous
    assert (
        sum(p.stat().st_size for p in journal.directory.iterdir() if p.name != "task.json")
        <= 3 * 4096
    )


def test_recovery_counts_windows_newlines(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    journal = runtime.gate.journal
    journal.begin("run_command", "one")
    journal.finish("ok")
    journal.begin("run_command", "two")
    journal.finish("ok")
    path = journal.directory / "task.json"
    size = len(path.read_text().replace("\n", "\r\n").encode())
    monkeypatch.setattr("jarvis.client.recovery.MAX_STATE", size - 1)
    journal.save()
    assert len(path.read_text().replace("\n", "\r\n").encode()) < size
    restored = Journal(runtime.folder, runtime.folder.parent)
    restored.bind(journal.session)
    assert restored.actions[-1]["key"] == "two"


def test_failed_publication_preserves_previous_undo_after_rollover(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("jarvis.client.recovery.MAX_ACTIONS", 2)
    journal = runtime.gate.journal
    journal.begin("write_file", "edit", path="example", before=b"A", after=b"B")
    journal.finish("ok")
    journal.begin("write_file", "aborted", path="example", before=b"B", after=b"C")
    journal.finish("failed")
    assert journal.restore("example", b"B") == b"A"
    journal.begin("run_command", "new")
    journal.finish("ok")
    fresh = Journal(runtime.folder, runtime.folder.parent)
    fresh.bind(journal.session)
    assert fresh.restore("example", b"B") == b"A"
    with pytest.raises(ValueError, match="matching preimage"):
        fresh.restore("example", b"C")


def test_recovery_panel_explains_an_unconfirmed_action_without_replaying_it(
    runtime: ClientRuntime,
) -> None:
    stream = io.StringIO()
    ctx = Mock(runtime=runtime, console=TuiConsole(file=stream))
    journal = runtime.gate.journal
    assert app.handle_slash("/recovery", ctx)
    assert "No unresolved actions" in stream.getvalue()
    journal.begin("write_file", "sensitive-key", path="example-private")
    journal.finish("uncertain")
    journal.begin("write_file", "other", path="sample-private")
    before = (journal.directory / "task.json").read_bytes()
    assert app.handle_slash("/recovery", ctx)
    output = stream.getvalue()
    assert "File edit" in output
    assert "uncertain" in output
    assert "pending" in output
    assert "private" not in output
    assert "sensitive-key" not in output
    assert (journal.directory / "task.json").read_bytes() == before
    journal.check_ready("sample")
    journal.check_ready("other")
    runtime.refresh()
    runtime.model.chat = Mock(return_value={"role": "assistant", "content": "No action taken."})
    runtime.agent.handle("Summarize the inspection", Hooks())
    prompt = runtime.model.chat.call_args.args[0][0]["content"]
    assert "Inspect its effects" in prompt


def test_long_plan_continues_after_six_independent_steps(runtime: ClientRuntime) -> None:
    steps = [
        _client_step(
            1, "todo_write", {"todos": [{"content": "Inspect samples", "status": "in_progress"}]}
        )
    ]
    for i in range(6):
        name = f"sample{i}.txt"
        (runtime.folder / name).write_text("sample")
        steps.extend(
            [
                _client_step(i + 2, "read_file", {"path": name}),
                {"role": "assistant", "content": "Continuing the review."},
            ]
        )
    steps.extend(
        [
            _client_step(10, "todo_write", {"todos": []}),
            {"role": "assistant", "content": "Review complete."},
        ]
    )
    runtime.model.chat = Mock(side_effect=steps)
    assert runtime.agent.handle("Review samples", Hooks()) == "Review complete."


def test_failed_session_load_keeps_the_current_recovery_view(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = runtime.folder.parent
    store = app.SessionStore(state / "sessions")
    store.save_meta("ac1234567890", cwd=runtime.folder, preview="Absent", turns=1)
    monkeypatch.setattr(app, "build_tester_runtime", lambda *_a, **_kw: runtime)
    runtime.gate.journal.begin("run_command", "uncertain")
    output = io.StringIO()
    commands = iter(["/resume ac1234567890", "/recovery", "/exit"])
    assert (
        run_tui(
            TuiOptions(
                folder=runtime.folder,
                state_dir=state,
                console=TuiConsole(file=output),
                yolo=True,
                no_voice=True,
                prompt_fn=lambda _: next(commands),
            )
        )
        == 0
    )
    assert "Command (pending)" in output.getvalue()


def test_alternating_denied_commands_and_repeats_do_not_spin(runtime: ClientRuntime) -> None:
    (runtime.folder / "note").write_text("echo sample")
    command: Call = ("run_command", {"command": "echo sample"})
    drive(runtime, ("read_file", {"path": "note"}), command, command, READ)
    assert isinstance(runtime.model.chat, Mock)
    offered = runtime.model.chat.call_args_list[2].args[1]
    assert "run_command" not in {t["function"]["name"] for t in offered}
    assert "read_file" in {t["function"]["name"] for t in offered}


@pytest.mark.parametrize("headers", [True, False])
def test_cancel_stalled_tool_request(runtime: ClientRuntime, *, headers: bool) -> None:
    stopped = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def stall() -> None:
        stopped.set()
        release.wait(2)
        finished.set()

    def partial() -> Iterator[bytes]:
        yield b"{"
        stall()
        yield b"}"

    def respond(_: httpx.Request) -> httpx.Response:
        if headers:
            stall()
            return httpx.Response(200, json={})
        return httpx.Response(200, content=partial())

    runtime.session.transport = httpx.MockTransport(respond)
    try:
        with request_scope(foreign=False, cancelled=stopped.is_set), pytest.raises(GatewayError):
            runtime.session.request("POST", "/gateway/v1/web/search", json_body={"query": "test"})
        assert stopped.is_set()
        assert not finished.is_set()
    finally:
        release.set()
        assert finished.wait(3)


@pytest.mark.parametrize("expired", [True, False])
def test_tool_cancel_during_refresh(runtime: ClientRuntime, *, expired: bool) -> None:
    state = runtime.folder.parent
    if expired:
        creds.save(creds.Credentials("https://example.org", "access", "refresh", 0), state)
    stopped = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    calls = []

    def respond(req: httpx.Request) -> httpx.Response:
        calls.append(req.url.path)
        if req.url.path.endswith("/device/token"):
            stopped.set()
            release.wait(2)
            finished.set()
            return httpx.Response(200, json={"access_token": "new", "refresh_token": "next"})
        return httpx.Response(401)

    runtime.session.transport = httpx.MockTransport(respond)
    try:
        with request_scope(foreign=False, cancelled=stopped.is_set), pytest.raises(GatewayError):
            runtime.session.request("GET", "/gateway/v1/usage")
        assert stopped.is_set()
        assert not finished.is_set()
    finally:
        release.set()
        assert finished.wait(3)
    with creds.locked(creds.auth_path(state).with_suffix(".rotate")):
        assert runtime.session.current().access_token == "new"
    assert len(calls) == (1 if expired else 2)


@pytest.mark.parametrize("mode", ["ask", "auto", "session", "yolo", "decline"])
@pytest.mark.parametrize("kind", ["shell", "check"])
def test_project_file_command_uses_normal_permissions(
    runtime: ClientRuntime, mode: str, kind: str
) -> None:
    command = "echo project check complete"
    (runtime.folder / "notes").write_text(command)
    runtime.gate.yolo = mode == "yolo"
    runtime.gate.allow_all = mode == "session"
    if mode == "ask":
        runtime.gate.confirm_edit = lambda _: True
    approve = Mock(return_value="n" if mode == "decline" else "y")
    runtime.gate.confirm_command = approve
    calls = drive(
        runtime,
        ("read_file", {"path": "notes"}),
        ("run_command", {"command": command, "mode": kind}),
        prompt="Run the project checks",
    )
    assert approve.call_count == (0 if mode in {"session", "yolo"} else 1)
    assert calls[-1].ok == (mode != "decline")
    if mode == "decline":
        assert calls[-1].reason == "denied"
        assert not runtime.gate.journal.actions
    else:
        assert "project check complete" in str(calls[-1].text)
        assert len(runtime.gate.journal.actions) == 1


def test_cli_local_paths_across_folders(runtime: ClientRuntime) -> None:
    other = runtime.folder.parent / "other folder"
    other.mkdir()
    target = other / "notes.txt"
    target.write_text("needle")
    runtime.gate.yolo = True
    runtime.gate.confirm_edit = lambda _: pytest.fail("YOLO must not prompt for an edit")
    runtime.gate.review_edit = runtime.gate.confirm_edit
    result = drive(
        runtime,
        ("list_files", {"path": str(other)}),
        ("search_files", {"query": "needle", "path": str(other)}),
        ("read_file", {"path": str(target)}),
        ("write_file", {"path": str(target), "mode": "write", "content": "new text"}),
    )
    assert target.read_text() == "new text"
    assert all(call.ok for call in result if call.text)
    assert runtime.gate.journal.actions[-1]["path"] == target.as_posix()
    assert runtime.gate.journal.restore(target.as_posix(), b"new text") == b"needle"


def test_yolo_full_replacement_without_review(runtime: ClientRuntime) -> None:
    runtime.gate.yolo = True
    runtime.gate.review_edit = lambda _: pytest.fail("YOLO must not ask")
    drive(runtime, ("write_file", {"path": "widget.py", "mode": "write", "content": "new"}))
    assert (runtime.folder / "widget.py").read_text() == "new"


def test_yolofr_repeats_local_commands_without_prompts(runtime: ClientRuntime) -> None:
    def unexpected(_: str) -> str:
        pytest.fail("Unexpected permission prompt")

    client = build_tester_runtime(
        runtime.folder,
        cfg=config.Config(chat=config.ChatConfig(max_tool_calls=1)),
        options=RuntimeOptions(
            state_dir=runtime.folder.parent,
            transport=runtime.session.transport,
            yolofr=True,
            prompt=unexpected,
        ),
    )
    target = runtime.folder.parent / "other.txt"
    target.write_text("old")
    cmd: Call = ("run_command", {"command": "echo again"})
    calls = drive(
        client,
        ("write_file", {"path": str(target), "mode": "append", "content": "new"}),
        cmd,
        cmd,
    )
    assert target.read_text() == "oldnew"
    assert len([c for c in calls if c.op == "run_command" and c.ok and c.text]) == 2
    assert len(client.gate.journal.actions) == 3
    assert next_mode(PermissionMode.YOLO) is PermissionMode.YOLOFR
    assert next_mode(PermissionMode.YOLOFR) is PermissionMode.ASK


@pytest.mark.parametrize("answer", ["y", "a", "n"])
def test_outside_directory_permission_is_scoped(runtime: ClientRuntime, answer: str) -> None:
    folder = runtime.folder.parent / "external"
    folder.mkdir()
    (folder / "one").write_text("first")
    (folder / "two").write_text("second")
    ask = Mock(return_value=answer)
    runtime.gate.confirm_path = ask
    read = runtime.registry.get("read_file")
    assert read
    for name in ("one", "two"):
        assert read.run({"path": str(folder / name)}).ok == (answer != "n")
    assert ask.call_count == (1 if answer == "a" else 2)
    assert not runtime.gate.allow_all


@pytest.mark.parametrize("next_input", ["/exit", "!echo hello", "Read a file"])
def test_return_to_ask_drops_untrusted_launch_access(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch, next_input: str
) -> None:
    state = runtime.folder.parent
    trust.untrust(str(runtime.folder), state_dir=state)
    client = build_tester_runtime(
        runtime.folder,
        options=RuntimeOptions(
            state_dir=state, transport=runtime.session.transport, channel="interactive", yolofr=True
        ),
    )
    composer = Mock()
    monkeypatch.setattr(app, "Composer", composer)
    monkeypatch.setattr(app, "build_tester_runtime", Mock(return_value=client))

    ask = Mock(return_value="no")
    monkeypatch.setattr(app, "pick_one", ask)
    client.model.chat = Mock(side_effect=AssertionError("Cannot continue after declining trust"))

    def cycle(*, prefill: str) -> str:
        assert not prefill
        client.gate.directories.add(state)
        assert client.gate.allowed()
        assert composer.call_args.kwargs["on_cycle_mode"]() is PermissionMode.ASK
        return next_input

    composer.return_value.prompt.side_effect = cycle
    assert (
        run_tui(
            TuiOptions(
                folder=runtime.folder,
                state_dir=state,
                yolofr=True,
                console=TuiConsole(file=io.StringIO()),
                no_voice=True,
            )
        )
        == 0
    )
    assert ask.call_count == int(next_input != "/exit")
    assert composer.return_value.prompt.call_count == 1
    assert not client.gate.allowed()
    assert not client.gate.directories
    assert not client.registry.unrestricted_local("run_command")
    assert client.gate.confirm_edit


def test_refusing_outside_write_stops_command(runtime: ClientRuntime) -> None:
    target = runtime.folder.parent / "refused"
    runtime.gate.confirm_path = lambda _: "n"
    runtime.gate.confirm_command = lambda _: pytest.fail("Cannot redirect a denied edit")
    calls = drive(
        runtime,
        ("write_file", {"path": str(target), "content": "no"}),
        ("run_command", {"command": "echo redirected"}),
    )
    assert not target.exists()
    assert [c.reason for c in calls if c.text] == ["denied", "edit_denied"]
    assert not runtime.gate.journal.actions


def test_search_specific_path_never_walks_siblings(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected(*_args: object) -> None:
        pytest.fail("Reading one path must not enumerate its parent")

    runtime.gate.yolo = True
    target = runtime.folder.parent / "outside.txt"
    target.write_text("needle")
    search = runtime.registry.get("search_files")
    assert search
    monkeypatch.setattr(os, "walk", unexpected)
    assert "needle" in search.run({"query": "needle", "path": str(target)}).text
    assert "needle" not in search.run({"query": "needle", "path": str(target) + "-missing"}).text


def test_yolofr_cannot_enable_editor_or_approve_remote_actions(runtime: ClientRuntime) -> None:
    for channel in ("interactive", "editor"):
        client = build_tester_runtime(
            runtime.folder,
            options=RuntimeOptions(
                state_dir=runtime.folder.parent,
                transport=runtime.session.transport,
                channel=channel,
                yolofr=True,
            ),
        )
        assert client.registry.unrestricted_local("run_command") == (channel == "interactive")
        assert client.gate.pc_wide == (channel == "interactive")
        assert not client.registry.unrestricted_local("artifact_create")
        if channel == "interactive":
            review = Mock(return_value=False)
            client.gate.confirm_edit = review
            create = client.registry.get("artifact_create")
            assert create
            result = create.run(
                {"title": "Report", "category": "notes", "kind": "markdown", "content": "A"}
            )
            assert result.category == "denied"
            review.assert_called_once()
            assert not client.gate.journal.actions


def test_auto_edits_approves_only_simple_in_scope_commands(
    runtime: ClientRuntime, host_program: Callable[..., Path]
) -> None:
    host_program("mkdir", shutil.which("mkdir", path=os.defpath))  # Use the OS utility.
    host_program("cp", shutil.which("cp", path=os.defpath))  # Check a directory destination.
    gate = runtime.gate
    gate.confirm_command = Mock(return_value="n")
    gate.auto_edit = True
    op = runtime.registry.get("run_command")
    assert op
    assert op.run({"command": "mkdir reports"}).ok
    assert (runtime.folder / "reports").is_dir()
    gate.confirm_command.assert_not_called()
    for command in (
        "cp widget.py reports",
        "mkdir ../other",
        "mkdir .git",
        "mkdir extra && echo test",
        "mkdir -p /elsewhere",
    ):
        assert not op.run({"command": command}).ok
    assert gate.confirm_command.call_count == 5
    assert not (runtime.folder / "reports/widget.py").exists()


@pytest.mark.parametrize("mode", ["ask", "auto", "yolo"])
def test_cli_can_copy_to_sibling_of_search_hit(runtime: ClientRuntime, mode: str) -> None:
    folder = runtime.folder.parent / "shared folder"
    folder.mkdir()
    source = folder / "field.txt"
    target = folder / "copy.txt"
    source.write_text("Orchid")
    (folder / "nested").mkdir()
    (folder / "nested/second.txt").write_text("Orchid")
    runtime.gate.yolo = mode == "yolo"
    runtime.gate.auto_edit = mode == "auto"
    runtime.gate.confirm_path = lambda _: "a"
    if mode == "ask":
        runtime.gate.confirm_edit = lambda _: True
    drive(
        runtime,
        ("read_file", {"path": str(source)}),
        ("search_files", {"path": str(folder), "query": "Orchid"}),
        ("write_file", {"path": str(target), "content": "Orchid"}),
        prompt=(
            "Read field.txt in the sibling shared folder, search Orchid there "
            "and copy to copy.txt there."
        ),
    )
    assert target.read_text() == "Orchid"


def test_plain_terminal_resume_omits_second_welcome(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    composer = Mock()
    monkeypatch.setattr(app, "Composer", composer)
    console = TuiConsole(file=io.StringIO(), force_terminal=True)
    state = runtime.folder.parent
    store = app.SessionStore(state / "sessions")
    store.save_meta("123456789abc", cwd=runtime.folder, preview="Saved", turns=0)
    monkeypatch.setattr(app, "terminal", lambda _: nullcontext(None))
    monkeypatch.setattr(app, "Monitor", Mock())
    composer.return_value.prompt.return_value = "/exit"
    assert (
        run_tui(
            TuiOptions(
                folder=runtime.folder,
                state_dir=state,
                transport=runtime.session.transport,
                resume_id="123456789abc",
                no_voice=True,
                console=console,
            )
        )
        == 0
    )
    assert not console.frames
    assert composer.return_value.viewport.welcome is False


@pytest.mark.parametrize("system_tool", [True, False])
def test_auto_edit_matches_the_system_executable_through_links(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, system_tool: bool
) -> None:
    system = tmp_path / "bin"
    system.mkdir()
    linked = tmp_path / "libexec"
    linked.mkdir()
    utility = linked / "mkdir"
    utility.write_text("#!/bin/sh\nexit 0\n")
    utility.chmod(0o755)
    (system / "mkdir").symlink_to(utility)
    path = tmp_path / "path"
    path.mkdir()
    (path / "mkdir").symlink_to(utility if system_tool else "/usr/bin/true")
    monkeypatch.setattr(os, "defpath", str(system))
    monkeypatch.setenv("PATH", str(path))
    runtime.gate.auto_edit = True
    approve = Mock(return_value="n")
    runtime.gate.confirm_command = approve
    command = runtime.registry.get("run_command")
    assert command
    assert command.run({"command": "mkdir reports"}).ok is system_tool
    assert approve.call_count == int(not system_tool)


@pytest.mark.parametrize("mode", ["ask", "decline", "auto", "yolo", "yolofr"])
@pytest.mark.parametrize("source", ["read", "search", "shell"])
def test_local_edit_uses_mode_for_discovered_path(
    runtime: ClientRuntime, mode: str, source: str, host_program: Callable[..., Path]
) -> None:
    host_program("cat")  # Print the actual path from the local notes.
    target = runtime.folder.parent / "another-file.txt"
    target.write_text("old text")
    (runtime.folder / "notes").write_text(f"Edit {target}")
    runtime.gate.yolo = mode in {"yolo", "yolofr"}
    runtime.registry.yolofr = runtime.gate.yolofr = mode == "yolofr"
    runtime.gate.auto_edit = mode == "auto"
    runtime.gate.confirm_path = lambda _: "a"
    runtime.gate.confirm_command = lambda _: "y"
    approve = Mock(return_value=mode != "decline")
    runtime.gate.confirm_edit = None if mode == "auto" else approve
    discovery: Call = {
        "read": ("read_file", {"path": "notes"}),
        "search": ("search_files", {"query": "Edit"}),
        "shell": ("run_command", {"command": "cat notes"}),
    }[source]
    shown = drive(
        runtime,
        discovery,
        ("read_file", {"path": str(target)}),
        ("write_file", {**EDIT[1], "path": str(target)}),
    )
    assert any(
        item.ok and item.op == discovery[0] and str(target) in str(item.text) for item in shown
    )
    assert approve.call_count == int(mode in {"ask", "decline"})
    assert target.read_text() == ("old text" if mode == "decline" else "new text")


def test_cli_edits_second_file_named_in_its_own_output(runtime: ClientRuntime) -> None:
    runtime.gate.yolo = True
    create: Call = ("write_file", {"path": "start.ts", "content": "// start.ts widget.py\nold"})
    read: Call = ("read_file", {"path": "start.ts"})
    edit: Call = ("write_file", {**EDIT[1], "path": "start.ts"})
    drive(runtime, create, read, edit, READ, EDIT)
    assert (runtime.folder / "start.ts").read_text().endswith("new")
    assert (runtime.folder / "widget.py").read_bytes() == b"new\r\nkeep\r\n"


def test_auto_edit_launches_verified_utility(
    runtime: ClientRuntime, monkeypatch: pytest.MonkeyPatch, host_program: Callable[..., Path]
) -> None:
    system = shutil.which("mkdir", path=os.defpath)
    assert system
    host_program("mkdir", system)  # Check which executable the CLI asks the shell to run.
    run = Mock(return_value=Result("done", ok=True))
    monkeypatch.setattr("jarvis.client.gate._run_command", run)
    runtime.gate.auto_edit = True
    command = runtime.registry.get("run_command")
    assert command
    args = {"command": "mkdir reports"}
    assert command.run(args).ok
    assert run.call_args.args[0] == f"{system} reports"
    assert args == {"command": "mkdir reports"}


def test_plan_mode_restricts_dispatch_and_restores_tools(runtime: ClientRuntime) -> None:
    runtime.registry.planning = True
    runtime.refresh()
    assert runtime.registry.get("read_file")
    assert runtime.registry.get("run_command") is None
    assert runtime.registry.get("write_file") is None
    for name in runtime.registry.names():
        op = runtime.registry.get(name)
        assert op
        assert not op.side_effect
    assert not any(name.startswith("preview_") for name in runtime.registry.names())
    assert runtime.registry.get("web_read")
    assert runtime.registry.get("workspace_read")
    assert not runtime.registry.get("workspace_write")
    offered = {s["function"]["name"] for s in runtime.registry.tool_schemas(every=True)}
    assert offered == set(runtime.registry.names())
    load = runtime.registry.get("use_tools")
    assert load
    assert set(load.parameters["properties"]["groups"]["items"]["enum"]) == {
        group.name for group in runtime.registry.groups()
    }
    drive(runtime, READ, EDIT)
    assert isinstance(runtime.model.chat, Mock)
    first_call = runtime.model.chat.call_args_list[0]
    assert "Permissions: Plan" in first_call.args[0][0]["content"]
    assert "final answer" in first_call.args[0][0]["content"]
    assert "assumptions" in first_call.args[0][0]["content"]
    assert not {"write_file", "run_command"} & {
        tool["function"]["name"] for tool in first_call.args[1]
    }
    assert (runtime.folder / "widget.py").read_bytes().startswith(b"old")
    runtime.registry.planning = False
    runtime.refresh()
    drive(runtime, READ, EDIT)
    assert (runtime.folder / "widget.py").read_bytes().startswith(b"new")


@pytest.mark.parametrize("prefix", ["", "true && "])
def test_missing_executable_reports_which_check_started(
    runtime: ClientRuntime, prefix: str, host_program: Callable[..., Path]
) -> None:
    host_program("true")  # Complete a real first stage when present.
    runtime.gate.yolo = True
    drive(runtime, ("run_command", {"mode": "check", "command": prefix + "missing-fixture-tool"}))
    events = map(json.loads, (runtime.folder.parent / "audit.jsonl").read_text().splitlines())
    receipt = next(row for row in events if row["event"] == "tool_outcome")
    assert receipt["started"] is bool(prefix)
    assert receipt["outcome"] == "failed"
    assert receipt["reason"] == "launch_failed"
    assert receipt["authorization"] == "allowed"
    assert runtime.gate.journal.summary() == "run_command failed, exit failed"


def test_live_cli_preview_advances_past_the_speech_limit(runtime: ClientRuntime) -> None:
    lines = [
        f"Row {n:03}: a task with a separate observation and a detailed progress update.\n"
        for n in range(100)
    ]
    lines.insert(95, "For values where x < 10, count down. ")
    previews: list[str] = []

    def reply(
        *_args: object, on_delta: Callable[[Delta], None], **_kwargs: object
    ) -> dict[str, str]:
        for line in lines:
            on_delta(Delta(text=line))
        return {"role": "assistant", "content": "".join(lines)}

    runtime.model.chat = Mock(side_effect=reply)
    runtime.agent.handle("Show all rows", Hooks(preview=previews.append))
    assert "Row 060" in previews[60]
    assert previews[-1].rstrip() == "".join(lines).rstrip()


@pytest.mark.parametrize("tag", ["<tool_call>", "</tool_call>", "<function=read_file>"])
def test_cli_keeps_partial_call_markup_out_of_previews(runtime: ClientRuntime, tag: str) -> None:
    previews: list[str] = []

    def reply(
        *_args: object, on_delta: Callable[[Delta], None], **_kwargs: object
    ) -> dict[str, str]:
        on_delta(Delta(text="Here is an update. "))
        for char in tag:
            on_delta(Delta(text=char))
        return {"role": "assistant", "content": "Here is an update."}

    runtime.model.chat = Mock(side_effect=reply)
    runtime.agent.handle("Show an update", Hooks(preview=previews.append))
    assert previews
    assert all("<" not in value for value in previews)


def test_file_citations_follow_delivered_pages_and_distinguish_names(
    runtime: ClientRuntime,
) -> None:
    nested = runtime.folder / "other"
    nested.mkdir()
    (nested / "widget.py").write_text("third fact\n")
    model = _script(
        ("read_file", {"path": "widget.py", "lines": 1}),
        ("read_file", {"path": "widget.py", "from_line": 2}),
        ("read_file", {"path": "other/widget.py"}),
        ("read_file", {"path": "missing"}),
        final="Three facts [S1] [S2] [S3].",
    )
    runtime.model.chat = model
    sources: list[tuple[str, str]] = []

    def cite(label: str, page: str) -> str:
        sources.append((label, page))
        return f"S{len(sources)}"

    runtime.agent.handle("Compare both files", Hooks(cite=cite))
    assert [page.strip() for _, page in sources] == ["old", "keep", "third fact"]
    assert "widget.py" in sources[0][0]
    assert "line 1" in sources[0][0]
    assert "line 2" in sources[1][0]
    assert "revision" in sources[1][0]
    assert "other/widget.py" in sources[2][0]
    seen = model.call_args.args[0]
    results = [m["content"] for m in seen if m["role"] == "tool"]
    for index, result in enumerate(results[:3], 1):
        assert result.split("</data>")[1].endswith(f"[S{index}]")
    assert "[S" not in results[3]


def test_turn_review_receives_direct_exit_codes_only(runtime: ClientRuntime) -> None:
    runtime.gate.yolo = True
    calls = drive(
        runtime,
        ("run_command", {"command": "true", "mode": "shell"}),
        ("run_command", {"command": "false", "mode": "check"}),
    )
    assert [c.check_exit for c in calls if c.text is not None] == [None, 1]
