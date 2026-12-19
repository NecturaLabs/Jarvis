"""Exercise input, delayed panels and conversational output together."""

from __future__ import annotations

import io
import logging
import re
import threading
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest
from prompt_toolkit.application import create_app_session, get_app
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.data_structures import Size
from prompt_toolkit.formatted_text import fragment_list_to_text
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.input.typeahead import store_typeahead
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.key_binding.key_processor import KeyPress
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.utils import get_cwidth
from rich.text import Text

from jarvis import calc, config
from jarvis.agent import CallShown, Progress
from jarvis.client.client import GatewayError
from jarvis.client.gate import CommandGate, file_operations, run_local_command, shell_operation
from jarvis.tui import activity, picker
from jarvis.tui.composer import Composer
from jarvis.tui.console import TuiConsole
from jarvis.tui.followups import FollowUps
from jarvis.tui.footer import StatusInfo
from jarvis.tui.frames import FrameOutput
from jarvis.tui.live import TurnRunner, format_tool_block
from jarvis.tui.modes import PermissionMode
from jarvis.tui.settings import Settings
from jarvis.tui.slash import handle_slash
from jarvis.tui.tool_output import ToolGroup
from jarvis.tui.transcript import duration, preview_lines, rate_label, reply_turn, user_turn

if TYPE_CHECKING:
    from pathlib import Path

    from prompt_toolkit.application import Application
    from prompt_toolkit.formatted_text import FormattedText

    from jarvis.agent import Hooks


def test_slash_stays_open_through_exact_match_and_backspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TERM", "xterm")
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        editor = Composer(tmp_path, StatusInfo("project"), on_cycle_mode=lambda: PermissionMode.ASK)
        app = editor.viewport.session.app
        seen: dict[str, str] = {}
        sequence = iter(["/usage", "\x7f", "\x7f", "\r"])

        def check(current: Application[str]) -> None:
            if current.is_done or current.current_buffer.text in seen:
                return
            screen = current.renderer.last_rendered_screen
            assert screen
            seen[current.current_buffer.text] = "\n".join(
                "".join(screen.data_buffer[y][x].char for x in range(80)).strip()
                for y in range(screen.height - 4)
            )
            pipe.send_text(next(sequence))

        app.after_render += check
        answer = editor.prompt()
    assert answer == "/usage"
    for prefix in ("/usage", "/usag", "/usa"):
        assert "/usage" in seen[prefix]
        assert not seen[prefix].split("\n")[-1]


def test_mode_hint_and_widths() -> None:
    status = StatusInfo("work", title="資料" * 80, ci="failing", context_pct=28)
    for mode in PermissionMode:
        status.mode = mode
        for width in range(14, 162):
            text = fragment_list_to_text(status.session_line(width))
            assert get_cwidth(text) < width
            if width >= 60:
                assert ("SHIFT+TAB" in text) == (mode is not PermissionMode.READ_ONLY)
                assert mode.label in text
                assert "CI failing" in text


def test_usage_starts_after_keys_are_active_and_never_blocks_navigation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = Mock()
    ctx.status = StatusInfo("project")
    ctx.console = TuiConsole(file=io.StringIO(), force_terminal=True)
    ctx.prompt_fn = None
    started = threading.Event()
    release = threading.Event()
    opened = []

    def slow(_session: object) -> dict[str, object]:
        started.set()
        release.wait(1.5)
        return {"tier": "T1"}

    monkeypatch.setattr("jarvis.tui.slash.get_usage", slow)
    original = Settings.render
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):

        def render(panel: Settings, width: int, height: int) -> FormattedText:
            view = original(panel, width, height)
            if panel.tab not in opened:
                opened.append(panel.tab)
                if panel.tab == "Usage":
                    assert started.wait(0.5)
                    pipe.send_text("\x1b[D")
                else:
                    pipe.send_text("\x03")
            return view

        monkeypatch.setattr(Settings, "render", render)
        try:
            assert handle_slash("/usage", ctx)
            assert started.is_set()
            assert not release.is_set()
        finally:
            release.set()
    assert opened == ["Usage", "Config"]
    assert "Loading" in fragment_list_to_text(
        Settings(StatusInfo("x"), tab="Usage", loading=True).render(72, 16)
    )


def test_distinct_roles_time_rate_and_compact_reply(tmp_path: Path) -> None:
    stream = io.StringIO()
    con = TuiConsole(file=stream, force_terminal=False)
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        editor = Composer(
            tmp_path, StatusInfo("project"), on_cycle_mode=lambda: PermissionMode.ASK, console=con
        )
        editor.viewport.commit_input("Review the parser")
        runner = TurnRunner(con, tmp_path)
        runner.publish_reply = editor.viewport.show_reply
        agent = Mock()

        def answer(_prompt: str, hooks: Hooks) -> str:
            assert hooks.progress
            hooks.progress(Progress("reply", 35, 2.0))
            return "# Summary\n\n**Fixed** the parser.\n\n```python\nx = 42\n```\n\n[Details](https://example.org/guide)"

        agent.handle.side_effect = answer
        runner.run(agent, "Review the parser")
    report = stream.getvalue()
    assert re.search(r"\u276f Review the parser", report)
    assert r"● Summary" in report
    assert report.index("Details") < report.index("Done in ") < report.index("~17.5 TPS")
    assert "https://example.org/guide" in report
    assert "x = 42" in report
    assert "\n\n\n" not in report
    assert "━" not in report


def test_compact_research_does_not_dump_results_or_hide_errors() -> None:
    body = (
        "Results for 'parsing':\n1. Guide\n   https://example.org/a\n   "
        + ("many words " * 100)
        + "\n2. Docs\n   https://example.org/b"
    )
    call = CallShown("web_search", {"query": "parsing"}, "id", body)
    compact = format_tool_block(call).plain
    assert "Web search (parsing)" in compact
    assert "2 results" in compact
    assert "many words" not in compact
    assert "https://example.org/b" in format_tool_block(call, expanded=True).plain
    failed = CallShown(
        "web_read", {"url": "https://example.org/a"}, "fail", "Access denied", ok=False
    )
    assert "Failed" in format_tool_block(failed).plain
    assert "Access denied" in format_tool_block(failed).plain


