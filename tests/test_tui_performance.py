"""Check when the terminal performs expensive work, without timing the test machine."""

from __future__ import annotations

import argparse
import io
import subprocess
import sys
import threading
import time
from typing import TYPE_CHECKING
from unittest.mock import Mock, patch

import httpx
import pytest
from prompt_toolkit.application import Application, create_app_session
from prompt_toolkit.completion import CompleteEvent
from prompt_toolkit.data_structures import Size
from prompt_toolkit.document import Document
from prompt_toolkit.formatted_text import fragment_list_to_text, to_formatted_text
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.output import DummyOutput
from rich import syntax
from rich.text import Text

from jarvis.agent import CallShown
from jarvis.cli.commands import cmd_status
from jarvis.client import creds
from jarvis.client.cli import CliContext
from jarvis.tui import activity, app, composer, tool_output, viewport
from jarvis.tui.console import TuiConsole, sanitize_terminal
from jarvis.tui.footer import StatusInfo
from jarvis.tui.frames import FrameOutput, terminal
from jarvis.tui.live import TurnRunner
from jarvis.tui.picker import Choice, Menu
from jarvis.tui.transcript import preview_lines

if TYPE_CHECKING:
    from pathlib import Path

    from prompt_toolkit.key_binding.key_processor import KeyProcessor

    from jarvis.agent import Hooks


@pytest.mark.parametrize(
    ("action", "unused"),
    [
        ("from jarvis.cli import main; main(['--agent', '--help'])", "jarvis.cli.commands"),
        ("from jarvis.cli import main; main(['--agent', 'server'])", "prompt_toolkit"),
        ("import jarvis.cli.commands, jarvis.tui.app", "numpy"),
        ("import jarvis.cli.commands, jarvis.tui.app", "onnxruntime"),
    ],
)
def test_text_startup_avoids_unused_imports(action: str, unused: str) -> None:
    script = f"import sys; {action}; assert {unused!r} not in sys.modules"
    subprocess.run([sys.executable, "-c", script], check=True, capture_output=True)


