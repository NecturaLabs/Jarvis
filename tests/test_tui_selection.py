"""Drive the actual idle and working editors through terminal input reports."""

from __future__ import annotations

import io
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import ColorDepth, DummyOutput

from jarvis.client import gate
from jarvis.tui import activity, picker
from jarvis.tui.composer import Composer
from jarvis.tui.console import TuiConsole
from jarvis.tui.followups import FollowUps
from jarvis.tui.footer import StatusInfo
from jarvis.tui.frames import FrameOutput
from jarvis.tui.modes import PermissionMode
from jarvis.tui.viewport import input_style

if TYPE_CHECKING:
    from pathlib import Path

    from prompt_toolkit.application import Application


def drag(x: int, y: int, end_x: int, end_y: int) -> str:
    return f"\x1b[<0;{x};{y}M\x1b[<32;{end_x};{end_y}M\x1b[<0;{end_x};{end_y}m"


@pytest.fixture
def output(monkeypatch: pytest.MonkeyPatch) -> FrameOutput:
    monkeypatch.setenv("TERM", "xterm-kitty")
    monkeypatch.delenv("NO_COLOR", raising=False)
    terminal = FrameOutput(
        io.StringIO(), lambda: Size(rows=18, columns=60), term="xterm-kitty", enable_cpr=False
    )
    monkeypatch.setattr(terminal, "get_rows_below_cursor_position", lambda: 18)
    terminal.start_chat(StatusInfo("fixture", title="Test"))
    return terminal


@pytest.mark.parametrize(
    ("motion", "replacement", "expected"),
    [
        (drag(5, 16, 7, 16), "Z", "abZfg"),
        (drag(5, 16, 7, 16), "\x1b\r", "ab\nfg"),
        (drag(5, 16, 7, 16), "\x1b[13;3u", "ab\nfg"),
        (drag(7, 16, 5, 16), "\x7f", "abfg"),
        (drag(5, 16, 7, 16), "\x1b[3~", "abfg"),
        (drag(7, 16, 5, 16), "\x1b[200~new\x1b[201~", "abnewfg"),
    ],
)
def test_prompt_selection_edits_exact_range(
    tmp_path: Path,
    output: FrameOutput,
    monkeypatch: pytest.MonkeyPatch,
    *,
    motion: str,
    replacement: str,
    expected: str,
) -> None:
    copy = Mock(return_value=True)
    monkeypatch.setattr(gate, "copy_selection", copy)
    console = TuiConsole(file=io.StringIO(), force_terminal=True)
    console.frames = output
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        editor = Composer(
            tmp_path,
            StatusInfo("fixture", title="Test"),
            on_cycle_mode=lambda: PermissionMode.ASK,
            console=console,
        )
        steps = iter([motion, replacement + "\r"])
        seen = []

        def inspect(app: Application[str]) -> None:
            if not app.is_done:
                screen = app.renderer.last_rendered_screen
                assert screen
                seen.append([screen.data_buffer[15][x].style for x in range(9)])
                pipe.send_text(next(steps, "\r"))

        editor.viewport.session.app.after_render += inspect
        answer = editor.prompt(prefill="abcdefg")
    copy.assert_called_once_with("cde")
    assert answer == expected
    assert output.pointer.notice() == "Copied 3 chars to clipboard"
    assert [x for x, style in enumerate(seen[1]) if "class:selected" in style] == [4, 5, 6]


def test_busy_selection_copies_and_replaces(
    output: FrameOutput, monkeypatch: pytest.MonkeyPatch
) -> None:
    copy = Mock(return_value=True)
    monkeypatch.setattr(gate, "copy_selection", copy)
    buf = Buffer()
    buf.insert_text("abcdefg")
    keys = []
    display = activity.Activity(
        lambda: ("", "Working", "", ""),
        keys.append,
        status=output.status,
        buffer=buf,
        followups=FollowUps(),
    )
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        pipe.send_text(drag(7, 16, 5, 16) + "X\x0f")
        display.display(io.StringIO(), lambda: bool(keys))
    copy.assert_called_once_with("cde")
    assert buf.text == "abXfg"