def test_first_paint_scrolls_the_shell_away_without_destroying_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TERM", "xterm-kitty")
    output = io.StringIO()
    console = TuiConsole(file=output, force_terminal=True)
    console.start_screen(24)
    rendered = output.getvalue()
    assert "\x1b[H" in rendered
    assert "\x1b[3J" not in rendered
    assert "\x1b[2J" not in rendered
    assert rendered.count("\n") == 23


def test_settings_arrows_belong_to_the_same_application() -> None:
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        panel = Settings(StatusInfo("work"), tab="Usage")
        pipe.send_text("\x1b[D\x1b[D\x03")
        assert panel.choose() is None
        assert panel.tab == "Status"


def test_approval_needs_fresh_input_after_display(monkeypatch: pytest.MonkeyPatch) -> None:

    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        monkeypatch.setattr(picker, "create_input", lambda: pipe, raising=False)
        store_typeahead(pipe, [KeyPress("a"), KeyPress("b"), KeyPress("c")])
        pipe.send_text("\x03")
        result = picker.pick_one(
            "Run command?",
            [picker.Choice("a", "Allow all", hotkey="a"), picker.Choice("n", "Deny", hotkey="n")],
            default=1,
            console=TuiConsole(file=io.StringIO(), force_terminal=True),
        )
    assert result is None


