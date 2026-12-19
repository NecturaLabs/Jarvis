"""CLI state, terminal sessions, gateway ACP and speech burst boundaries."""

import io
import json
import os
import subprocess
import sys
import termios
import time
from pathlib import Path
from unittest.mock import Mock

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.completion import CompleteEvent
from prompt_toolkit.document import Document
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from jarvis.agent import CallShown, Hooks, Progress
from jarvis.client.acp import GatewayAcpServer
from jarvis.tui import picker
from jarvis.tui.composer import (
    Composer,
    PasteStore,
    SlashAndFileCompleter,
    StatusInfo,
    read_git_branch,
)
from jarvis.tui.console import SYNC_BEGIN, SYNC_END, TuiConsole
from jarvis.tui.diff import render_unified_diff
from jarvis.tui.live import TurnRunner, format_tool_block
from jarvis.tui.modes import PermissionMode, next_mode
from jarvis.tui.sessions import SessionStore, new_session_id
from jarvis.tui.tool_output import activity_label
from jarvis.voice_client import VoiceClientError
from jarvis.voice_client.vad import VadBurstGate, VadParams
from jarvis.voice_client.ws import GatewayWebSocket, build_ws_url
from jarvis_host import paths as host
from jarvis_host.cli import lifecycle
from jarvis_host.cli import main as host_main
from jarvis_host.webchat import __main__ as web_main


def test_migration_previews_then_copies_only_host_state() -> None:
    old = host.legacy_state_dir()
    old.mkdir(parents=True, exist_ok=True)
    target = host.host_state_dir()
    (old / "audit.jsonl").write_text("record")
    (old / "tester-auth.json").write_text("private")
    (old / "link").symlink_to(old / "audit.jsonl")
    preview = host.migrate_paths(dry_run=True)
    assert preview.copied == ("state/audit.jsonl",)
    assert not target.exists()
    assert host.migrate_paths().copied == preview.copied
    assert {p.name for p in target.iterdir()} == {"audit.jsonl"}
    assert (target / "audit.jsonl").read_text() == "record"
    (target / "audit.jsonl").write_text("new")
    assert not host.migrate_paths().copied
    assert (target / "audit.jsonl").read_text() == "new"
    assert (old / "audit.jsonl").read_text() == "record"