@pytest.mark.parametrize("locks", [0, 64, 128, 192])
def test_kitty_lock_flags_preserve_drafts(locks: int, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(activity, "create_output", lambda **_: DummyOutput())
    keys = []
    buf = Buffer()
    followups = FollowUps()
    display = activity.Activity(
        lambda: ("", "Working", "", ""), keys.append, buffer=buf, followups=followups
    )
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        pipe.send_text(f"keep\x1b[1;{locks + 1}D!\x1b[111;{locks + 5}u\x1b[27;{locks + 1}u")
        display.display(io.StringIO(), lambda: bool(keys))
    assert keys == ["\x0f", "\x1b"]
    assert buf.text == "kee!p"
    assert not followups.queued
    assert not followups.pending


def test_interrupted_paste_remains_compact_until_idle_submission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setattr(activity, "create_output", lambda **_: DummyOutput())
    body = "\n".join(str(i) for i in range(54))
    status = StatusInfo("fixture")
    keys = []
    buf = Buffer()
    display = activity.Activity(
        lambda: ("", "Working", "", ""),
        keys.append,
        status=status,
        buffer=buf,
        followups=FollowUps(status),
    )
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        editor = Composer(tmp_path, status, on_cycle_mode=lambda: PermissionMode.ASK)
        pipe.send_text(f"read \x1b[200~{body}\x1b[201~\x1b[27u")
        display.display(io.StringIO(), lambda: bool(keys))
        assert buf.text == "read [Pasted text #1 +54 lines]"
        pipe.send_text("!\r")
        assert editor.prompt(prefill=buf.text) == "read " + body + "!"


def test_kitty_escape_report_is_consumed_before_returning_the_draft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(activity, "create_output", lambda **_: DummyOutput())
    keys = []
    buf = Buffer()
    display = activity.Activity(
        lambda: ("", "Working", "", ""), keys.append, buffer=buf, followups=FollowUps()
    )
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        pipe.send_text("save [27;129u\x1b[27;129u")
        display.display(io.StringIO(), lambda: bool(keys))
    assert keys == ["\x1b"]
    assert buf.text == "save [27;129u"


def test_kitty_highlight_keeps_its_purple_background(output: FrameOutput) -> None:
    assert output.get_default_color_depth() == ColorDepth.DEPTH_24_BIT
    attrs = input_style().get_attrs_for_style_str("class:selected")
    assert not attrs.reverse
    assert attrs.bgcolor
    assert int(attrs.bgcolor[4:], 16) > int(attrs.bgcolor[0:2], 16)


@pytest.mark.parametrize(
    ("draft", "motion", "copied", "answer"),
    [
        ("foo\nsecond line", drag(4, 15, 5, 16), "oo\nsec", "fXond line"),
        ("prefix字中end", drag(9, 16, 12, 16), "字中", "prefixXend"),
        ("a" * 61 + "xyz", drag(60, 15, 3, 16), "aa", "a" * 57 + "Xaa" + "xyz"),
    ],
)
def test_prompt_selection_uses_buffer_indices(
    tmp_path: Path,
    output: FrameOutput,
    monkeypatch: pytest.MonkeyPatch,
    *,
    draft: str,
    motion: str,
    copied: str,
    answer: str,
) -> None:
    copy = Mock(return_value=True)
    monkeypatch.setattr(gate, "copy_selection", copy)
    console = TuiConsole(file=io.StringIO(), force_terminal=True)
    console.frames = output
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        editor = Composer(
            tmp_path,
            StatusInfo("fixture"),
            on_cycle_mode=lambda: PermissionMode.ASK,
            console=console,
        )
        pipe.send_text(motion + "X\r")
        result = editor.prompt(prefill=draft)
    copy.assert_called_once_with(copied)
    assert result == answer


def test_kitty_modified_keys_do_not_turn_into_interrupts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(activity, "create_output", lambda **_: DummyOutput())
    keys = []
    buf = Buffer()
    display = activity.Activity(
        lambda: ("", "Working", "", ""), keys.append, buffer=buf, followups=FollowUps()
    )
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        pipe.send_text("keep\x1b[13;131uwords\x1b[27;129u")
        display.display(io.StringIO(), lambda: bool(keys))
    assert keys == ["\x1b"]
    assert buf.text == "keep\nwords"


@pytest.mark.parametrize("chord", ["\x1b[13;133u", "\x1b[120;197u\x1b[115;197u"])
def test_send_now_recognizes_locked_shortcuts(chord: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(activity, "create_output", lambda **_: DummyOutput())
    keys = []
    buf = Buffer()
    followups = FollowUps()
    display = activity.Activity(
        lambda: ("", "Working", "", ""), keys.append, buffer=buf, followups=followups
    )
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        pipe.send_text("now" + chord)
        display.display(io.StringIO(), lambda: bool(keys))
    assert keys == ["\x1b"]
    assert not buf.text
    assert list(followups.queued) == ["now"]


def test_large_steer_and_queue_keep_markers_and_expand_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(activity, "create_output", lambda **_: DummyOutput())
    status = StatusInfo("fixture")
    keys = []
    buf = Buffer()
    followups = FollowUps(status)
    display = activity.Activity(
        lambda: ("", "Working", "", ""), keys.append, status=status, buffer=buf, followups=followups
    )
    body = "line\n" * 54
    another = "keep [Pasted text #1 +54 lines]" + "x" * 502
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        pipe.send_text(f"\x1b[200~{body}\x1b[201~\r\x1b[200~{another}\x1b[201~\x11\x0f")
        display.display(io.StringIO(), lambda: bool(keys))
    assert list(map(str, followups.pending)) == ["[Pasted text #1 +54 lines]"]
    assert followups.take() == [body]
    assert followups.finish() == ["[Pasted text #1 +54 lines]"]
    assert followups.pastes.deliver(followups.queued.popleft()) == another


def test_busy_command_paste_cannot_steer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(activity, "create_output", lambda **_: DummyOutput())
    status = StatusInfo("fixture")
    keys = []
    buf = Buffer()
    followups = FollowUps(status)
    display = activity.Activity(
        lambda: ("", "Working", "", ""), keys.append, status=status, buffer=buf, followups=followups
    )
    body = "!echo " + "x" * 502
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        pipe.send_text(f"\x1b[200~{body}\x1b[201~\r\x1b[13;133u\x0f")
        display.display(io.StringIO(), lambda: bool(keys))
    assert keys == ["\x0f"]
    assert not followups.queued
    assert not followups.pending
    assert buf.text == "[Pasted text #1 +1 line]"
    assert "Command draft" in followups.label(buf.text, 80)
    assert followups.pastes.expand(buf.text) == body


@pytest.mark.parametrize(
    ("motion", "expected", "copied"),
    [
        (drag(5, 16, 7, 17), "abZ", "cdefg"),
        (drag(6, 16, 4, 15), "Zefg", "abcd"),
    ],
)
def test_drag_past_editor_edge(
    output: FrameOutput, monkeypatch: pytest.MonkeyPatch, *, motion: str, expected: str, copied: str
) -> None:
    copy = Mock(return_value=True)
    monkeypatch.setattr(gate, "copy_selection", copy)
    buf = Buffer()
    buf.insert_text("abcdefg")
    keys = []
    display = activity.Activity(
        lambda: ("", "Working", "", ""),
        keys.append,
        status=output.status,
        buffer=buf,
        followups=FollowUps(),
    )
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        pipe.send_text(motion + "Z\x0f")
        display.display(io.StringIO(), lambda: bool(keys))
    copy.assert_called_once_with(copied)
    assert buf.text == expected


def test_transcript_click_dismisses_draft_selection(
    output: FrameOutput, monkeypatch: pytest.MonkeyPatch
) -> None:
    copy = Mock(return_value=True)
    monkeypatch.setattr(gate, "copy_selection", copy)
    buf = Buffer()
    buf.insert_text("abcdefg")
    keys = []
    display = activity.Activity(
        lambda: ("", "Working", "", ""),
        keys.append,
        status=output.status,
        buffer=buf,
        followups=FollowUps(),
    )
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        pipe.send_text(drag(5, 16, 7, 16) + "\x1b[<0;6;2M\x1b[<0;6;2mX\x0f")
        display.display(io.StringIO(), lambda: bool(keys))
    assert buf.text == "abcdeXfg"


def test_busy_unbound_shortcuts_neither_interrupt_nor_type_reports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(activity, "create_output", lambda **_: DummyOutput())
    keys = []
    buf = Buffer()
    display = activity.Activity(
        lambda: ("", "Working", "", ""), keys.append, buffer=buf, followups=FollowUps()
    )
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        pipe.send_text("keep\x1b[233;3u\x1b[97;131u\x1b[27;133u\x1b[1;131D\x1b[27;129u")
        display.display(io.StringIO(), lambda: bool(keys))
    assert keys == ["\x1b"]
    assert buf.text == "keep"


def test_deleted_paste_marker_cannot_restore_old_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TERM", "xterm")
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        editor = Composer(tmp_path, StatusInfo("demo"), on_cycle_mode=lambda: PermissionMode.ASK)
        body = "private\n" * 54
        pipe.send_text(f"\x1b[200~{body}\x1b[201~\x7fmention [Pasted text #1 +54 lines]\r")
        assert editor.prompt() == "mention [Pasted text #1 +54 lines]"


def test_history_drag_stops_before_prompt(
    output: FrameOutput, monkeypatch: pytest.MonkeyPatch
) -> None:
    copy = Mock(return_value=True)
    monkeypatch.setattr(gate, "copy_selection", copy)
    buf = Buffer()
    buf.insert_text("private draft")
    keys = []
    display = activity.Activity(
        lambda: ("", "Working", "", ""),
        keys.append,
        status=output.status,
        buffer=buf,
        followups=FollowUps(),
    )
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        pipe.send_text(drag(1, 1, 20, 16) + "\x0f")
        display.display(io.StringIO(), lambda: bool(keys))
    assert copy.call_count == 1
    assert "private draft" not in copy.call_args.args[0]
    assert "Test" not in copy.call_args.args[0]


def test_double_click_keeps_word_selection(
    output: FrameOutput, monkeypatch: pytest.MonkeyPatch
) -> None:
    copy = Mock(return_value=True)
    monkeypatch.setattr(gate, "copy_selection", copy)
    buf = Buffer()
    buf.insert_text("first second last")
    keys = []
    display = activity.Activity(
        lambda: ("", "Working", "", ""),
        keys.append,
        status=output.status,
        buffer=buf,
        followups=FollowUps(),
    )
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        pipe.send_text("\x1b[<0;11;16M\x1b[<0;11;16m" * 2 + "test\x0f")
        display.display(io.StringIO(), lambda: bool(keys))
    copy.assert_called_once_with("second")
    assert buf.text == "first test last"


def test_literal_marker_in_steer_does_not_consume_queued_paste(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(activity, "create_output", lambda **_: DummyOutput())
    status = StatusInfo("fixture")
    keys = []
    buf = Buffer()
    followups = FollowUps(status)
    display = activity.Activity(
        lambda: ("", "Working", "", ""), keys.append, status=status, buffer=buf, followups=followups
    )
    marker = "[Pasted text #1 +54 lines]"
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        pipe.send_text("\x1b[200~" + "private\n" * 54 + "\x1b[201~\x11" + marker + "\r\x0f")
        display.display(io.StringIO(), lambda: bool(keys))
    assert followups.take() == [marker]
    assert followups.pastes.deliver(followups.queued.popleft()) == "private\n" * 54


@pytest.mark.parametrize("action", ["\x1b[A\x1b[B", "\x7f\x1f"])
def test_restoring_a_large_paste_recovers_its_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    monkeypatch.setenv("TERM", "xterm")
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        editor = Composer(tmp_path, StatusInfo("demo"), on_cycle_mode=lambda: PermissionMode.ASK)
        pipe.send_text("first\r")
        assert editor.prompt() == "first"
        body = "large\n" * 8
        pipe.send_text(f"\x1b[200~{body}\x1b[201~{action}\r")
        assert editor.prompt() == body


@pytest.mark.parametrize(
    "report", ["\x1b[13;131u", "\x1b[13;66u", "\x1b[27;2;13~", "\x1b[27;3;13~"]
)
def test_modified_enter_does_not_submit_early(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, report: str
) -> None:
    monkeypatch.setenv("TERM", "xterm")
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        editor = Composer(tmp_path, StatusInfo("demo"), on_cycle_mode=lambda: PermissionMode.ASK)
        pipe.send_text(f"first{report}second\r")
        assert editor.prompt() == "first\nsecond"


def test_busy_selection_stays_editable_on_prompt_handoff(
    output: FrameOutput, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    copy = Mock(return_value=True)
    monkeypatch.setattr(gate, "copy_selection", copy)
    buf = Buffer()
    buf.insert_text("abcdefg")
    status = StatusInfo("demo")
    keys = []
    console = TuiConsole(file=io.StringIO(), force_terminal=True)
    console.frames = output
    display = activity.Activity(
        lambda: ("", "Working", "", ""),
        keys.append,
        status=status,
        buffer=buf,
        followups=FollowUps(status),
    )
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        editor = Composer(
            tmp_path, status, on_cycle_mode=lambda: PermissionMode.ASK, console=console
        )
        pipe.send_text(drag(5, 16, 7, 16) + "\x0f")
        display.display(io.StringIO(), lambda: bool(keys))
        pipe.send_text("Z\r")
        assert editor.prompt(prefill=buf.text) == "abZfg"
    copy.assert_called_once_with("cde")


def test_recalling_queue_preserves_text_around_a_large_paste(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(activity, "create_output", lambda **_: DummyOutput())
    status = StatusInfo("demo")
    keys = []
    buf = Buffer()
    followups = FollowUps(status)
    display = activity.Activity(
        lambda: ("", "Working", "", ""), keys.append, status=status, buffer=buf, followups=followups
    )
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        pipe.send_text("review \x1b[200~" + "notes\n" * 8 + "\x1b[201~ please\x11\x1b[A\x0f")
        display.display(io.StringIO(), lambda: bool(keys))
    assert buf.text == "review [Pasted text #1 +8 lines] please"
    assert status.media.pastes.expand(buf.text) == "review " + "notes\n" * 8 + " please"


@pytest.mark.parametrize(
    "report",
    [
        "\x1b[13;131u",
        "\x1b[13;66u",
        "\x1b[13;197u",
        "\x1b[27;2;13~",
        "\x1b[27;3;13~",
        "\x1b[27;5;13~",
    ],
)
def test_modified_enter_cannot_approve_a_highlighted_action(
    report: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        monkeypatch.setattr(picker, "create_input", lambda: pipe)
        pipe.send_text(report + "\x03")
        assert (
            picker.pick_one(
                "Run command?",
                [picker.Choice("y", "Allow", hotkey="y"), picker.Choice("n", "Deny", hotkey="n")],
                default=0,
                console=TuiConsole(file=io.StringIO(), force_terminal=True),
            )
            is None
        )