def test_history_uses_full_paste(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TERM", "xterm")
    pasted = "one\ntwo\nthree\nfour\nfive\nsix"
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        editor = Composer(tmp_path, StatusInfo("project"), on_cycle_mode=lambda: PermissionMode.ASK)
        pipe.send_text("\x1b[200~" + pasted + "\x1b[201~\r")
        assert editor.prompt() == pasted
        pipe.send_text("\x1b[A\r")
        assert editor.prompt() == pasted


def test_partial_turn_is_marked_interrupted(tmp_path: Path) -> None:
    stream = io.StringIO()
    runner = TurnRunner(TuiConsole(file=stream), tmp_path)
    agent = Mock()

    def answer(_prompt: str, hooks: Hooks) -> str:
        hooks.finished("stopped")
        return "I started"

    agent.handle.side_effect = answer
    result = runner.run(agent, "go")
    assert result.cancelled
    assert "Interrupted" in stream.getvalue()
    assert "I started" in stream.getvalue()
    assert "Done in" not in stream.getvalue()


def test_edits_show_bound_preview_before_approval(tmp_path: Path) -> None:

    target = tmp_path / "sample.txt"
    target.write_text("original\n")
    seen = []

    def deny(question: str) -> bool:
        seen.append(question)
        return False

    write = next(
        o
        for o in file_operations(tmp_path, gate=CommandGate(confirm_edit=deny))
        if o.name == "write_file"
    )
    result = write.run(
        {"path": "sample.txt", "mode": "edit", "find": "original", "content": "corrected"}
    )
    assert not result.ok
    assert target.read_text() == "original\n"
    assert all(part in seen[0] for part in ("sample.txt", "original", "corrected", "bytes"))


def test_live_draft_preserves_paste_and_editing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr(activity, "create_output", lambda **_: DummyOutput())
    runner = TurnRunner(TuiConsole(file=io.StringIO(), force_terminal=True), tmp_path)
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        agent = Mock()

        def work(_prompt: str, _hooks: Hooks) -> str:
            pipe.send_text("\x1b[200~first\nsecond\n\tlat\x1b[201~\x1b[Ds\x0f")
            end = threading.Event()
            for _ in range(100):
                if runner.expanded_tools:
                    break
                end.wait(0.01)
            return "ok"

        agent.handle.side_effect = work
        assert runner.run(agent, "work").queued_input == "first\nsecond\n\tlast"


def test_cancelled_shell_never_starts(tmp_path: Path) -> None:

    result = run_local_command("echo ran > ran", tmp_path, cancelled=lambda: True)
    assert not (tmp_path / "ran").exists()
    assert not result.ok


def test_kitty_can_recover_only_its_own_history_rows() -> None:
    stream = io.StringIO()
    output = FrameOutput(stream, lambda: Size(rows=30, columns=80), term="xterm-kitty")
    output.history_rows = 12
    assert output.recover(27, 3) == 18
    output.flush()
    assert stream.getvalue() == "\x1b[9+T\x1b[9B"
    assert output.recover(27, 3) == 18
    output.flush()
    assert stream.getvalue().count("+T") == 1
    other = FrameOutput(stream, lambda: Size(rows=30, columns=80), term="xterm")
    other.history_rows = 12
    assert other.recover(27, 3) == 27


def test_followups_steer_and_queue_without_running_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr(activity, "create_output", lambda **_: DummyOutput())
    runner = TurnRunner(TuiConsole(file=io.StringIO(), force_terminal=True), tmp_path)
    received = []
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        agent = Mock()

        def work(_prompt: str, hooks: Hooks) -> str:
            pipe.send_text("finish later\x11check now\x13!echo never\r\x0f")
            end = threading.Event()
            for _ in range(100):
                if runner.expanded_tools:
                    break
                end.wait(0.01)
            if hooks.steering():
                received.extend(hooks.steer())
            return "ok"

        agent.handle.side_effect = work
        result = runner.run(agent, "go")
    assert received == ["check now"]
    assert runner.next_message() == "finish later"
    assert runner.next_message() is None
    assert result.queued_input == "!echo never"


def test_tool_log_and_context_are_available_after_turn(tmp_path: Path) -> None:
    stream = io.StringIO()
    ctx = Mock()
    ctx.console = TuiConsole(file=stream)
    ctx.prompt_fn = lambda _prompt: "1"
    ctx.status = StatusInfo("work")
    ctx.runtime.agent.context_use.return_value = Mock(
        used=675, window=12000, turns=2, summarized=False, fixed=310, memory=365, memory_budget=8000
    )
    runner = TurnRunner(ctx.console, tmp_path, status=ctx.status)
    agent = Mock()

    def act(_prompt: str, hooks: Hooks) -> str:
        assert hooks.call_shown
        hooks.call_shown(
            CallShown(
                "web_search", {"query": "sample"}, "found", "1. Result\n   https://example.org/data"
            )
        )
        hooks.call_shown(CallShown("reddit_search", {"query": "coffee"}, "found2", "1. Post"))
        return "Done"

    agent.handle.side_effect = act
    runner.run(agent, "research")
    assert "1 result\n\n✓ Reddit search (coffee)" in stream.getvalue()
    assert "https://example.org/data" not in stream.getvalue()
    assert handle_slash("/steps", ctx)
    assert "https://example.org/data" in stream.getvalue()
    assert handle_slash("/context", ctx)
    assert "675" in stream.getvalue()
    assert "12,000" in stream.getvalue()


def test_preview_formats_markdown_before_completion(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(activity, "create_output", lambda **_: DummyOutput())

    def frame() -> activity.Frame:
        return "## Review\n\n**Found** the issue.\n\n```python\nprint(42)\n```", "Writing", "1s", ""

    rows = []

    def ready() -> bool:
        screen = get_app().renderer.last_rendered_screen
        assert screen
        rows.extend(
            "".join(screen.data_buffer[y][x].char for x in range(80)).strip()
            for y in range(screen.height)
        )
        return True

    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        activity.Activity(frame, lambda _: None).display(io.StringIO(), ready)
    shown = "\n".join(rows)
    assert "print(42)" in shown
    assert "Found" in shown
    assert "**" not in shown
    assert "```" not in shown
    assert "##" not in shown


def test_compact_failure_keeps_reason_instead_of_diff_or_agent_instructions() -> None:
    failed = CallShown(
        "write_file", {"path": "example.txt"}, "fail", "File edit refused.", ok=False
    )
    shown = format_tool_block(failed, diff_before="same", diff_after="same").plain
    assert "refused" in shown
    assert "no line changes" not in shown
    rejected = CallShown("calculate", {"expression": "2+3"}, "fail", calc.UNSOURCED, ok=False)
    assert "numbers" in format_tool_block(rejected).plain
    assert "the owner" not in format_tool_block(rejected).plain


def test_paste_history_not_saved_across_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TERM", "xterm")
    text = "one\ntwo\nthree\nfour\nfive\nsix"
    history = tmp_path / "history"
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        composer = Composer(
            tmp_path,
            StatusInfo("work"),
            history_file=history,
            on_cycle_mode=lambda: PermissionMode.ASK,
        )
        pipe.send_text("\x1b[200~" + text + "\x1b[201~\r")
        assert composer.prompt() == text
        pipe.send_text("request\r")
        assert composer.prompt() == "request"
        pipe.send_text("\x1b[A\x1b[A\r")
        assert composer.prompt() == text
        assert "one" not in history.read_text()


def test_named_prompt_has_two_rules_and_truncates_by_cells(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TERM", "xterm")
    status = StatusInfo("work", title="議題" * 50)
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        editor = Composer(tmp_path, status, on_cycle_mode=lambda: PermissionMode.ASK)
        seen = []

        def capture(app: Application[str]) -> None:
            screen = app.renderer.last_rendered_screen
            if screen and not app.is_done and not seen:
                seen.extend(
                    "".join(screen.data_buffer[y][x].char for x in range(80))
                    for y in range(screen.height)
                )
                pipe.send_text("hello\r")

        editor.viewport.session.app.after_render += capture
        assert editor.prompt() == "hello"
    assert seen[-4].startswith("─" * 30)
    assert "議題" in seen[-4]
    assert "…" in seen[-4]
    assert seen[-3].startswith("\u276f ")
    assert seen[-2] == "─" * 80
    assert "議題" not in seen[-1]
    assert "SHIFT+TAB" in seen[-1]


def test_redirects_never_receive_terminal_styling(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-kitty")
    monkeypatch.setenv("FORCE_COLOR", "1")
    for force in (None, False, True):
        stream = io.StringIO()
        console = TuiConsole(file=stream, force_terminal=force)
        console.warn("Ready")
        console.flush_warnings()
        if force:
            assert "\x1b[" in stream.getvalue()
        else:
            assert stream.getvalue() == "· Ready\n"


def test_web_timing_precision_and_rate() -> None:
    assert duration(3.146) == "3.15s"
    assert duration(59.999) == "1m 0s"
    assert duration(122.3) == "2m 2.3s"
    assert rate_label(125.6) == "~126 TPS"
    assert not rate_label(0)


def test_compact_turns_reserve_space_for_text_and_share_one_clock() -> None:
    stream = io.StringIO()
    con = TuiConsole(file=stream, force_terminal=False)
    con.rich.width = 68
    con.print(user_turn("Hello there"))
    con.print(
        reply_turn(
            "Welcome " + "to the project " * 7,
            "89.0 TPS",
            links=False,
            clock="12:05 PM",
            elapsed=1.62,
        )
    )
    rows = stream.getvalue().splitlines()
    assert rows[0] == "\u276f Hello there"
    assert rows[1].startswith("● Welcome")
    assert (
        rows[0].index("Hello there") == rows[1].index("Welcome") == rows[-1].index("Done in") == 2
    )
    assert len(rows) == 5
    assert not rows[-2]
    assert rows[2].startswith("  ")
    assert rows[-1].startswith("  ")
    assert rows[-1].strip() == "Done in 1.62s · 89.0 TPS · 12:05 PM"
    assert stream.getvalue().count("PM") == 1


def test_marker_colours_and_no_reflow_padding(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-kitty")
    stream = io.StringIO()
    console = TuiConsole(file=stream, force_terminal=True)
    console.rich.width = 180
    console.print(user_turn("hello"))
    console.print(
        reply_turn("Hello **there**.", "26 TPS", clock="6:32 PM", links=True, elapsed=1.5)
    )
    raw = stream.getvalue()
    assert " " * 10 not in raw
    assert "\x1b[36m● " in raw
    assert "\x1b[1;35m\u276f " in raw
    assert "\x1b[0mhello" in raw
    assert "\x1b[0mHello " in raw
    assert "\x1b[2mDone in " in raw


def test_first_screen_releases_once_without_reflowing_a_rule() -> None:
    stream = io.StringIO()
    console = TuiConsole(file=stream)
    frames = FrameOutput(stream, lambda: Size(rows=12, columns=94), term="xterm-kitty")
    console.frames = frames
    frames.opening = ""
    console.commit("first\n\n")
    assert frames.opening == "first\n\n"
    assert not stream.getvalue()
    console.commit("next\n" * 6)
    assert frames.opening is None
    assert not frames.release_opening()
    assert stream.getvalue() == "\nfirst\n\n" + "next\n" * 6
    assert frames.history_rows == 9


def test_enter_steers_by_default_and_queue_is_persistent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr(activity, "create_output", lambda **_: DummyOutput())
    status = StatusInfo("project")
    runner = TurnRunner(
        TuiConsole(file=io.StringIO(), force_terminal=True), tmp_path, status=status
    )
    received = []
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        agent = Mock()

        def work(prompt: str, hooks: Hooks) -> str:
            expanded = runner.expanded_tools
            pipe.send_text(prompt + "\r\x0f")
            for _ in range(100):
                if runner.expanded_tools != expanded:
                    break
                threading.Event().wait(0.01)
            received.extend(hooks.steer())
            return "ok"

        agent.handle.side_effect = work
        runner.run(agent, "now")
        assert received == ["now"]
        assert runner.next_message() is None
        ctx = Mock(status=status, console=runner.console)
        handle_slash("/followups queue", ctx)
        assert config.load().chat.while_working == "queue"
        runner.run(agent, "later")
        assert received == ["now"]
        assert runner.next_message() == "later"
        assert runner.next_message() is None


@pytest.mark.parametrize(
    "chord", ["\x1b[120;5u\x1b[115;5u", "\x18\x13", "\x1b[13;5u", "\x1b[27;5;13~"]
)
def test_send_now_interrupts_and_combines_queue_with_draft(
    chord: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr(activity, "create_output", lambda **_: DummyOutput())
    runner = TurnRunner(TuiConsole(file=io.StringIO(), force_terminal=True), tmp_path)
    runner.followups.queued.extend(["first", "second"])
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        agent = Mock()

        def work(_prompt: str, hooks: Hooks) -> str:
            pipe.send_text("third" + chord)
            for _ in range(100):
                if hooks.cancelled():
                    break
                threading.Event().wait(0.01)
            return ""

        agent.handle.side_effect = work
        turn = runner.run(agent, "go")
    assert turn.cancelled
    assert not turn.queued_input
    assert runner.next_message() == "first\nsecond\nthird"
    assert runner.next_message() is None


def test_interrupted_shell_is_distinct_from_failure() -> None:
    details = []
    call = CallShown(
        "run_command",
        {"command": "sleep 1"},
        "test",
        "Command cancelled. Inspect possible changes before proceeding.",
        ok=False,
        cancelled=True,
    )
    block = format_tool_block(call, on_detail=details.append)
    assert "Cancelled · Shell" in block.plain
    assert "Failed" not in block.plain
    assert "Inspect possible changes" in block.plain
    assert details[0].plain.startswith("Cancelled")


def test_compact_writes_and_commands_keep_details_out_of_chat() -> None:
    call = CallShown("write_file", {"path": "site.css"}, "id", "done")
    details = []
    compact = format_tool_block(
        call, diff_before="", diff_after="css\nmore", on_detail=details.append
    )
    assert "\n" not in compact.plain
    assert "+2" in compact.plain
    assert "+css" in details[0].plain
    for op in ("run_command", "read_guide"):
        assert "verbose" not in format_tool_block(CallShown(op, {}, "id", "verbose")).plain
    failed = CallShown("write_file", {}, "id", "word " * 12, ok=False)
    rows = format_tool_block(failed, width=24).plain.splitlines()
    assert len(rows) > 2
    assert all(row.startswith("    ") for row in rows[2:])


def test_gateway_warning_preserves_partial_handoff(tmp_path: Path) -> None:

    def fail(_text: str, hooks: Hooks) -> str:
        logging.getLogger("jarvis").warning("failure %s", GatewayError("Gateway unavailable"))
        hooks.finished("failed")
        return "Changed a file. Checks unfinished."

    stream = io.StringIO()
    agent = Mock()
    agent.handle.side_effect = fail
    TurnRunner(TuiConsole(file=stream), tmp_path).run(agent, "repair")
    assert "Checks unfinished" in stream.getvalue()
    assert "Gateway unavailable" in stream.getvalue()


def test_other_worker_cannot_replace_this_turn_error(tmp_path: Path) -> None:
    def fail(_text: str, hooks: Hooks) -> str:
        def background() -> None:
            logging.getLogger("jarvis").warning("failed %s", GatewayError("Other session"))

        task = threading.Thread(target=background)
        task.start()
        task.join()
        hooks.finished("failed")
        return "Request timed out."

    stream = io.StringIO()
    agent = Mock()
    agent.handle.side_effect = fail
    TurnRunner(TuiConsole(file=stream), tmp_path).run(agent, "repair")
    assert "Other session" not in stream.getvalue()
    assert "timed out" in stream.getvalue()


def test_wrapped_diff_masks_before_splitting_for_display() -> None:
    call = CallShown("write_file", {"path": "file"}, "id", "done")
    details = []
    content = "Bearer " + "q" * 30
    shown = format_tool_block(
        call, expanded=True, width=18, diff_before="", diff_after=content, on_detail=details.append
    )
    for output in (shown.plain, details[0].plain):
        assert "q" * 9 not in output
        assert "redact" in output


def test_completed_write_retires_the_preceding_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready = threading.Event()
    late = threading.Event()
    finished = threading.Event()
    status = StatusInfo("project")
    agent = Mock()
    seen = []

    def run(_text: str, hooks: Hooks) -> str:
        assert hooks.preview
        assert hooks.call_shown
        hooks.preview("Starting work")
        hooks.call_shown(CallShown("write_file", {"path": "file"}, "id", "done"))
        ready.set()
        assert late.wait(3)
        finished.set()
        return "Finished."

    def display(panel: activity.Activity, *_args: object) -> None:
        assert ready.wait(3)
        if status.steps:
            seen.append(panel.frame()[0])
            late.set()
            assert finished.wait(3)

    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr(activity.Activity, "display", display)
    agent.handle.side_effect = run
    runner = TurnRunner(
        TuiConsole(file=io.StringIO(), force_terminal=True), tmp_path, status=status
    )
    result = runner.run(agent, "build")
    assert not result.error
    assert seen
    assert not any(seen)


def test_compact_preview_and_wrapped_error() -> None:
    opened = CallShown("preview_open", {"path": "."}, "id", "raw metrics")
    assert "raw metrics" not in format_tool_block(opened).plain
    assert "raw metrics" in format_tool_block(opened, expanded=True).plain
    failure = CallShown(
        "preview_open", {}, "id", "Choose a build directory containing index.html.", ok=False
    )
    assert "directory" in format_tool_block(failure, width=24).plain


@pytest.mark.parametrize(
    ("op", "summary"), [("list_files", "0 entries"), ("search_files", "0 matches")]
)
def test_empty_tool_page_reports_zero_rows(op: str, summary: str) -> None:
    call = CallShown(op, {}, "empty", "No entries.")
    assert summary in format_tool_block(call).plain
    assert "No entries." in format_tool_block(call, expanded=True).plain


def test_unverified_preview_keeps_large_observation_in_steps() -> None:
    raw = '{"measurements":{"width":390},"controls":"long control list"}'
    call = CallShown("preview_inspect", {}, "preview", raw, ok=False)
    compact = format_tool_block(call).plain
    assert "unverified" in compact.lower()
    assert "measurements" not in compact
    assert raw in format_tool_block(call, expanded=True).plain


def test_serve_keeps_model_instructions_out_of_the_compact_chat() -> None:
    text = "Bun checked http://127.0.0.1:52551/ against index.html. Share that URL exactly."
    call = CallShown("serve_site", {"path": "public"}, "site", text)
    assert "Share that" not in format_tool_block(call).plain
    assert text in format_tool_block(call, expanded=True).plain


def test_direct_check_is_labeled_separately_from_shell() -> None:
    call = CallShown("run_command", {"mode": "check", "command": "cmd"}, "id", "Rejected", ok=False)
    assert "Failed · Check" in format_tool_block(call).plain


@pytest.mark.parametrize(
    "command",
    [
        "echo private-fixture | sudo -S true",
        "sudo -S echo private-fixture",
        "!sudo -S echo private-fixture",
    ],
)
def test_private_command_input_is_hidden_in_history_and_details(command: str) -> None:
    args = {"command": command}
    prompt = user_turn(command)
    assert isinstance(prompt.body, Text)
    assert "private-fixture" not in prompt.body.plain
    call = CallShown("run_command", args, "id", "Command refused.", ok=False)
    for expanded in (False, True):
        details = []
        row = format_tool_block(call, expanded=expanded, on_detail=details.append)
        assert "private-fixture" not in row.plain
        assert "private-fixture" not in details[0].plain


def test_sensitive_command_skips_editor_history(tmp_path: Path) -> None:
    history = tmp_path / "history"
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        editor = Composer(
            tmp_path,
            StatusInfo("work"),
            history_file=history,
            on_cycle_mode=lambda: PermissionMode.ASK,
        )
        pipe.send_text("first\r")
        assert editor.prompt() == "first"
        pipe.send_text("!echo private-fixture | sudo -S true\r")
        editor.prompt()
        assert "private-fixture" not in history.read_text()


def test_collapsed_password_input_is_masked_before_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TERM", "xterm")
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        editor = Composer(tmp_path, StatusInfo("work"), on_cycle_mode=lambda: PermissionMode.ASK)
        commit = Mock()
        editor.viewport.commit_input = commit
        suffix = "| sudo -S true\n" + "sample\n" * 6
        pipe.send_text("!echo private-fixture \x1b[200~" + suffix + "\x1b[201~\r")
        assert editor.prompt() == "!echo private-fixture " + suffix
        commit.assert_called_once_with("[redacted]")


@pytest.mark.parametrize("key", ["c-m", "c-q", "c-s", "c-x c-s"])
def test_password_paste_never_becomes_follow_up(key: str) -> None:
    pending = FollowUps()
    draft = Buffer()
    keys = KeyBindings()
    interrupt = Mock()
    pending.bind(keys, draft, interrupt)
    draft.insert_text("echo private-fixture " + pending.pastes.collapse("| sudo -S true\n" * 6))
    assert "private-fixture" not in pending.label(draft.text, 100)
    binding = next(item for item in keys.bindings if item.keys == tuple(key.split()))
    binding.handler(Mock(key_sequence=[Mock(key=key)]))
    interrupt.assert_not_called()
    assert not pending.steering()
    assert not pending.queued


@pytest.mark.parametrize(
    ("reason", "label"),
    [("outside_target", "Blocked"), ("repeated", "Skipped"), ("shell_check", "Skipped")],
)
def test_terminal_shows_human_status_for_unstarted_calls(reason: str, label: str) -> None:
    op = "run_command" if reason == "shell_check" else "write_file"
    call = CallShown(
        op,
        {"mode": "check"},
        "id",
        "Tell the owner in a few words.",
        ok=False,
        seconds=0.01,
        reason=reason,
    )
    details = []
    block = format_tool_block(call, on_detail=details.append, windows=True, width=63)
    assert block.plain.startswith(label + " · ")
    assert details[0].plain.startswith(label + " · ")
    assert "Tell the owner" not in block.plain + details[0].plain
    assert "<0.1s" not in block.plain
    if reason == "shell_check":
        assert len(block.plain.splitlines()) == 1


def test_native_banner_divider_stays_with_banner_after_submit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WT_SESSION", "fixture")
    monkeypatch.setenv("TERM", "xterm")
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        editor = Composer(tmp_path, StatusInfo("sample"), on_cycle_mode=lambda: PermissionMode.ASK)
        app = editor.viewport.session.app
        heading = Mock(wraps=app.print_text)
        monkeypatch.setattr(app, "print_text", heading)
        pipe.send_text("hello\r")
        assert editor.prompt() == "hello"
        banner = fragment_list_to_text(heading.call_args.args[0])
        assert "Working Directory" in banner
        assert banner.splitlines()[-1].startswith("─")
        assert not editor.viewport.banner_rule


def test_windows_shell_heading_reports_only_the_exit_code() -> None:
    call = CallShown("run_command", {"command": "echo hello"}, "id", "exit 0\nhello", seconds=1.0)
    line = format_tool_block(call, width=80, windows=True).plain
    assert line.startswith("Exit 0 · Shell")
    assert line.count("hello") == 1
    assert len(line.splitlines()) == 1


def test_native_windows_clear_uses_the_active_console(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.platform", "win32")
    ctx = Mock()
    ctx.console.frames = None
    ctx.console.is_tty = True
    ctx.on_new_session.return_value = "fixture"
    output = Mock(spec=DummyOutput)
    with create_app_session(output=output):
        assert handle_slash("/clear", ctx)
    output.erase_screen.assert_called_once_with()
    output.cursor_goto.assert_called_once_with(0, 0)
    output.flush.assert_called_once_with()


def test_turn_with_blocked_action_cannot_look_fully_done(tmp_path: Path) -> None:
    stream = io.StringIO()
    runner = TurnRunner(TuiConsole(file=stream), tmp_path, status=StatusInfo("sample"))
    agent = Mock()

    def work(_prompt: str, hooks: Hooks) -> str:
        assert hooks.call_shown
        hooks.call_shown(
            CallShown(
                "write_file",
                {},
                "",
                "instruction",
                ok=False,
                reason="outside_target",
                source="file",
            )
        )
        hooks.call_shown(
            CallShown("write_file", {}, "", "instruction", ok=False, reason="repeated")
        )
        hooks.call_shown(CallShown("list_files", {"path": "."}, "", "No entries."))
        return "The project is empty."

    agent.handle.side_effect = work
    runner.run(agent, "inspect")
    text = stream.getvalue()
    assert "1 action blocked" in text
    assert "Done in" not in text
    assert "instruction" not in text
    assert "Skipped · Write" in text
    assert "duplicate" in text


def test_windows_compact_shell_identifies_the_operation_not_just_the_wrapper() -> None:
    args = {"command": 'powershell -NoProfile -Command "Write-Output sample"'}
    call = CallShown("run_command", args, "id", "exit 0\nsample", seconds=0.2)
    details = []
    compact = format_tool_block(call, width=52, windows=True, on_detail=details.append)
    assert "Exit 0 · PowerShell (Write-Output sample)" in compact.plain
    assert args["command"] in details[0].plain
    assert args["command"] in format_tool_block(call, expanded=True, windows=True).plain


def test_windows_rejected_absolute_path_hides_profile_name() -> None:
    args = {"path": r"C:\Users\fixture-profile\Documents\demo"}
    call = CallShown("list_files", args, "id", "Outside the project.", ok=False)
    details = []
    row = format_tool_block(call, width=96, windows=True, on_detail=details.append)
    assert "fixture-profile" not in row.plain + details[0].plain
    assert "Documents" in row.plain


def test_step_keeps_the_end_of_a_long_command() -> None:
    command = "echo " + "x" * 300 + " end"
    details = []
    row = format_tool_block(
        CallShown("run_command", {"command": command}, "id", "exit 0"),
        width=56,
        windows=True,
        on_detail=details.append,
    )
    assert "end" not in row.plain
    assert command in details[0].plain


def test_unknown_command_mode_uses_neutral_title() -> None:
    call = CallShown("run_command", {"mode": ""}, "", "Skipped", ok=False, reason="repeated")
    assert "Skipped · Command" in format_tool_block(call).plain


@pytest.mark.parametrize(
    "reason", ["unresolved_action", "recovery_full", "recovery_unavailable", "already_recorded"]
)
def test_recovery_block_has_one_explanation_in_the_transcript(reason: str) -> None:
    call = CallShown(
        "run_command",
        {"mode": "check", "command": "sample"},
        "id",
        "Check not started. Inspect changes.",
        ok=False,
        seconds=0.001,
        reason=reason,
    )
    details = []
    summary = format_tool_block(call, windows=True, on_detail=details.append)
    assert summary.plain.startswith("Blocked · Check")
    assert "not started" not in summary.plain
    assert "<0.1s" not in summary.plain
    assert "Inspect changes." in details[0].plain


def test_connection_failure_does_not_blame_the_model_twice(tmp_path: Path) -> None:
    def fail(_text: str, hooks: Hooks) -> str:
        logging.getLogger("jarvis").warning(
            "failed %s", GatewayError("Connection timed out.", code="network")
        )
        hooks.finished("failed")
        return "Changed a file. My model isn't answering right now."

    stream = io.StringIO()
    agent = Mock()
    agent.handle.side_effect = fail
    TurnRunner(TuiConsole(file=stream), tmp_path).run(agent, "repair")
    assert stream.getvalue().count("Connection timed out.") == 1
    assert "Changed a file." in stream.getvalue()
    assert "isn't answering" not in stream.getvalue()


def test_duplicate_rows_collapse_without_losing_details(tmp_path: Path) -> None:
    def act(_text: str, hooks: Hooks) -> str:
        assert hooks.call_shown
        for _ in range(5):
            hooks.call_shown(
                CallShown("read_file", {}, "id", "Repeated", ok=False, reason="repeated")
            )
        hooks.call_shown(CallShown("read_file", {"path": "other"}, "id", "sample"))
        return "Read another file."

    agent = Mock()
    agent.handle.side_effect = act
    stream = io.StringIO()
    status = StatusInfo("work")
    TurnRunner(TuiConsole(file=stream), tmp_path, status=status).run(agent, "review")
    assert stream.getvalue().count("(duplicate)") == 1
    assert len(status.steps) == 6


def test_numeric_operators_survive_markdown() -> None:
    text = "*Cost* **7*4 + 3*5** = 43. 2**3 + 4**5. `7*4 + 3*5`"
    assert preview_lines(text, 90, "") == ["● Cost 7*4 + 3*5 = 43. 2**3 + 4**5. 7*4 + 3*5"]


@pytest.mark.parametrize("expression", ["7*4 + 3*5", "2**3 + 4**5"])
@pytest.mark.parametrize("marker", ["*", "**"])
def test_emphasized_numeric_operators(expression: str, marker: str) -> None:
    assert preview_lines(f"{marker}Cost: {expression}{marker}", 90, "") == [f"● Cost: {expression}"]


def test_full_width_and_timing_gap() -> None:
    assert len(preview_lines("word " * 26, 150, "")) == 1
    output = io.StringIO()
    console = TuiConsole(file=output)
    console.print(reply_turn("Answer", "", links=False, clock="1 PM", elapsed=3))
    assert "Answer\n\n  Done" in output.getvalue()


def test_live_scroll_keeps_position_and_follows_again() -> None:
    output = FrameOutput(io.StringIO(), lambda: Size(rows=16, columns=60), term="xterm")
    output.start_chat(StatusInfo("work"))
    output.stream_rows = [f"part {i}\n" for i in range(20)]
    output.show_history(6)
    output.scroll(1)
    output.show_history(6)
    assert output.offset == 1
    previous = output.opening
    output.stream_rows.append("another\n")
    output.show_history(6)
    assert output.opening == previous
    output.scroll(-2)
    output.show_history(6)
    assert output.offset == 0
    assert "another" in (output.opening or "")


def test_inline_steps_keep_updates_and_fold_by_operation(tmp_path: Path) -> None:
    status = StatusInfo("work")
    frames = FrameOutput(io.StringIO(), lambda: Size(rows=32, columns=120), term="xterm")
    frames.start_chat(status)
    console = TuiConsole(file=io.StringIO(), force_terminal=False)
    console.frames = frames
    agent = Mock()

    def work(_text: str, hooks: Hooks) -> str:
        assert hooks.call_shown
        assert hooks.preview
        hooks.preview("Checking the inputs.")
        for index in range(2):
            hooks.call_shown(
                CallShown("run_command", {"command": f"echo {index}"}, str(index), "ok")
            )
        hooks.preview("Checking sources.")
        for index in range(2):
            hooks.call_shown(
                CallShown("web_read", {"url": f"https://example.org/{index}"}, str(index), "page")
            )
        return "Finished."

    agent.handle.side_effect = work
    TurnRunner(console, tmp_path, status=status).run(agent, "review")
    frames.show_history(35)
    text = frames.opening or ""
    assert text.count("Checking the inputs.") == 1
    assert text.index("Ran 2 shell commands") < text.index("Checking sources.")
    assert "Read web sources" in text
    assert "2 pages" not in text
    assert "echo 1" not in text
    assert len(status.steps) == 4
    frames.toggle_details()
    frames.show_history(35)
    assert "echo 1" in (frames.opening or "")
    assert "https://example.org/0" in (frames.opening or "")
    assert "https://example.org/1" in (frames.opening or "")
    frames.toggle_details()
    frames.show_history(35)
    assert frames.opening == text


def test_list_follows_its_label_without_an_empty_row() -> None:
    rows = preview_lines("Intro.\n\n**Links:**\n\n- first\n- second\n\n## More\n\n- last", 95, "")
    assert "first" in rows[rows.index("  Links:") + 1]
    assert "last" in rows[rows.index("  More") + 1]


def test_missing_executable_is_a_failed_check_not_an_approval(tmp_path: Path) -> None:
    gate = CommandGate(yolo=True)
    operation = shell_operation(tmp_path, gate)
    result = operation.run({"mode": "check", "command": "missing-fixture-tool"})
    assert not result.ok
    assert result.category == "failed"
    assert not result.dispatched


def test_timed_local_work_summary_preserves_failures_and_boundaries(tmp_path: Path) -> None:
    status = StatusInfo("project")
    frames = FrameOutput(io.StringIO(), lambda: Size(rows=40, columns=120), term="xterm")
    frames.start_chat(status)
    console = TuiConsole(file=io.StringIO(), force_terminal=False)
    console.frames = frames
    agent = Mock()

    def work(_text: str, hooks: Hooks) -> str:
        assert hooks.call_shown
        assert hooks.progress
        assert hooks.preview
        hooks.progress(Progress("thinking", 8, 3))
        hooks.call_shown(CallShown("list_files", {}, "1", "test"))
        hooks.call_shown(CallShown("run_command", {"command": "test"}, "2", "failed", ok=False))
        hooks.preview("One check needs another look.")
        hooks.call_shown(CallShown("run_command", {"command": "second"}, "3", "ok"))
        hooks.progress(Progress("thinking", 18, 2))
        return "Finished."

    agent.handle.side_effect = work
    TurnRunner(console, tmp_path, status=status).run(agent, "review")
    frames.show_history(30)
    text = frames.opening or ""
    assert "Thought for 3s, 1 directory, 1 shell command · 1 failed" in text
    assert "Ran 1 shell command" in text
    assert "Thought for 2s\n\n● Finished." in text


def test_search_and_page_reads_share_one_search_summary() -> None:
    group = ToolGroup("web_read")
    for op in ("web_read", "web_search", "web_read", "web_search"):
        assert group.accepts(op)
        ok = op == "web_search"
        group.add(CallShown(op, {}, "id", "result", ok=ok), Text(), Text("hit" if ok else "failed"))
    assert group.render(expanded=False).plain.strip() == "Ran 2 web searches  (Ctrl+O)"
    assert group.render(expanded=True).plain.split() == ["failed", "hit", "failed", "hit"]
    assert not group.accepts("run_command")


def test_blocked_group_does_not_claim_execution() -> None:
    group = ToolGroup("run_command")
    group.add(CallShown("run_command", {}, "1", "no", ok=False, reason="denied"), Text(), Text())
    summary = group.render(expanded=False).plain
    assert "1 shell command · 1 blocked" in summary
    assert "Ran" not in summary


@pytest.mark.parametrize("handoff", ["read", "done"])
def test_scrolled_stream_handoff_preserves_position(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, handoff: str
) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    status = StatusInfo("work")
    output = FrameOutput(io.StringIO(), lambda: Size(rows=20, columns=70), term="xterm")
    output.start_chat(status)
    console = TuiConsole(file=io.StringIO(), force_terminal=True)
    console.frames = output
    runner = TurnRunner(console, tmp_path, status=status)
    agent = Mock()
    before: list[str] = []
    scrolled = threading.Event()
    advanced = threading.Event()
    original = output.show_history
    preview = "\n\n".join(f"Update {i}" for i in range(30))

    def watch(rows: int) -> None:
        original(rows)
        if not before and "Update 29" in (output.opening or ""):
            output.scroll(8)
            original(rows)
            before.append(output.opening or "")
            scrolled.set()
            assert advanced.wait(3)

    def work(_text: str, hooks: Hooks) -> str:
        assert hooks.progress
        assert hooks.preview
        assert hooks.call_shown
        hooks.progress(Progress("thinking", 12, 3))
        hooks.preview(preview)
        assert scrolled.wait(3)
        if handoff == "read":
            hooks.call_shown(CallShown("read_file", {"path": "notes"}, "1"))
            hooks.call_shown(CallShown("read_file", {"path": "notes"}, "1", "ok"))
        advanced.set()
        return preview if handoff == "done" else "Finished."

    monkeypatch.setattr(output, "show_history", watch)
    agent.handle.side_effect = work
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        result = runner.run(agent, "review")
    assert not result.error
    original(output.view_rows)
    assert before
    assert output.opening == before[0]
    assert output.offset > 0


@pytest.mark.parametrize(("reason", "label"), [("repeated", "skipped"), ("denied", "blocked")])
def test_withheld_web_search_is_not_counted(reason: str, label: str) -> None:
    group = ToolGroup("web_search")
    group.add(CallShown("web_search", {}, "1", "no", ok=False, reason=reason), Text(), Text())
    assert f"Web search {label}" in group.render(expanded=False).plain
    group.add(CallShown("web_read", {}, "2", "ok"), Text(), Text())
    assert "Ran" not in group.render(expanded=False).plain
    group.add(CallShown("web_search", {}, "3", "ok"), Text(), Text())
    assert "Ran 1 web search" in group.render(expanded=False).plain


def test_source_links_only_open_this_turns_read_snapshots(tmp_path: Path) -> None:
    stream = io.StringIO()
    ctx = Mock()
    ctx.console = TuiConsole(file=stream)
    ctx.status = StatusInfo("work")
    runner = TurnRunner(ctx.console, tmp_path, status=ctx.status)
    agent = Mock()

    def act(_prompt: str, hooks: Hooks) -> str:
        assert hooks.cite
        assert hooks.cite("https://example.org/a", "An exact \x1b[31mexcerpt") == "S1"
        return "The claim [S1] and a made-up reference [S9]."

    agent.handle.side_effect = act
    runner.run(agent, "research")
    assert "[S1] https://example.org/a" in stream.getvalue()
    assert "Unavailable" in stream.getvalue()
    assert "S9" in stream.getvalue()
    assert handle_slash("/sources S1", ctx)
    assert "An exact excerpt" in stream.getvalue()
    assert "\x1b[31m" not in stream.getvalue()
    agent.handle.side_effect = None
    agent.handle.return_value = "Done."
    runner.run(agent, "next")
    assert handle_slash("/sources S1", ctx)
    assert "Unavailable" in stream.getvalue().split("Done.")[-1]


def test_turn_review_counts_net_edits_and_only_later_direct_checks(tmp_path: Path) -> None:
    stream = io.StringIO()
    runner = TurnRunner(TuiConsole(file=stream), tmp_path, status=StatusInfo("work"))
    agent = Mock()

    def act(_prompt: str, hooks: Hooks) -> str:
        assert hooks.call_shown
        write = "write_file"
        first = {"path": "a/file"}
        hooks.call_shown(CallShown(write, first, "1", "OK", change=("old", "mid")))
        hooks.call_shown(CallShown(write, first, "2", "OK", change=("mid", "last")))
        hooks.call_shown(CallShown("run_command", {}, "3", "OK", check_exit=0))
        hooks.call_shown(CallShown(write, {"path": "b/file"}, "4", "OK", change=("", "new")))
        hooks.call_shown(CallShown("run_command", {"mode": "shell"}, "5", "OK"))
        hooks.call_shown(CallShown(write, {"path": "c"}, "6", "No", ok=False, reason="denied"))
        return "Done."

    agent.handle.side_effect = act
    runner.run(agent, "edit")
    review = stream.getvalue().split("File changes")[-1]
    assert review.count("a/file") == 1
    assert "a/file · +1 -1 · check exit 0" in review
    assert "b/file · +1 -0 · no later check" in review
    assert "c · denied" in review
    assert "verified" not in review


def test_turn_review_excludes_intervening_writes_and_keeps_failed_checks(tmp_path: Path) -> None:
    stream = io.StringIO()
    runner = TurnRunner(TuiConsole(file=stream), tmp_path, status=StatusInfo("work"))
    agent = Mock()

    def act(_prompt: str, hooks: Hooks) -> str:
        assert hooks.call_shown
        args = {"path": "data"}
        hooks.call_shown(CallShown("write_file", args, "1", "OK", change=("old", "mid")))
        hooks.call_shown(CallShown("write_file", args, "2", "OK", change=("other", "last")))
        hooks.call_shown(CallShown("run_command", {}, "3", "failed", ok=False, check_exit=1))
        hooks.call_shown(CallShown("run_command", {}, "4", "OK", check_exit=0))
        return "Done."

    agent.handle.side_effect = act
    runner.run(agent, "edit")
    review = stream.getvalue().split("File changes")[-1]
    assert "data · intervening change · check exits 1, 0" in review
    assert "+1" not in review