def test_terminal_resume_is_folder_specific(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    sid = new_session_id()
    store.save_meta(sid, cwd=tmp_path, preview="hello", turns=1)
    session = store.latest(cwd=tmp_path)
    assert session
    assert session.session_id == sid
    assert session.preview == "hello"
    assert store.list_sessions(cwd=tmp_path.parent) == []
    assert store.latest(cwd=tmp_path.parent) == session
    with pytest.raises(ValueError, match="Invalid session"):
        store.conversation_path("../escape")
    assert next_mode(PermissionMode.ASK) is PermissionMode.AUTO_EDIT
    assert next_mode(PermissionMode.AUTO_EDIT) is PermissionMode.PLAN
    assert next_mode(PermissionMode.PLAN) is PermissionMode.YOLO
    assert next_mode(PermissionMode.YOLO) is PermissionMode.YOLOFR
    assert next_mode(PermissionMode.YOLOFR) is PermissionMode.ASK


def test_silence_stays_local_until_a_burst_then_hangover_ends_it() -> None:
    gate = VadBurstGate(VadParams(pre_roll_s=0.064, hangover_s=0.064))
    assert gate.feed(b"old", 0) == []
    assert gate.feed(b"recent", 0) == []
    assert gate.feed(b"speech", 1) == [
        ("burst_start", b""),
        ("audio", b"recent"),
        ("audio", b"speech"),
    ]
    assert gate.feed(b"pause", 0) == [("audio", b"pause")]
    assert gate.feed(b"end", 0) == [("audio", b"end"), ("burst_end", b"")]
    assert not gate.active
    assert gate.feed(b"quiet", 0) == []


def test_gateway_acp_replies_on_stdio_and_rejects_unsigned_sessions(tmp_path: Path) -> None:
    requests = [("initialize", {}), ("session/new", {"cwd": str(tmp_path)}), ("unknown", {})]
    source = io.StringIO(
        "bad json\n"
        + "".join(
            json.dumps({"jsonrpc": "2.0", "id": i, "method": name, "params": params}) + "\n"
            for i, (name, params) in enumerate(requests)
        )
    )
    out = io.StringIO()
    assert GatewayAcpServer(stdin=source, stdout=out, state_dir=tmp_path).serve_forever() == 0
    bad, hello, denied, unknown = map(json.loads, out.getvalue().splitlines())
    assert bad["error"]["code"] == -32700
    assert hello["result"]["agentInfo"]["name"] == "jarvis"
    assert denied["id"] == 1
    assert denied["error"]["code"] == -32000
    assert unknown["error"]["code"] == -32601


def test_resume_rejects_patterns_and_ignores_bad_metadata(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    store.save_meta("12345678", cwd=tmp_path, preview="valid", turns=2)
    assert store.resolve("*") is None
    assert store.resolve("/absolute") is None
    (tmp_path / "abcdefab.json").write_text('{"turns":"broken"}', encoding="utf-8")
    assert [s.session_id for s in store.list_sessions()] == ["12345678"]
    assert store.resolve("1234") == store.latest()


def test_composer_completion_paste_and_git_branch(tmp_path: Path) -> None:
    git = tmp_path / ".git"
    git.mkdir()
    (git / "HEAD").write_text("ref: refs/heads/topic\n", encoding="utf-8")
    assert read_git_branch(tmp_path) == "topic"
    (tmp_path / ".gitignore").write_text("# exclude generated files\n*.log\n", encoding="utf-8")
    folder = tmp_path / "docs"
    folder.mkdir()
    (folder / "notes.md").touch()
    (folder / "notes.log").touch()
    (tmp_path / "notes-link").symlink_to(folder)
    completer = SlashAndFileCompleter(tmp_path)

    def complete(line: str) -> list[str]:
        return [c.text for c in completer.get_completions(Document(line), CompleteEvent())]

    assert complete("read @notes") == ["@docs/notes.md"]
    assert complete("read @DOCS") == ["@docs/notes.md"]
    assert complete("user@notes") == []
    assert complete("/res") == ["/resume"]
    paste = PasteStore()
    original = "first\nsecond\n" * 6
    tag = paste.collapse(original)
    assert tag == "[Pasted text #1 +12 lines]"
    assert paste.expand("read " + tag) == "read " + original
    paste.clear()
    assert paste.expand(tag) == tag


def test_tool_output_is_bounded_and_control_free() -> None:
    call = CallShown("write_file", {"path": "notes.md"}, "id", text="done")
    block = format_tool_block(
        call, expanded=True, diff_before="old\n", diff_after="\x1b[2Knew\n"
    ).plain
    assert "-old" in block
    assert "+new" in block
    assert "\x1b" not in block
    long = CallShown(
        "run_command", {"command": "echo example"}, "shell", text="line\n" * 50 + "last"
    )
    assert "last" not in format_tool_block(long).plain
    assert "last" in format_tool_block(long, expanded=True).plain


def test_host_migration_cli_reports_config_and_cache(capsys: pytest.CaptureFixture[str]) -> None:
    for folder in (host.legacy_config_dir(), host.legacy_cache_dir()):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "sample").write_text("source", encoding="utf-8")
    assert host_main(["--agent", "migrate-paths", "--dry-run"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["dry_run"] is True
    assert preview["copied"] == ["config/sample", "cache/sample"]
    assert not (host.host_cache_dir() / "sample").exists()
    assert host_main(["--agent", "migrate-paths"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["copied"] == preview["copied"]
    for key in ("host_config_dir", "host_cache_dir"):
        path = Path(result[key])
        assert path == (
            host.host_config_dir() if key == "host_config_dir" else host.host_cache_dir()
        )
        assert (path / "sample").read_text(encoding="utf-8") == "source"


@pytest.mark.parametrize(
    ("keys", "value"),
    [("\x1b[B\r", "no"), ("\x1b[A\r", "no"), ("y\r", "yes"), ("y\x03", None), ("\x03", None)],
)
def test_keyboard_picker_stays_inline(
    keys: str, value: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = io.StringIO()
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    console = TuiConsole(file=output, force_terminal=True)
    with create_pipe_input() as pipe:
        monkeypatch.setattr(picker, "create_input", lambda: pipe)
        pipe.send_text(keys)
        picked = picker.pick_one(
            "Trust?",
            [picker.Choice("yes", "Yes", "folder", "y"), picker.Choice("no", "No")],
            subtitle="Choose",
            console=console,
        )
    assert picked == value
    assert "Trust?" in output.getvalue()
    assert "\x1b[?1049h" not in output.getvalue()
    assert SYNC_BEGIN in output.getvalue()
    assert output.getvalue().endswith(SYNC_END)


def test_keyboard_composer_multiline_dictation_and_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TERM", "xterm")
    status = StatusInfo(
        "project", branch="dev", context_pct=25, spotify_linked=True, voice_state="listening"
    )
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        composer = Composer(
            tmp_path,
            status,
            on_cycle_mode=lambda: next_mode(status.mode),
            on_ptt_toggle=lambda: "spoken",
        )
        pipe.send_text("one\\\rtwo\x1b\rthree\x1b[Z\x07\r")
        assert composer.prompt() == "one\ntwo\nthree spoken"
        assert status.mode == PermissionMode.AUTO_EDIT
        text = "".join(part[1] for part in status.toolbar_text())
        for visible in (
            "project (dev)",
            "CTX:25%",
            "Spotify",
            "MIC:listening",
            "Auto-accept edits",
        ):
            assert visible in text
        status.ptt_recording = True
        assert "REC" in "".join(part[1] for part in status.toolbar_text())
        pasted = "paste\n" * 12
        pipe.send_text("discard\x03\x1b[200~" + pasted + "\x1b[201~\r")
        assert composer.prompt() == pasted
        pipe.send_text("\x03\x03")
        assert composer.prompt() is None


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (
            ["allow", "user@example.com", "--owner"],
            ["--allow-google", "user@example.com", "--owner"],
        ),
        (["allow", "123"], ["--allow", "123"]),
        (["revoke", "123"], ["--revoke", "123"]),
        (["revoke", "user@example.com"], ["--revoke-google", "user@example.com"]),
        (["tier", "T2", "123"], ["--tier", "T2", "123"]),
        (["usage"], ["--usage"]),
        (["reset-usage", "123"], ["--reset-usage", "123"]),
        (["reset-usage", "--all"], ["--reset-all-usage"]),
        (
            ["serve", "--local", "--port", "9050"],
            ["--port", "9050", "--slots", "1", "--command-seconds", "300", "--local"],
        ),
    ],
)
def test_webchat_subcommands_keep_the_state_directory(
    argv: list[str], expected: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[str] = []
    previous = sys.argv
    monkeypatch.setattr(web_main, "main", lambda: captured.extend(sys.argv[1:]))
    directory = ["--state-dir", str(tmp_path)]
    assert host_main(["webchat", *argv, *directory]) == 0
    assert captured == directory + expected
    assert sys.argv is previous


def test_voice_streams_require_private_transport() -> None:
    assert build_ws_url("https://example.com/base/", "listen") == "wss://example.com/base/listen"
    with pytest.raises(VoiceClientError, match="https"):
        build_ws_url("http://example.com", "listen")
    for url in ("ws://example.com", "ftp://localhost"):
        with pytest.raises(VoiceClientError):
            GatewayWebSocket(url, "")


def test_live_turn_reports_context_and_diff(tmp_path: Path) -> None:
    target = tmp_path / "note.txt"
    target.write_text("before\n")
    output = io.StringIO()
    context: list[int] = []
    runner = TurnRunner(
        TuiConsole(file=output), tmp_path, expanded_tools=True, on_context_pct=context.append
    )
    agent = Mock()

    def edit(text: str, hooks: Hooks) -> str:
        assert text == "edit"
        assert hooks.progress
        assert hooks.call_shown
        assert hooks.context
        assert hooks.thought
        assert hooks.preview
        for phase in ("thinking", "write_file", "reply"):
            hooks.progress(Progress(phase, 10, 2))
        hooks.thought("thinking")
        hooks.preview("preview")
        hooks.context({"used": 1, "window": 4})
        args = {"path": target.name}
        hooks.call_shown(CallShown("write_file", args, "digest"))
        target.write_text("after\n")
        hooks.call_shown(CallShown("write_file", args, "digest", "done"))
        return "success"

    agent.handle.side_effect = edit
    result = runner.run(agent, "edit")
    assert result.reply == "success", result.error
    assert result.context_pct == 25
    assert context == [25]
    assert "before" in output.getvalue()
    assert "after" in output.getvalue()
    agent.handle.side_effect = RuntimeError("connection lost")
    assert runner.run(agent, "again").error == "connection lost"
    assert "Error: connection lost" in output.getvalue()


def test_live_terminal_queues_text_and_cancels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    master, slave = os.openpty()
    output = io.StringIO()
    monkeypatch.setenv("TERM", "xterm")
    agent = Mock()
    runner = TurnRunner(TuiConsole(file=output, force_terminal=True), tmp_path)
    with os.fdopen(master, "wb", buffering=0) as keys, os.fdopen(slave) as terminal:
        monkeypatch.setattr(sys, "stdin", terminal)
        before = termios.tcgetattr(slave)

        def handle(_text: str, hooks: Hooks) -> str:
            deadline = time.monotonic() + 2
            while termios.tcgetattr(slave) == before and time.monotonic() < deadline:
                time.sleep(0.005)
            assert hooks.progress
            assert hooks.preview
            assert not hooks.cancelled()
            hooks.progress(Progress("reply", 15, 1.5))
            hooks.preview("preview text")
            keys.write(b"next\x0f\x1b")
            while not hooks.cancelled() and time.monotonic() < deadline:
                time.sleep(0.005)
            return ""

        agent.handle.side_effect = handle
        result = runner.run(agent, "work")
        assert termios.tcgetattr(slave) == before
        assert result.cancelled, result.error
        assert runner.expanded_tools
        assert result.queued_input == "next"
        assert "Cancelled" in output.getvalue()


def test_host_load_bar_releases_journal_and_log_readers(monkeypatch: pytest.MonkeyPatch) -> None:
    readers = [Mock(), Mock()]
    for reader in readers:
        reader.stdout = io.StringIO("loading\n")
        reader.poll.return_value = 0
    readers[1].wait.side_effect = [subprocess.TimeoutExpired("tail", 2), 0]
    launch = Mock(side_effect=readers)
    monkeypatch.setattr(subprocess, "Popen", launch)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    with lifecycle.load_bar(lifecycle.modes.current()):
        assert [call.args[0][0] for call in launch.call_args_list] == ["journalctl", "tail"]
    for reader in readers:
        assert reader.stdout.closed
        reader.terminate.assert_called_once()
    readers[0].kill.assert_not_called()
    readers[1].kill.assert_called_once()


def test_idle_composer_yields_when_voice_arrives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TERM", "xterm")
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        composer = Composer(tmp_path, StatusInfo("voice"), on_cycle_mode=lambda: PermissionMode.ASK)
        composer.voice_pending = lambda: True
        assert composer.prompt() == ""  # ruff: ignore[compare-to-empty-string] - None means EOF
        pipe.send_text("finish typing\r")
        assert composer.prompt(prefill="please ") == "please finish typing"


def test_compact_tools_and_diff_limits() -> None:
    for operation, title in [
        ("read_file", "Read"),
        ("list_dir", "List"),
        ("search_files", "Search"),
        ("spotify_pause", "Spotify"),
        ("artifact_create", "Artifact"),
        ("workspace_list", "Workspace"),
        ("web_read", "Web"),
        ("other", "other"),
    ]:
        call = CallShown(operation, {"query": "term", "url": "url", "path": "file"}, "id")
        assert title in format_tool_block(call).plain
    assert "no line changes" in render_unified_diff("file", "same", "same").plain
    before = "first\nsecond\nthird"
    after = "first\nchanged\nthird"
    assert "more diff lines" in render_unified_diff("file", before, after, max_lines=3).plain
    assert "first" in render_unified_diff("file", before, after).plain
    assert [m.style for m in PermissionMode] == [
        "jarvis.badge.ask",
        "jarvis.badge.ask",
        "jarvis.badge.edit",
        "jarvis.badge.ask",
        "jarvis.badge.yolo",
        "jarvis.badge.yolo",
    ]
    assert PermissionMode.YOLO.label == "YOLO"
    assert PermissionMode.YOLOFR.label == "YOLOFR"


def test_composer_rules_and_footer_respect_terminal_width() -> None:
    status = StatusInfo("work", branch="main", model="demo-model", effort="high", context_pct=23)
    wide = "".join(part[1] for part in status.toolbar_text(90))
    assert "work" in wide
    assert "main" in wide
    assert "high" in wide
    assert "23%" in wide
    assert "Ask" in wide
    assert len(wide) <= 90
    status.ptt_recording = True
    status.cwd = "long-name" * 20
    narrow = "".join(part[1] for part in status.toolbar_text(32))
    assert "REC" in narrow
    assert len(narrow) <= 32
    status.ptt_recording = False
    status.ctrl_c_hint = True
    assert "exit" in "".join(part[1] for part in status.toolbar_text(28))


def test_read_tool_is_summarized_until_expanded() -> None:
    read = CallShown("read_file", {"path": "notes.md"}, "read", text="one\ntwo\nthree\n")
    compact = format_tool_block(read).plain
    assert "Read (notes.md)" in compact
    assert "└" in compact
    assert "3 lines" in compact
    assert "two" not in compact
    assert "two" in format_tool_block(read, expanded=True).plain


def test_approval_fallback_shows_literal_command() -> None:
    output = io.StringIO()
    command = "printf '[bold]literal[/bold]'"
    answer = picker.pick_one(
        "Run command?",
        [picker.Choice("n", "Deny")],
        subtitle=command,
        console=TuiConsole(file=output, force_terminal=False),
        prompt_fn=lambda _: "",
    )
    assert command in output.getvalue()
    assert answer == "n"


def test_permission_hint_yields_to_live_indicators() -> None:
    status = StatusInfo("project", mode=PermissionMode.YOLO, context_pct=50)
    wide = status.toolbar_text(80)
    assert ("class:toolbar.rec", "YOLO") in wide
    assert ("nodim", "SHIFT+TAB") in wide
    status.ptt_recording = True
    narrow = "".join(part[1] for part in status.toolbar_text(32))
    assert "SHIFT+TAB" not in narrow
    assert "REC" in narrow
    assert "YOLO" in narrow
    for columns in range(2, 121):
        line = "".join(part[1] for part in status.toolbar_text(columns))
        assert len(line) <= columns


def test_activity_label_does_not_echo_command_arguments() -> None:
    assert activity_label(CallShown("read_file", {"path": "notes"}, "digest")) == "Reading file"
    call = CallShown("run_command", {"command": "echo private"}, "digest")
    assert activity_label(call) == "Running command"


def test_wide_footer_explains_active_mode() -> None:
    for mode in PermissionMode:
        status = StatusInfo("project", mode=mode, context_pct=20)
        line = "".join(part[1] for part in status.session_line(124))
        assert mode.description in line
        assert "CTX 20%" in line


def test_mode_explanation_preserves_test_and_context_readings() -> None:
    status = StatusInfo("work", mode=PermissionMode.PLAN, context_pct=45, tests="222 passed")
    line = "".join(part[1] for part in status.session_line(65))
    assert "CTX 45%" in line
    assert "Local 222 passed" in line


def test_mode_hints_explain_approval_and_repeats() -> None:
    assert "edits and most commands" in PermissionMode.ASK.description
    assert "asks" in PermissionMode.AUTO_EDIT.description.lower()
    assert "no edits or commands" in PermissionMode.PLAN.description.lower()
    assert "skips repeats" in PermissionMode.YOLO.description
    assert "allows repeats" in PermissionMode.YOLOFR.description
    assert "websites" in PermissionMode.YOLOFR.help_text