def test_startup_probes_overlap_and_populate_the_first_frame(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = Mock(folder=tmp_path)
    started = threading.Event()
    finish = threading.Event()

    def spotify() -> Mock:
        started.set()
        assert finish.wait(2)
        return Mock(configured=True, linked=True)

    def probe() -> Mock:
        try:
            assert started.wait(2)
        finally:
            finish.set()
        result = Mock()
        result.name = "sample"
        return result

    runtime.spotify.status.side_effect = spotify
    runtime.model.probe.side_effect = probe
    monkeypatch.setattr(app.trust, "is_trusted", lambda *_, **__: True)
    monkeypatch.setattr(app, "build_tester_runtime", lambda *_, **__: runtime)
    stream = io.StringIO()
    options = app.TuiOptions(
        folder=tmp_path,
        console=TuiConsole(file=stream),
        prompt_fn=Mock(side_effect=["/config", "/exit"]),
        no_voice=True,
    )
    assert app.run_tui(options) == 0
    assert "Model  sample" in stream.getvalue()
    assert "Spotify  linked" in stream.getvalue()


def test_worker_wakes_display_without_a_timer_tick(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    output = DummyOutput()
    monkeypatch.setattr(activity, "create_output", lambda **_: output)
    runner = TurnRunner(TuiConsole(file=io.StringIO(), force_terminal=True), tmp_path)
    rendered = threading.Event()
    original = Application.invalidate
    notifications = []
    notified = threading.Event()

    def invalidate(current: Application[None]) -> None:
        if threading.current_thread() is not threading.main_thread():
            notifications.append(current)
            if len(notifications) == 2:
                notified.set()
        original(current)

    def draw(_text: str) -> None:
        # Keep the first frame open until the worker signals both changes.
        # Otherwise the turn can finish before the second redraw is needed.
        if not rendered.is_set():
            rendered.set()
            assert notified.wait(2)

    monkeypatch.setattr(output, "write", draw)
    monkeypatch.setattr(Application, "invalidate", invalidate)
    agent = Mock()

    def work(_prompt: str, hooks: Hooks) -> str:
        assert rendered.wait(2)
        assert hooks.preview
        hooks.preview("one")
        hooks.preview("one more")
        return "one more"

    agent.handle.side_effect = work
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        assert runner.run(agent, "test").reply == "one more"
    assert len(notifications) == 2


def test_tool_detail_and_scrollback_share_redaction(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    original = tool_output.redact
    body = "result\x1b[2J" * 200
    redact = Mock(wraps=original)
    monkeypatch.setattr(tool_output, "redact", redact)
    status = StatusInfo("project")
    output = io.StringIO()
    runner = TurnRunner(TuiConsole(file=output), tmp_path, status=status)
    agent = Mock()

    def work(_prompt: str, hooks: Hooks) -> str:
        assert hooks.call_shown
        hooks.call_shown(CallShown("read_file", {"path": "sample"}, "id", body))
        return "done"

    agent.handle.side_effect = work
    runner.run(agent, "test")
    assert "Read 1 line" in output.getvalue()
    assert "resultresult" in status.steps[0].plain
    assert sum(call.args == (body,) for call in redact.call_args_list) == 1


def test_terminal_filter_preserves_only_tabs_newlines_and_printable_text() -> None:
    for text in ("".join(map(chr, range(128))), "wide 界\u202e\u00a0\t\n\r\x07"):
        expected = "".join(c for c in text if c.isprintable() or c in "\t\n")
        assert sanitize_terminal(text) == expected
    assert sanitize_terminal("plain\x1b[2J\x1b[31mred\x1b[m") == "plainred"


def test_approval_wraps_again_only_when_content_or_width_changes() -> None:
    menu = Menu("Approve", "multiline\nrequest", [Choice("n", "No")], 0, TuiConsole())
    with patch.object(Text, "wrap", autospec=True, side_effect=Text.wrap) as wrap:
        menu.render(80, 20)
        menu.render(80, 10)
        assert [call.args[0].plain for call in wrap.call_args_list] == [
            "Approve",
            "multiline",
            "request",
        ]
        menu.render(40, 10)
        assert wrap.call_count == 6
        menu.subtitle = "Changed"
        assert "Changed" in str(menu.render(40, 10))


def test_empty_project_is_cached_and_refreshes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    scan = Mock(side_effect=[[], ["new"]])
    monkeypatch.setattr(composer, "list_project_files", scan)
    now = Mock(return_value=0.0)
    monkeypatch.setattr(composer, "time", Mock(monotonic=now))
    files = composer.SlashAndFileCompleter(tmp_path)
    for draft in ("@", "@n"):
        assert not list(files.get_completions(Document(draft), CompleteEvent()))
    assert scan.call_count == 1
    now.return_value = composer.FILE_CACHE_S + 1
    assert [item.text for item in files.get_completions(Document("@n"), CompleteEvent())] == [
        "@new"
    ]


def test_plain_preview_skips_language_highlighting(monkeypatch: pytest.MonkeyPatch) -> None:
    lexer = Mock(wraps=syntax.get_lexer_by_name)
    monkeypatch.setattr("rich.syntax.get_lexer_by_name", lexer)
    assert preview_lines("```python\nx = 1\n```", 80, "") == ["● x = 1"]
    assert [call.args[0] for call in lexer.call_args_list] == ["text"]


def test_redraw_groups_adjacent_ansi_characters(monkeypatch: pytest.MonkeyPatch) -> None:
    output = FrameOutput(io.StringIO(), lambda: Size(rows=20, columns=60), term="xterm")
    output.opening = "\x1b[1mBold text\x1b[m\n\x1b]8;;https://example.org\x1b\\link\x1b]8;;\x1b\\\n"
    monkeypatch.setattr(viewport, "get_app", lambda: Mock(output=output))
    rows = viewport.InlineRows([])
    body = rows.opening.children[-1]
    assert isinstance(body, viewport.Window)
    first = body.content
    assert isinstance(first, FormattedTextControl)
    text = to_formatted_text(first.text)
    assert ("bold", "Bold text") in text
    assert fragment_list_to_text(text) == "\nBold text\nlink"
    output.opening = "Updated\n"
    assert fragment_list_to_text(to_formatted_text(first.text)).endswith("Updated")


def test_local_escape_dismisses_suggestions_without_a_chord_delay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SSH_TTY", raising=False)
    monkeypatch.setenv("TERM", "xterm")
    status = StatusInfo("test")
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        editor = composer.Composer(tmp_path, status, on_cycle_mode=lambda: status.mode)
        terminal = editor.viewport.session.app
        original = terminal.timeoutlen
        waits = []

        def record(keys: KeyProcessor) -> None:
            if keys.key_buffer and keys.key_buffer[0].key == Keys.Escape:
                waits.append(terminal.timeoutlen)

        terminal.key_processor.after_key_press += record
        pipe.send_text("/he\x1b\rnext\r")
        assert editor.prompt() == "/he\nnext"
        assert terminal.ttimeoutlen <= 0.1
        assert waits
        assert waits[0] is not None
        assert waits[0] <= 0.1
        assert terminal.timeoutlen == original


def test_status_probes_share_one_refresh(tmp_path: Path) -> None:
    rendezvous = threading.Barrier(2, timeout=2)
    refreshes = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/device/token":
            refreshes.append(request.url.path)
            return httpx.Response(200, json={"access_token": "fresh", "refresh_token": "rotated"})
        if request.headers["Authorization"] == "Bearer initial":
            rendezvous.wait()
            return httpx.Response(401)
        assert request.headers["Authorization"] == "Bearer fresh"
        if request.url.path == "/gateway/v1/models":
            return httpx.Response(200, json={"data": [{"id": "sample"}]})
        assert request.url.path == "/gateway/v1/spotify/status"
        return httpx.Response(200, json={"configured": True, "linked": True})

    creds.save(
        creds.Credentials("https://example.org", "initial", "renew", time.time() + 3600),
        state_dir=tmp_path,
    )
    context = CliContext(state_dir=tmp_path, transport=httpx.MockTransport(handle))
    args = argparse.Namespace()
    assert cmd_status(args, ctx=context) == 0
    assert args.status_answer["spotify_linked"] is True
    assert args.status_answer["model"] == "sample"
    assert len(refreshes) == 1
    saved = creds.load(state_dir=tmp_path)
    assert saved is not None
    assert saved.refresh_token == "rotated"


@pytest.mark.parametrize("closing", [True, False])
def test_worker_redraw_only_ignores_a_retired_loop(
    monkeypatch: pytest.MonkeyPatch, *, closing: bool
) -> None:
    """A turn can finish while prompt_toolkit schedules its last worker redraw."""
    display = activity.Activity(lambda: ("", "", "", ""), lambda _: None)
    monkeypatch.setattr(activity, "create_output", lambda **_: DummyOutput())

    def invalidate(current: Application[None]) -> None:
        if closing:
            current.loop = None
        raise RuntimeError("no running event loop")

    def run(current: Application[None]) -> None:
        current.loop = Mock(is_closed=lambda: False)
        if closing:
            display.invalidate()
        else:
            with pytest.raises(RuntimeError, match="no running event loop"):
                display.invalidate()

    monkeypatch.setattr(Application, "run", run)
    monkeypatch.setattr(Application, "invalidate", invalidate)
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        display.display(io.StringIO(), lambda: False)


def test_native_windows_matches_editor_margin_and_avoids_raw_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("WT_SESSION", raising=False)
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("TERM", raising=False)
    stream = io.StringIO()
    console = TuiConsole(file=stream, force_terminal=True)
    console.rich.width = 12
    console.print(Text("123456789012"))
    assert stream.getvalue() == "12345678901\n2\n"


def test_windows_terminal_uses_one_margin_for_history_and_live_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WT_SESSION", "fixture")
    monkeypatch.setenv("TERM", "xterm-256color")
    stream = io.StringIO()
    console = TuiConsole(file=stream, force_terminal=True)
    size = Size(rows=20, columns=24)
    frames = FrameOutput(stream, lambda: size, term="xterm-256color")
    console.frames = frames
    frames.start_chat(StatusInfo("project"))
    assert frames.get_size().columns == console.content_width == 23
    console.print(Text("界" * 12))
    assert frames.transcript == ["界" * 11 + "\n", "界\n"]
    size = Size(rows=20, columns=17)
    frames.show_history(10)
    assert frames.wrap_width == console.content_width == 16
    size = Size(rows=20, columns=1)
    assert frames.get_size().columns == console.content_width == 1


def test_kitty_preserves_full_width_and_sync_with_inherited_windows_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WT_SESSION", "fixture")
    monkeypatch.setenv("TERM", "xterm-kitty")
    monkeypatch.delenv("NO_COLOR", raising=False)
    stream = io.StringIO()
    console = TuiConsole(file=stream, force_terminal=True)
    console.rich.width = 12
    console.print(Text("123456789012"))
    assert stream.getvalue() == "\x1b[?2026h123456789012\n\x1b[?2026l"


def test_windows_tool_markers_leave_room_for_duration_and_indent_results() -> None:
    call = CallShown("read_file", {"path": "界" * 30}, "id", "hello", seconds=1.5)
    rows = tool_output.format_tool_block(call, width=27, windows=True).plain.splitlines()
    assert rows[0].startswith("OK Read (")
    assert rows[0].endswith(")  1.5s")
    assert Text(rows[0]).cell_len <= 27
    assert rows[1] == "  - Read 1 line"
    assert tool_output.format_tool_block(call).plain.startswith("✓ Read (")


def test_native_windows_sends_long_replies_through_rich_in_batches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stream = io.StringIO()
    console = TuiConsole(file=stream, force_terminal=True)
    session = Mock()
    session.app.output.get_size.return_value = Size(rows=20, columns=70)
    view = viewport.PromptViewport(session, StatusInfo("test"), console)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("rich.console.WINDOWS", True)
    monkeypatch.delenv("TERM", raising=False)
    with patch.object(stream, "write", wraps=stream.write) as writes:
        view.show_reply(Text("line of output\n" * 3000 + "done"))
    assert stream.getvalue() == "line of output\n" * 3000 + "done\n\n"
    assert max(len(call.args[0]) for call in writes.call_args_list) < 32768


def test_native_vt_chat_uses_windows_console_for_scroll_and_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    native = Mock(spec=DummyOutput)
    native.get_size.return_value = Size(rows=20, columns=79)
    native.vt100_output = Mock()
    stream = Mock(spec=io.StringIO)
    stream.isatty.return_value = True
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setenv("TERM", "xterm")
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=native):
        monkeypatch.setattr(sys, "platform", "win32")
        with terminal(stream) as output:
            assert isinstance(output, FrameOutput)
            output.start_chat(StatusInfo("project"))
            assert output.get_size().columns == 79
            output.write_raw("check")
            output.flush()
            native.write_raw.assert_called_with("check")
            native.flush.assert_called()
