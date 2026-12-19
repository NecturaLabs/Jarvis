"""Resize a running editor and its transient panels without a display or real audio."""

from __future__ import annotations

import asyncio
import io
import re
import sys
import threading
from typing import TYPE_CHECKING, override
from unittest.mock import Mock

import pytest
from prompt_toolkit.application import Application, create_app_session, get_app
from prompt_toolkit.application.current import set_app
from prompt_toolkit.buffer import Buffer, CompletionState
from prompt_toolkit.completion import Completion
from prompt_toolkit.data_structures import Size
from prompt_toolkit.document import Document
from prompt_toolkit.formatted_text import fragment_list_to_text
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.layout import Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.mouse_handlers import MouseHandlers
from prompt_toolkit.layout.screen import Screen, WritePosition
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.utils import get_cwidth
from rich.table import Table

from jarvis.client import build_info, trust
from jarvis.tui import activity
from jarvis.tui import app as terminal_app
from jarvis.tui.composer import SLASH_COMMANDS, Composer
from jarvis.tui.console import TuiConsole
from jarvis.tui.followups import FollowUps
from jarvis.tui.footer import StatusInfo
from jarvis.tui.frames import FrameOutput
from jarvis.tui.live import TurnRunner
from jarvis.tui.modes import PermissionMode
from jarvis.tui.picker import Choice, Menu
from jarvis.tui.settings import Settings
from jarvis.tui.slash import handle_slash
from jarvis.tui.transcript import preview_lines, print_prompt, reply_turn
from jarvis.tui.viewport import choice_layout, fit, suggestions, title_rule

if TYPE_CHECKING:
    from pathlib import Path

    from prompt_toolkit.formatted_text import FormattedText


class Terminal(DummyOutput):
    def __init__(self) -> None:
        self.written = io.StringIO()

    @override
    def write(self, data: str) -> None:
        self.written.write(data)

    @override
    def write_raw(self, data: str) -> None:
        self.written.write(data)

    size = Size(rows=24, columns=96)

    @override
    def get_size(self) -> Size:
        return self.size


def test_resize_keeps_draft_and_footer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TERM", "xterm")
    output = Terminal()
    draft = "draft with enough words to wrap in the narrow terminal"
    screens: list[list[str]] = []
    sizes = iter([Size(rows=8, columns=22), Size(rows=24, columns=96)])
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        composer = Composer(
            tmp_path, StatusInfo("project"), on_cycle_mode=lambda: PermissionMode.ASK
        )
        app = composer.viewport.session.app

        def capture(current: Application[str]) -> None:
            screen = current.renderer.last_rendered_screen
            if current.is_done or not screen:
                return
            height, width = output.size
            screens.append(
                [
                    "".join(screen.data_buffer[y][x].char for x in range(width)).rstrip()
                    for y in range(height)
                ]
            )
            if size := next(sizes, None):
                output.size = size
                asyncio.get_running_loop().call_soon(current.invalidate)
            else:
                pipe.send_text("\r")

        app.after_render += capture
        assert composer.prompt(prefill=draft) == draft
    for rows in screens[:3]:
        width = 22 if len(rows) == 8 else 96
        assert "Ask" in rows[-1]
        assert any(row.startswith("\u276f ") for row in rows)
        assert rows[-2] == "─" * width
        assert sum("\u276f" in line for line in rows) == 1
    assert output.written.getvalue().count("Version:") == 1
    assert "/help" not in output.written.getvalue()
    assert "Version:" in output.written.getvalue().splitlines()[0]
    assert "▄███▄" in output.written.getvalue().splitlines()[0]
    assert screens[0][0] == "─" * 96
    assert screens[2][0] == "─" * 96
    assert screens[1][0] != "─" * 22
    assert draft in screens[2][-3]


def test_completion_window_tracks_selection_and_cell_width() -> None:
    state = CompletionState(Document("/"))
    state.completions = [Completion(f"/item{n}", display_meta="a description") for n in range(8)]
    state.complete_index = 7
    lines = fragment_list_to_text(suggestions(state, 18, 2)).splitlines()
    assert len(lines) == 2
    assert "/item7" in lines[-1]
    assert "description" not in lines[-1]
    assert "a description" in fragment_list_to_text(suggestions(state, 80, 5))
    assert "8/8" not in fragment_list_to_text(suggestions(state, 208, 5))
    assert get_cwidth(fit("字字字", 4)) <= 4
    assert fit("unsafe\nname", 20) == "unsafe name"
    assert not fit("no room", 0)


def test_approval_paging_resets_on_expansion() -> None:
    subtitle = "echo " + "abcdefgh " * 12 + "last"
    menu = Menu("Command?", subtitle, [Choice("n", "Deny")], 0, TuiConsole(file=io.StringIO()))
    small = fragment_list_to_text(menu.render(25, 5))
    assert "Deny" in small
    assert "PGDN" in small
    menu.offset = 10
    assert "last" in fragment_list_to_text(menu.render(25, 5))
    full = fragment_list_to_text(menu.render(140, 15))
    assert "Command?" in full
    assert subtitle in full
    assert menu.offset == 0


@pytest.mark.parametrize(
    ("keys", "expected"),
    [
        ("/eff\r\r", "/effort low"),
        ("\x1b[A\x1b[C\x1b[D\x1b[B\x1b[F\r", "/usage"),
        ("/zz\x7f\x03", None),
    ],
)
def test_settings_keys_and_narrow_selection(keys: str, expected: str | None) -> None:
    panel = Settings(StatusInfo("work"))
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        pipe.send_text(keys)
        assert panel.choose() == expected
    for width, height in ((95, 24), (21, 5), (40, 7)):
        lines = fragment_list_to_text(panel.render(width, height)).splitlines()
        assert len(lines) <= height
        assert all(get_cwidth(line) <= width for line in lines)
        assert any("\u276f" in line or "No matches" in line for line in lines)


def test_reflowed_answer_commits_once(tmp_path: Path) -> None:
    out = io.StringIO()
    output = Terminal()
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        composer = Composer(
            tmp_path,
            StatusInfo("work"),
            on_cycle_mode=lambda: PermissionMode.ASK,
            console=TuiConsole(file=out),
        )
        table = Table.grid(expand=True)
        table.add_row("recent answer")
        composer.viewport.show_reply(table)
        output.size = Size(rows=10, columns=26)
        pipe.send_text("some words\r")
        assert composer.prompt() == "some words"
    assert out.getvalue().count("recent answer") == 1
    assert out.getvalue().count("some words") == 1
    assert re.search(r"\n\n\u276f some words\n", out.getvalue())


def test_worker_yields_terminal_for_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    runner = TurnRunner(TuiConsole(file=io.StringIO(), force_terminal=True), tmp_path)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    agent = Mock()
    choices = []

    def confirm() -> str:
        choices.append(threading.current_thread())
        return "n"

    agent.handle.side_effect = lambda *_args: runner.ask(confirm)
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        assert runner.run(agent, "test").reply == "n"
    assert choices == [threading.main_thread()]


def test_streaming_resize_protects_input_and_cancel(monkeypatch: pytest.MonkeyPatch) -> None:
    output = Terminal()
    sizes = iter([Size(rows=6, columns=25), Size(rows=22, columns=96)])
    screens: list[list[str]] = []
    monkeypatch.setattr(activity, "create_output", lambda **_kwargs: output)
    frame = ("Streaming words " * 12 + "last", "Writing…", "1s", "next draft")
    display = activity.Activity(lambda: frame, lambda _: None)

    def ready() -> bool:
        screen = get_app().renderer.last_rendered_screen
        assert screen is not None
        height, width = output.size
        screens.append(
            [
                "".join(screen.data_buffer[y][x].char for x in range(width)).rstrip()
                for y in range(height)
            ]
        )
        if size := next(sizes, None):
            output.size = size
            return False
        return True

    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        display.display(io.StringIO(), ready)
    assert len(screens) == 3
    for rows, width in zip(screens, (96, 25, 96), strict=True):
        assert "ESC" in rows[-1]
        assert rows[-2] == "─" * width
        assert rows[-3] == "\u276f next draft"
        assert rows[-4] == "─" * width
        if width == 96:
            assert "● Streaming words" in rows[0]
        assert "last" in rows[1 if width == 25 else 2]
        assert sum(line.startswith("─") for line in rows) == 2


def test_clear_resets_terminal_and_context_without_erasing_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TERM", "xterm")
    out = io.StringIO()
    ctx = Mock()
    ctx.console = TuiConsole(file=out, force_terminal=True)
    ctx.status = StatusInfo("project", context_pct=42)
    ctx.on_new_session.return_value = "fresh"
    assert handle_slash("/clear", ctx)
    assert ctx.status.context_pct is None
    assert ctx.session_id == "fresh"
    assert "\x1b[2J" in out.getvalue()
    assert "\x1b[3J" not in out.getvalue()
    assert "Started a new conversation" not in out.getvalue()


def test_alias_header_does_not_repeat_the_brand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TERM", "xterm")
    screens: list[list[str]] = []
    output = Terminal()
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        composer = Composer(
            tmp_path,
            StatusInfo("work", model="jarvis", effort="high"),
            on_cycle_mode=lambda: PermissionMode.ASK,
        )
        app = composer.viewport.session.app

        def capture(current: Application[str]) -> None:
            screen = current.renderer.last_rendered_screen
            if screen and not current.is_done and not screens:
                screens.append(
                    [
                        "".join(screen.data_buffer[y][x].char for x in range(96)).rstrip()
                        for y in range(3)
                    ]
                )
                pipe.send_text("hi\r")

        app.after_render += capture
        assert composer.prompt() == "hi"
    heading = output.written.getvalue().splitlines()[:3]
    assert "\n".join(heading).lower().count("jarvis") == 1
    assert "high effort" in heading[1].lower()
    assert "work" in heading[2]


def test_usage_panel_shows_limits_without_ascii_report() -> None:
    data: dict[str, object] = {
        "tier": "T1",
        "five_hours": {"used": 280000, "limit": 1000000, "resets_at": 1800000000},
        "week": {"used": 300000, "limit": 12000000},
        "upload": {"used": 0, "limit": 2000000000},
        "download": {"used": 0, "limit": 10000000000},
    }
    panel = Settings(StatusInfo("work"), tab="Usage", usage=data)
    text = fragment_list_to_text(panel.render(88, 28))
    for word in (
        "Status",
        "Config",
        "Usage",
        "Token usage (T1)",
        "28%",
        "1.00M",
        "Resets",
        "Weekly",
        "Hourly transfers (cloud workspace)",
        "Uploads",
        "Downloads",
        "█",
        "ESC",
    ):
        assert word in text
    assert "Settings" not in text
    assert "[###" not in text
    for width, height in ((20, 5), (38, 13), (80, 24), (260, 65)):
        for tab in ("Config", "Usage", "Status"):
            panel.tab = tab
            lines = fragment_list_to_text(panel.render(width, height)).splitlines()
            assert len(lines) <= height
            assert all(get_cwidth(line) <= width for line in lines)
            assert tab in "\n".join(lines)


def test_settings_tabs_and_account_states() -> None:
    panel = Settings(
        StatusInfo("work"),
        tab="Usage",
        usage={"tier": "T0\x1b[2J", "paused": True, "week": {"used": 7, "limit": None}},
    )
    text = fragment_list_to_text(panel.render(76, 24))
    assert "Unlimited" in text
    assert "Paused" in text
    assert "\x1b" not in text
    assert "Unavailable" in text
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        pipe.send_text("\x1b[D\x03")
        assert panel.choose() is None
        assert panel.tab == "Config"
        panel.tab = "Config"
        pipe.send_text("\t\x03")
        assert panel.choose() is None
        assert panel.tab == "Config"
        pipe.send_text("\x1b[C\x03")
        assert panel.choose() is None
        assert panel.tab == "Usage"


def test_panels_preserve_long_values_and_fit_all_meters_on_a_laptop() -> None:
    location = "work/" + "文" * 18 + "/example.txt"
    panel = Settings(StatusInfo("work"), tab="Status", details=(("Folder", location),))
    rows = fragment_list_to_text(panel.render(34, 16)).splitlines()
    assert location in "".join(row.strip() for row in rows)
    assert all(get_cwidth(row) <= 34 for row in rows)
    panel.tab = "Usage"
    panel.usage = {
        key: {"used": value, "limit": 100, "resets_at": 1800000000}
        for key, value in zip(
            ("five_hours", "week", "upload", "download"), (28, 3, 0, 100), strict=True
        )
    }
    report = fragment_list_to_text(panel.render(85, 22)).splitlines()
    bars = [line for line in report if "% used" in line]
    assert len(bars) == 4
    assert len({len(line.rstrip("0123456789% used")) for line in bars}) == 1


def test_usage_report_handles_invalid_window_without_losing_other_limits() -> None:
    panel = Settings(
        StatusInfo("work"),
        tab="Usage",
        usage={"five_hours": {"used": "not available"}, "week": {"used": 23, "limit": 100}},
    )
    report = fragment_list_to_text(panel.render(77, 24))
    assert "Unavailable" in report
    assert "23%" in report


def test_interactive_usage_tabs_fetch_on_open_not_resize(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = Mock()
    ctx.status = StatusInfo("project")
    ctx.console = TuiConsole(file=io.StringIO(), force_terminal=True)
    ctx.prompt_fn = None
    ctx.session_id = "current"
    ctx.runtime.model.probe.return_value.name = "demo"
    ctx.runtime.session.server = "https://example.org"
    fetch = Mock(return_value={"tier": "T1"})
    monkeypatch.setattr("jarvis.tui.slash.get_usage", fetch)
    opens = []
    render = Settings.render
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=Terminal()):

        def observe(panel: Settings, width: int, height: int) -> FormattedText:
            view = render(panel, width, height)
            if panel.tab not in opens and not panel.loading:
                opens.append(panel.tab)
                for columns in (26, 100):
                    text = fragment_list_to_text(render(panel, columns, 25))
                    assert panel.tab in text
                    assert (
                        "Token usage (T1)" in text
                        if panel.tab == "Usage"
                        else "Token usage (T1)" not in text
                    )
                pipe.send_text("\x03" if panel.tab == "Config" else "\x1b[C")
            return view

        monkeypatch.setattr(Settings, "render", observe)
        assert handle_slash("/usage", ctx)
    assert opens == ["Usage", "Status", "Config"]
    fetch.assert_called_once_with(ctx.runtime.session)
    ctx.runtime.model.probe.assert_called_once_with()


def test_short_composer_keeps_matches_and_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TERM", "xterm")
    output = Terminal()
    output.size = Size(rows=12, columns=80)
    seen = []
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        composer = Composer(tmp_path, StatusInfo("work"), on_cycle_mode=lambda: PermissionMode.ASK)
        app = composer.viewport.session.app

        def capture(current: Application[str]) -> None:
            screen = current.renderer.last_rendered_screen
            if current.is_done or not screen:
                return
            if not current.current_buffer.complete_state:
                current.current_buffer.start_completion()
                return
            seen.extend(
                "".join(screen.data_buffer[y][x].char for x in range(output.size.columns))
                for y in range(output.size.rows)
            )
            pipe.send_text("\r")

        app.after_render += capture
        assert composer.prompt(prefill="/") == "/help"
    assert any("/help" in row for row in seen)
    assert seen[-3].startswith("\u276f /")
    assert seen[-2].startswith("─")
    assert PermissionMode.ASK.label in seen[-1]


def test_stream_keys_do_not_decode_arrows_or_pasted_controls_as_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(activity, "create_output", lambda **_kwargs: Terminal())
    keys: list[str] = []
    display = activity.Activity(lambda: ("", "phase", "", ""), keys.append)
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=Terminal()):
        pipe.send_text("ab\x1b[D\x1b[200~x\x03y\x1b[201~z")
        display.display(io.StringIO(), lambda: "z" in keys)
    assert "".join(keys) == "abxyz"


def test_compact_voice_and_mode_stay_visible() -> None:
    status = StatusInfo("work", mode=PermissionMode.YOLO, ptt_recording=True, ctrl_c_hint=True)
    line = fragment_list_to_text(status.toolbar_text(24))
    assert "REC" in line
    assert "YOLO" in line
    assert "CTRL+C" in line
    status = StatusInfo("work", model="one\ntwo\tthree")
    assert len(fragment_list_to_text(status.session_line(72)).splitlines()) == 1


def test_small_picker_reserves_the_selected_row_and_respects_no_color(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    menu = Menu("Confirm", "long " * 10, [Choice("n", "Deny")], 0, TuiConsole(file=io.StringIO()))
    for height in (1, 2, 3, 4):
        rendered = menu.render(20, height)
        rows = fragment_list_to_text(rendered).splitlines()
        assert len(rows) <= height
        assert any("\u276f" in line for line in rows)
        assert all("ansicyan" not in part[0] for part in rendered)


def test_narrow_settings_preserve_account_and_error_information() -> None:
    panel = Settings(
        StatusInfo("demo"),
        tab="Usage",
        usage={
            "tier": "group7",
            "paused": True,
            "five_hours": {"used": 270000, "limit": 12000000, "resets_at": 1800000000},
        },
    )
    text = fragment_list_to_text(panel.render(20, 24))
    assert "Paused" in text
    assert "group7" in text
    assert "12.00M" in text
    assert "…" not in text
    panel.error = "A long message from the gateway with details at the end"
    assert "end" in fragment_list_to_text(panel.render(20, 16))
    panel.tab = "Config"
    panel.searching = True
    panel.query = "search " * 5
    assert "▏" in fragment_list_to_text(panel.render(20, 6))


def test_narrow_help_keeps_every_command_and_description() -> None:
    out = io.StringIO()
    ctx = Mock()
    ctx.console = TuiConsole(file=out)
    ctx.console.rich.width = 24
    ctx.status = StatusInfo("work")
    handle_slash("/help", ctx)
    plain = "".join(out.getvalue().split())
    for command, description in SLASH_COMMANDS:
        assert command in plain
        assert "".join(description.split()) in plain


def test_voice_notice_does_not_write_into_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TERM", "xterm")
    runtime = Mock(folder=tmp_path)
    runtime.model.probe.return_value.name = "demo"
    out = io.StringIO()
    trust.trust(tmp_path, state_dir=tmp_path)
    monkeypatch.setattr(terminal_app, "build_tester_runtime", Mock(return_value=runtime))
    original = Composer.prompt

    def prompt(composer: Composer, *, prefill: str) -> None:
        assert original(composer, prefill=prefill) == "draft"
        assert "--no-voice" in composer.status.notice

    monkeypatch.setattr(Composer, "prompt", prompt)
    opts = terminal_app.TuiOptions(
        folder=tmp_path, state_dir=tmp_path, no_voice=True, console=TuiConsole(file=out)
    )
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=Terminal()):
        pipe.send_text("draft\x07\r")
        assert terminal_app.run_tui(opts) == 0
    assert re.fullmatch(r"\u276f draft\n", out.getvalue())


def test_ctrl_c_hint_clears_when_editing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TERM", "xterm")
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=Terminal()):
        composer = Composer(tmp_path, StatusInfo("work"), on_cycle_mode=lambda: PermissionMode.ASK)
        pipe.send_text("\x03draft\r")
        assert composer.prompt() == "draft"
        assert not composer.status.ctrl_c_hint
        pipe.send_text("\x03more\r")
        assert composer.prompt() == "more"


def test_busy_status_keeps_cancel_and_latest_draft(monkeypatch: pytest.MonkeyPatch) -> None:
    output = Terminal()
    monkeypatch.setattr(activity, "create_output", lambda **_kwargs: output)
    status = StatusInfo("work", resources=(("CPU", 28), ("RAM", 57)), ci="running")
    frame = ("", "Working", "4s", "x" * 130 + "tail")
    display = activity.Activity(lambda: frame, lambda _: None, status=status)
    visible = []

    def ready() -> bool:
        screen = get_app().renderer.last_rendered_screen
        assert screen is not None
        last = screen.data_buffer[output.size.rows - 1]
        assert all("nodim" in last[x].style for x in range(3))
        assert "nodim" not in last[4].style
        visible.extend(
            "".join(screen.data_buffer[y][x].char for x in range(output.size.columns)).rstrip()
            for y in range(output.size.rows)
        )
        return True

    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        display.display(io.StringIO(), ready)
    assert "ESC to interrupt" in visible[-1]
    assert "CPU 28%" in visible[-1]
    assert "CI running" in visible[-1]
    assert visible[-2] == "─" * output.size.columns
    assert visible[-3].endswith("tail")


def test_project_line_keeps_branch_delimiters_together() -> None:
    status = StatusInfo("project", branch="feature/" + "x" * 80, ci="passing", declarations=152)
    for width in range(62, 141):
        row = fragment_list_to_text(status.session_line(width))
        assert row.count("(") == row.count(")")
        assert "project" in row
        assert "CI passing" in row
        assert get_cwidth(row) < width


def test_status_panel_preserves_ci_label(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = Mock()
    ctx.status = StatusInfo("work", ci="passing", revision="abcd1234")
    ctx.console = TuiConsole(file=io.StringIO(), force_terminal=True)
    ctx.prompt_fn = None
    captured = []

    def capture(panel: Settings) -> None:
        assert panel.load is not None
        captured.extend(panel.load("Status").details)

    monkeypatch.setattr(Settings, "choose", capture)
    assert handle_slash("/status", ctx)
    assert ("CI", "passing (abcd1234)") in captured


def test_finished_answer_and_prompt_do_not_fill_scrollback_with_blank_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TERM", "xterm")
    terminal = Terminal()
    terminal.size = Size(rows=69, columns=139)
    out = io.StringIO()
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=terminal):
        composer = Composer(
            tmp_path,
            StatusInfo("work"),
            on_cycle_mode=lambda: PermissionMode.ASK,
            console=TuiConsole(file=out),
        )
        table = Table.grid(expand=True)
        table.add_row("reply-marker")
        composer.viewport.show_reply(table)
        pipe.send_text("marker\r")
        assert composer.prompt() == "marker"
    assert "reply-marker" not in terminal.written.getvalue()
    assert out.getvalue().count("reply-marker") == 1
    assert not any(line.endswith(" " * 10) for line in out.getvalue().splitlines())
    assert "\n" * 10 not in out.getvalue().replace("\r", "")


@pytest.mark.parametrize("prefill", ["draft", ""])
def test_prompt_pinned_to_the_bottom_of_the_available_area(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prefill: str
) -> None:
    monkeypatch.setenv("TERM", "xterm")
    output = Terminal()
    output.size = Size(rows=69, columns=139)
    first = []
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        composer = Composer(
            tmp_path, StatusInfo("project"), on_cycle_mode=lambda: PermissionMode.ASK
        )

        def capture(current: Application[str]) -> None:
            screen = current.renderer.last_rendered_screen
            if screen and not current.is_done:
                point = screen.get_cursor_position(current.layout.current_window)
                cells = screen.data_buffer[point.y]
                row = "".join(cells[x].char for x in range(output.size.columns)).rstrip()
                first.append((point.x, point.y, row))
                pipe.send_text("\r" if prefill else "draft\r")

        composer.viewport.session.app.after_render += capture
        assert composer.prompt(prefill=prefill) == "draft"
    assert first == [
        (
            2 + len(prefill),
            output.get_rows_below_cursor_position() - 3,
            f"\u276f {prefill}".rstrip(),
        )
    ]


def test_kitty_marks_only_the_live_prompt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TERM", "xterm-kitty")
    monkeypatch.setattr(build_info, "BUILD_NUMBER", 1446)
    monkeypatch.setattr(build_info, "BUILD_DATE", "14/12/2026")
    output = Terminal()
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        composer = Composer(
            tmp_path,
            StatusInfo("~", model="jarvis", effort="high"),
            on_cycle_mode=lambda: PermissionMode.ASK,
        )
        pipe.send_text("message\r")
        assert composer.prompt() == "message"
    text = output.written.getvalue()
    assert "Version: b1446 (14/12/2026)" in text
    assert "Model: jarvis (High Effort)" in text
    assert "Working Directory: ~" in text
    assert text.index("Version:") < text.index("\x1b]133;A") < text.index("\u276f")
    assert "\x1b[?1049h" not in text


@pytest.mark.parametrize(
    ("keys", "command"), [("\x1b[F\r", "/usage"), ("\x1b[F\x1b[H\r\r", "/effort low")]
)
def test_settings_jump_keys(keys: str, command: str) -> None:
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=Terminal()):
        pipe.send_text(keys)
        assert Settings(StatusInfo("work")).choose() == command


def test_usage_pages_preserve_a_visible_selection_at_the_end() -> None:
    panel = Settings(
        StatusInfo("work"), tab="Status", details=tuple(("demo", str(i)) for i in range(80))
    )
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=Terminal()):
        pipe.send_text("\x1b[6~\x03")
        assert panel.choose() is None
    assert panel.offset > 1
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=Terminal()):
        pipe.send_text("\x1b[F\x03")
        assert panel.choose() is None
    assert "79" in fragment_list_to_text(panel.render(80, 24))


def test_first_non_git_screen_does_not_repeat_model_and_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TERM", "xterm")
    output = Terminal()
    status = StatusInfo("sample-folder", model="sample-model", effort="high")
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        composer = Composer(tmp_path, status, on_cycle_mode=lambda: PermissionMode.ASK)
        pipe.send_text("question\r")
        assert composer.prompt() == "question"
    text = output.written.getvalue()
    assert text.count(status.model) == 1
    assert text.count(status.cwd) == 1


def test_session_name_moves_to_upper_rule_and_permission_stays_in_footer() -> None:
    status = StatusInfo(
        "project", title="Fix billing totals", ci="running", mode=PermissionMode.YOLO
    )
    status.resources = (("CPU", 23), ("RAM", 54))
    for columns in range(12, 162):
        row = fragment_list_to_text(status.session_line(columns))
        assert get_cwidth(row) <= columns
        assert "\n" not in row
        assert "YOLO" in row
        if columns >= 40:
            top = fragment_list_to_text(title_rule(status.title, columns))
            assert get_cwidth(top) == columns
            assert top.endswith(f" {status.title} ──")
            assert status.title not in row
        if columns >= 60:
            assert "CI running" in row
        if columns >= 80:
            assert "RAM 54%" in row


def test_kitty_resize_anchor_is_above_live_padding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TERM", "xterm-kitty")
    output = Terminal()
    positions = []
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        composer = Composer(tmp_path, StatusInfo("work"), on_cycle_mode=lambda: PermissionMode.ASK)

        def capture(current: Application[str]) -> None:
            screen = current.renderer.last_rendered_screen
            if screen and not current.is_done:
                positions.append(screen.get_cursor_position(current.layout.current_window).y)
                positions.append(screen.data_buffer[output.size.rows - 3][7].style)
                pipe.send_text("\r")

        composer.viewport.session.app.after_render += capture
        assert composer.prompt(prefill="draft") == "draft"
    assert positions[0] == 0
    assert "reverse" in str(positions[1])


@pytest.mark.parametrize(
    ("preview", "heading"), [("", "Thinking…"), ("First words", "● First words")]
)
def test_turn_starts_below_input_with_pinned_draft(
    preview: str, heading: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = Terminal()
    monkeypatch.setattr(activity, "create_output", lambda **_kwargs: output)
    display = activity.Activity(
        lambda: (preview, "⠋ Thinking…", "2s · 120 tokens · ~60 TPS", "draft"), lambda _: None
    )
    rows: list[str] = []

    def capture() -> bool:
        screen = get_app().renderer.last_rendered_screen
        assert screen is not None
        rows.extend(
            "".join(screen.data_buffer[y][x].char for x in range(96)).rstrip() for y in range(24)
        )
        return True

    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        display.display(io.StringIO(), capture)
    assert heading in rows[0]
    assert rows[-3] == "\u276f draft"
    assert "Thinking" not in rows[-1]
    if preview:
        assert not rows[1]
    else:
        assert "2s" in rows[0]
        assert "120 tokens" in rows[0]
        assert "~60 TPS" in rows[0]


@pytest.mark.parametrize(
    ("keys", "command"),
    [
        ("/wake\r\x1b[B\r", "/wake on"),
        ("/spot\r\x1b[B\r", "/spotify login"),
        ("/eff\r\x1b[B\r", "/effort medium"),
    ],
)
def test_config_opens_real_choices(keys: str, command: str) -> None:
    panel = Settings(StatusInfo("work"))
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=Terminal()):
        pipe.send_text(keys)
        assert panel.choose() == command


def test_panel_accents_and_clear_tab_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm")
    panel = Settings(StatusInfo("work"))
    view = panel.render(90, 24)
    header = fragment_list_to_text(view).splitlines()
    assert not header[0].strip()
    assert header[1].split() == ["Status", "Config", "Usage"]
    assert all("ansi" not in style for style, text, *_ in view if "off" in text)
    assert all("ansi" not in style for style, text, *_ in view if "Usage" in text)
    assert title_rule("project", 60)[1] == ("ansimagenta", " project ")
    assert "─" * 90 not in fragment_list_to_text(view)
    assert "CTX 7%" in fragment_list_to_text(
        StatusInfo("work", context_pct=7).toolbar_text(100, separate=True)
    )
    monkeypatch.setenv("NO_COLOR", "1")
    assert all("ansi" not in part[0] for part in panel.render(90, 24))
    assert all("ansi" not in part[0] for part in title_rule("project", 60))


def test_config_escape_restores_search_and_selection() -> None:
    panel = Settings(StatusInfo("work"))
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=Terminal()):
        pipe.send_text("/wake\r\x1b\x03")
        assert panel.choose() is None
    assert panel.searching
    assert panel.query == "wake"
    assert not panel.editing
    assert panel.matches()[panel.selected][2] == "/wake"


def test_right_opens_config_and_left_returns_to_same_row() -> None:
    panel = Settings(StatusInfo("work"))
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=Terminal()):
        pipe.send_text("\x1b[B\x1b[C\x1b[D\x1b[C\x1b[B\r\x03")
        assert panel.choose() == "/wake on"


def test_percentage_colours_apply_only_to_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm")
    status = StatusInfo("work", context_pct=79, resources=(("CPU", 80), ("GPU", 99), ("RAM", 100)))
    row = status.session_line(130)
    assert ("ansiyellow", "80%") in row
    assert ("ansiyellow", "99%") in row
    assert ("ansired", "100%") in row
    assert ("dim", "79%") in row
    for label in ("CTX", "CPU", "GPU", "RAM"):
        assert any(not style and label in text for style, text, *_ in row)
    monkeypatch.setenv("NO_COLOR", "1")
    assert all("ansi" not in part[0] for part in status.session_line(130))


def test_quick_choices_stay_above_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.delenv("NO_COLOR", raising=False)
    output = Terminal()
    ctx = Mock()
    ctx.console = TuiConsole(file=io.StringIO(), force_terminal=True)
    ctx.status = StatusInfo("work", title="Design notes", context_pct=27)
    ctx.prompt_fn = None
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("jarvis.tui.picker.create_output", lambda **_: output)
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        monkeypatch.setattr("jarvis.tui.picker.create_input", lambda: pipe)
        pipe.send_text("\x03")
        assert handle_slash("/effort", ctx)
    visible = output.written.getvalue()
    assert (
        visible.index("Thinking effort") < visible.index("Design notes") < visible.rindex("\u276f")
    )
    assert "Ask Jarvis" not in visible
    assert "SHIFT+TAB" in visible
    assert "CTX" in visible
    assert title_rule("Title", 72)[0][0] == "ansimagenta dim"


def test_banner_rule_tracks_live_width_after_submission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-kitty")
    output = Terminal()
    output.size = Size(rows=25, columns=240)
    widths = iter([67, 130])
    seen = []
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        composer = Composer(
            tmp_path, StatusInfo("project"), on_cycle_mode=lambda: PermissionMode.ASK
        )
        app = composer.viewport.session.app
        writes = Mock(wraps=app.print_text)
        monkeypatch.setattr(app, "print_text", writes)

        def capture(current: Application[str]) -> None:
            screen = current.renderer.last_rendered_screen
            if not screen or current.is_done:
                return
            row = screen.data_buffer[0]
            width = output.size.columns
            seen.append(("".join(row[x].char for x in range(width)), row[0].style))
            if narrow := next(widths, None):
                output.size = Size(rows=25, columns=narrow)
                asyncio.get_running_loop().call_soon(current.invalidate)
            else:
                pipe.send_text("hello\r")

        app.after_render += capture
        assert composer.prompt() == "hello"
    assert [line for line, _ in seen[:3]] == ["─" * n for n in (240, 67, 130)]
    assert all("ansimagenta" in style for _, style in seen)
    assert writes.call_count == 1
    assert "─" not in fragment_list_to_text(writes.call_args_list[0].args[0])


def test_banner_survives_config_and_resizes_with_the_next_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TERM", "xterm")
    output = Terminal()
    output.size = Size(rows=32, columns=150)
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        composer = Composer(
            tmp_path, StatusInfo("project"), on_cycle_mode=lambda: PermissionMode.ASK
        )
        pipe.send_text("/config\r")
        assert composer.prompt() == "/config"
        output.size = Size(rows=32, columns=71)
        seen = []

        def capture(current: Application[str]) -> None:
            screen = current.renderer.last_rendered_screen
            if not screen or current.is_done:
                return
            seen.append(
                [
                    "".join(screen.data_buffer[y][x].char for x in range(71)).rstrip()
                    for y in range(32)
                ]
            )
            pipe.send_text("\x03")

        composer.viewport.session.app.after_render += capture
        composer.prompt()
        assert seen[0][0] == "─" * 71
        assert sum(row == "─" * 71 for row in seen[0]) == 3


def test_settings_keys_are_bright_and_descriptions_muted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.delenv("NO_COLOR", raising=False)
    panel = Settings(StatusInfo("demo"), tab="Usage")
    view = panel.render(94, 32)
    assert (
        fragment_list_to_text(view).splitlines()[-1].strip()
        == "←→ sections · ↑↓ scroll · R refresh · ESC close"
    )
    for key in ("←→", "↑↓", "R", "ESC"):
        assert ("nodim", key) in view
    assert ("dim", " refresh") in view
    panel.tab = "Config"
    assert "TAB" not in fragment_list_to_text(panel.render(94, 32))
    panel.editing = "Wake listening"
    assert ("nodim", "ENTER") in panel.render(94, 32)


@pytest.mark.parametrize("key", ["r", "R"])
def test_usage_refresh_accepts_both_cases(key: str, monkeypatch: pytest.MonkeyPatch) -> None:
    panel = Settings(StatusInfo("work"), tab="Usage")
    opened = Mock()
    monkeypatch.setattr(panel, "_open", opened)
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=Terminal()):
        pipe.send_text(key + "\x03")
        panel.choose()
    assert opened.call_count == 2
    assert opened.call_args.kwargs == {"refresh": True}


def test_short_panel_keeps_usage_shortcuts_above_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TERM", "xterm")
    output = Terminal()
    output.size = Size(rows=5, columns=28)
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        pipe.send_text("\x03")
        panel = Settings(StatusInfo("work"), tab="Usage")
        assert panel.choose() is None
    text = output.written.getvalue()
    assert "R" in text
    assert "ESC" in text
    assert "\u276f" in text
    assert "Ask Jarvis" not in text
    assert "─" not in text


def test_stacked_usage_colours_numbers_and_keeps_reset_times(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.delenv("NO_COLOR", raising=False)
    panel = Settings(
        StatusInfo("demo"),
        tab="Usage",
        usage={
            "tier": "T1",
            "five_hours": {"used": 2600, "limit": 1000000, "resets_at": 1800000000},
            "week": {"used": 9600000, "limit": 12000000, "resets_at": 1800500000},
            "upload": {"used": 2000000000, "limit": 2000000000},
            "download": {"used": 0, "limit": 10000000000},
        },
    )
    for width in (41, 80, 208):
        view = panel.render(width, 40)
        rows = fragment_list_to_text(view).splitlines()
        first = next(i for i, line in enumerate(rows) if "Five hours" in line)
        assert "2.6k / 1.00M tokens" in rows[first]
        assert "<1% used" in rows[first + 1]
        assert "Resets" in rows[first + 2]
        assert not rows[first + 3]
        assert all(get_cwidth(row) <= width for row in rows)
        assert sum("Resets" in row for row in rows) == 2
        assert ("ansicyan bold", "  Token usage (T1)") in view
        assert ("ansicyan bold", "  Hourly transfers (cloud workspace)") in view
        assert "·  Tier" not in fragment_list_to_text(view)
        for color, amount, percentage in (
            ("nodim", "2.6k", "<1%"),
            ("ansiyellow", "9.60M", "80%"),
            ("ansired", "2.00 GB", "100%"),
            ("nodim", "0 B", "0%"),
        ):
            assert (color, amount) in view
            assert (color, percentage) in view
            index = next(i for i, row in enumerate(rows) if amount in row)
            assert rows[index].index(amount) == rows[index + 1].index(percentage + " used")
            assert rows[index + 1][: rows[index].index(amount)].endswith("  ")
        assert any(style == "ansiyellow" and "█" in text for style, text, *_ in view)
        assert any(style == "ansired" and "█" in text for style, text, *_ in view)
    monkeypatch.setenv("NO_COLOR", "1")
    assert all("ansi" not in part[0] for part in panel.render(100, 30))


def test_config_arrow_focus_and_enter_are_separate() -> None:
    panel = Settings(StatusInfo("demo"))
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=Terminal()):
        pipe.send_text("\x1b[A\x03")
        assert panel.choose() is None
        header = fragment_list_to_text(panel.render(88, 28))
        assert "\u276f Config" in header
        assert "\u276f Thinking" not in header
        pipe.send_text("\x1b[C\x1b[D\r\x1b[B\r\x1b[B\r\x03")
        assert panel.choose() == "/wake on"


def test_options_opens_the_config_panel(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = Mock()
    ctx.console = TuiConsole(file=io.StringIO(), force_terminal=True)
    ctx.status = StatusInfo("demo")
    ctx.prompt_fn = None
    chosen = Mock(return_value=None)
    monkeypatch.setattr(Settings, "choose", chosen)
    assert handle_slash("/options", ctx)
    chosen.assert_called_once()


def test_panel_cannot_push_the_divider_out_of_the_opening() -> None:
    output = FrameOutput(
        io.StringIO(), lambda: Size(rows=20, columns=92), term="xterm", enable_cpr=False
    )
    output.opening = "older message\n" * 10 + "last message\n"
    layout = choice_layout(Window(height=6), StatusInfo("demo"))
    screen = Screen()
    with (
        create_pipe_input() as pipe,
        set_app(Application[None](layout=layout, input=pipe, output=output)),
    ):
        layout.container.write_to_screen(
            screen, MouseHandlers(), WritePosition(0, 0, 92, 20), "", True, None
        )
    rows = ["".join(screen.data_buffer[y][x].char for x in range(92)).rstrip() for y in range(20)]
    assert rows[0] == "─" * 92
    assert "last message" in rows


def test_wrapped_usage_does_not_lose_the_warning_colour(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm")
    settings = Settings(
        StatusInfo("work"),
        tab="Usage",
        usage={"week": {"used": 9900000, "limit": 12000000, "resets_at": 1800000000}},
    )
    for columns in (18, 20, 24, 28, 40):
        view = settings.render(columns, 35)
        assert ("ansiyellow", "9.90M") in view
        assert ("ansiyellow", "82%") in view
        assert all(get_cwidth(line) <= columns for line in fragment_list_to_text(view).splitlines())


def test_tiny_kitty_prioritizes_recent_reply_over_banner() -> None:
    output = FrameOutput(
        io.StringIO(), lambda: Size(rows=5, columns=28), term="xterm-kitty", enable_cpr=False
    )
    output.history_rows = 3
    output.opening = "previous message\nanswer\nDone in 1s\n\n"
    layout = choice_layout(Window(height=0), StatusInfo("demo"))
    screen = Screen()
    with (
        create_pipe_input() as pipe,
        set_app(Application[None](layout=layout, input=pipe, output=output)),
    ):
        get_app().renderer.report_absolute_cursor_row(4)
        layout.container.write_to_screen(
            screen, MouseHandlers(), WritePosition(0, 0, 28, 2), "", True, None
        )
    rows = ["".join(screen.data_buffer[y][x].char for x in range(28)).rstrip() for y in range(5)]
    assert "Done in 1s" in rows
    assert rows[-2].startswith("\u276f")
    assert "Ask" in rows[-1]


@pytest.mark.parametrize(
    ("width", "height"), [(28, 14), (40, 18), (56, 18), (66, 18), (80, 24), (208, 45)]
)
def test_chat_scroll_keeps_update_in_header_and_gap_above_prompt(
    width: int, height: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.delenv("NO_COLOR", raising=False)
    output = FrameOutput(
        io.StringIO(), lambda: Size(rows=height, columns=width), term="xterm", enable_cpr=False
    )
    monkeypatch.setattr(build_info, "BUILD_NUMBER", 1446)
    monkeypatch.setattr(build_info, "BUILD_DATE", "14/12/2026")
    status = StatusInfo("demo", title="Notes", update_target="b1503")
    output.start_chat(status)
    console = TuiConsole(file=io.StringIO())
    console.frames = output
    console.commit("".join(f"row {n}\n" for n in range(100)))
    layout = choice_layout(Window(height=0), status)
    with (
        create_pipe_input() as pipe,
        set_app(Application[None](layout=layout, input=pipe, output=output)),
    ):
        for delta, last in [(0, 99), (5, 94), (-5, 99)]:
            get_app().render_counter += 1
            output.scroll(delta)
            screen = Screen()
            layout.container.write_to_screen(
                screen, MouseHandlers(), WritePosition(0, 0, width, height), "", True, None
            )
            rows = [
                "".join(screen.data_buffer[y][x].char for x in range(width)).rstrip()
                for y in range(height)
            ]
            assert "14/12/2026" not in rows[0]
            assert "restart to update" in rows[0]
            if width >= 56:
                assert "(b1446 > b1503)" in rows[0]
            if width >= 66:
                assert (
                    "Version: new version available, restart to update (b1446 > b1503)" in rows[0]
                )
            assert "ansiyellow" in screen.data_buffer[0][rows[0].index("restart")].style
            for y, label in enumerate(("Version:", "Model:", "Working Directory:")):
                assert "nodim" in screen.data_buffer[y][rows[y].index(label)].style
            assert "Version:" in rows[0]
            assert get_cwidth(rows[3]) == width
            assert rows[3] == "▁" * width
            assert f"row {last}" in rows
            if delta > 0:
                assert "Ctrl+End" in rows[-5]
                assert abs(len(rows[-5]) + len(rows[-5]) - len(rows[-5].lstrip()) - width) <= 1
            else:
                assert not rows[-5]
            assert "Notes" in rows[-4]
            assert rows[-3] == "\u276f"
            assert "Ask" in rows[-1]
    assert output.release_opening().count("row 99") == 1


def test_inline_approval_cannot_authorize_rows_hidden_by_the_prompt() -> None:
    output = Terminal()
    output.size = Size(rows=10, columns=60)
    menu = Menu(
        "Run shell command?",
        "first\nsecond\nthird\nfinal",
        [Choice("y", "Allow once", hotkey="y"), Choice("n", "Deny", hotkey="n")],
        1,
        TuiConsole(file=io.StringIO()),
        status=StatusInfo("project"),
    )
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        app = Application[str](
            layout=choice_layout(Window(height=1), menu.status),
            key_bindings=menu.bindings(),
            input=pipe,
            output=output,
        )
        pipe.send_text("y\rn")
        assert app.run() == "n"
    view = menu.render(80, 15)
    assert "[Y] Allow once" in fragment_list_to_text(view)
    assert ("nodim", "ENTER") in view
    assert ("nodim", "ESC") in view


def test_short_approval_shows_command_before_choices() -> None:
    output = Terminal()
    output.size = Size(rows=6, columns=28)
    menu = Menu(
        "Run shell command?",
        "printf example",
        [Choice("y", "Allow once", hotkey="y"), Choice("n", "Deny", hotkey="n")],
        1,
        TuiConsole(file=io.StringIO()),
        status=StatusInfo("project"),
    )
    with create_pipe_input() as pipe, set_app(Application[None](input=pipe, output=output)):
        text = fragment_list_to_text(menu.view())
    assert "printf example" in text
    assert "[N] Deny" in text
    assert len(text.splitlines()) <= 4


@pytest.mark.parametrize(
    ("command", "section"),
    [("/config", "Config"), ("/options", "Config"), ("/usage", "Usage"), ("/status", "Status")],
)
def test_section_commands_open_on_heading(
    command: str, section: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = Mock()
    ctx.console = TuiConsole(file=io.StringIO(), force_terminal=True)
    ctx.status = StatusInfo("demo")
    ctx.prompt_fn = None
    opened = []

    def capture(panel: Settings) -> None:
        opened.append((panel.tab, panel.heading))

    monkeypatch.setattr(Settings, "choose", capture)
    assert handle_slash(command, ctx)
    assert opened == [(section, True)]


@pytest.mark.parametrize("width", [20, 40, 80, 208])
def test_config_search_box_keeps_its_edges_and_query(
    width: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm")
    panel = Settings(StatusInfo("demo"), heading=True)
    for query in ("", "wake", "資料" * 40):
        panel.query = query
        panel.searching = bool(query)
        view = panel.render(width, 24)
        rows = fragment_list_to_text(view).splitlines()
        top = next(i for i, line in enumerate(rows) if "╭" in line)
        border, field, bottom = rows[top : top + 3]
        assert border.endswith("╮")
        assert field.strip().startswith("│ / ")
        assert field.endswith("│")
        assert bottom.endswith("╯")
        assert get_cwidth(border) == get_cwidth(field) == get_cwidth(bottom) <= width
        if query:
            assert "▏" in field
            assert any("ansicyan" in style for style, value, *_ in view if "╭" in value)
        elif width >= 40:
            assert "Search settings" in field


def test_short_config_keeps_active_search_visible() -> None:
    panel = Settings(StatusInfo("demo"), searching=True, query="wake")
    for width in (28, 40, 80):
        rows = fragment_list_to_text(panel.render(width, 3)).splitlines()
        assert len(rows) == 3
        assert "│ / wake▏" in rows[0]
        assert "Wake listening" in rows[1]
        assert "ESC" in rows[2]


def test_resume_columns_align_and_keep_selected_session_visible() -> None:
    choices = [
        Choice(
            f"abcd{i:08}",
            f"Session {i} 資料",
            hint=f"{i + 1},234 tokens",
            last_active="14/12/2026  7:45 PM",
        )
        for i in range(12)
    ]
    menu = Menu("Resume session", "", choices, 11, TuiConsole(file=io.StringIO()))
    for width, height in ((28, 3), (40, 10), (54, 16), (80, 15), (208, 22)):
        rows = fragment_list_to_text(menu.render(width, height)).splitlines()
        assert len(rows) <= height
        assert all(get_cwidth(row) <= width for row in rows)
        text = "\n".join(rows)
        assert "abcd" not in text
        assert "\u276f Session 11" in text
        assert "7:45 PM" in text
        assert "12,234 tokens" in text
        if width >= 54:
            assert "Last active" in rows[0]
            assert "Context" in rows[0]
            assert (
                len({get_cwidth(row.split("14/12/2026")[0]) for row in rows if "14/12/2026" in row})
                == 1
            )


def test_scroll_reaches_oldest_wrapped_line_after_shrink() -> None:
    size = Size(rows=19, columns=100)
    output = FrameOutput(io.StringIO(), lambda: size, term="xterm", enable_cpr=False)
    output.start_chat(StatusInfo("work"))
    console = TuiConsole(file=io.StringIO())
    console.frames = output
    original = "".join(f"\x1b[1m{digit * 90}\x1b[0m\n" for digit in "123456")
    console.commit(original)
    layout = choice_layout(Window(height=0), output.status)
    with (
        create_pipe_input() as pipe,
        set_app(Application[None](layout=layout, input=pipe, output=output)),
    ):
        for width, scroll, expected in [
            (100, 0, "1"),
            (30, 0, "6"),
            (30, 10, "1"),
            (30, -10, "6"),
            (100, 0, "1"),
        ]:
            size = Size(rows=19, columns=width)
            output.scroll(scroll)
            get_app().render_counter += 1
            screen = Screen()
            layout.container.write_to_screen(
                screen, MouseHandlers(), WritePosition(0, 0, width, 19), "", True, None
            )
            rows = [
                "".join(screen.data_buffer[y][x].char for x in range(width)).strip()
                for y in range(4, 14)
            ]
            assert expected * min(width, 90) in rows
            if width == 30 and scroll > 0:
                assert rows[:4] == ["", *(["1" * 30] * 3)]
                assert "bold" in screen.data_buffer[5][0].style
    assert output.release_opening() == "\n" + original


def test_scroll_pins_the_prompt_for_the_visible_answer_without_copying_history() -> None:
    width = 56
    output = FrameOutput(
        io.StringIO(), lambda: Size(rows=18, columns=width), term="xterm", enable_cpr=False
    )
    output.start_chat(StatusInfo("demo"))
    console = TuiConsole(file=io.StringIO(), force_terminal=False)
    console.frames = output
    for prompt in ("First question", "Second question"):
        print_prompt(console, prompt)
        console.commit("".join(f"line {n}\n" for n in range(10)))
    output.show_history(5)
    assert "question" not in (output.opening or "")
    for offset, question in [(2, "Second question"), (13, "First question")]:
        output.offset = offset
        output.show_history(5)
        rows = (output.opening or "").splitlines()
        assert len(rows) == 5
        assert rows[0].endswith(question)
        assert rows[-1] == "line 7"
    width = 12
    output.show_history(5)
    assert "First" in (output.opening or "").splitlines()[0]
    output.scroll(100)
    output.show_history(5)
    assert (output.opening or "").count("First") == 1
    history = output.release_opening()
    assert history.count("First question") == history.count("Second question") == 1


@pytest.mark.parametrize("entry", ["/help", "! echo notes", "!"])
def test_scrolling_command_output_does_not_pin_an_unrelated_question(
    tmp_path: Path, entry: str
) -> None:
    output = FrameOutput(
        io.StringIO(), lambda: Size(rows=18, columns=52), term="xterm", enable_cpr=False
    )
    status = StatusInfo("demo")
    output.start_chat(status)
    console = TuiConsole(file=io.StringIO())
    console.frames = output
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        view = Composer(
            tmp_path, status, on_cycle_mode=lambda: PermissionMode.ASK, console=console
        ).viewport
        view.commit_input("Coffee question")
        console.commit("Answer\n")
        view.commit_input(entry)
        console.commit("details\n" * 12)
        output.show_history(5)
        output.scroll(2)
        output.show_history(5)
        assert (output.opening or "").splitlines()[0] == ("\u276f !" if entry == "!" else "details")


@pytest.mark.parametrize(
    ("width", "preview", "draft"),
    [(18, "", ""), (52, "Text", ""), (82, "", "more"), (120, "More", "")],
)
def test_busy_context_stays_visible(
    width: int, preview: str, draft: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = Terminal()
    output.size = Size(rows=22, columns=width)
    monkeypatch.setattr(activity, "create_output", lambda **_kwargs: output)
    status = StatusInfo(
        "sample", context_pct=37, resources=(("CPU", 28), ("RAM", 57)), ci="running"
    )
    buffer = Buffer()
    buffer.text = draft
    frame = (preview, "Working", "4s · step 2 · 456 tokens · ~63 TPS", draft)
    display = activity.Activity(
        lambda: frame, lambda _: None, status=status, buffer=buffer, followups=FollowUps(status)
    )
    seen = []

    def capture() -> bool:
        screen = get_app().renderer.last_rendered_screen
        assert screen is not None
        last = screen.data_buffer[output.size.rows - 1]
        seen.append("".join(last[x].char for x in range(width)).rstrip())
        return True

    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        display.display(io.StringIO(), capture)
    assert seen[0].startswith("ESC")
    assert "CTX 37%" in seen[0]
    if width == 120:
        assert "CPU 28%" in seen[0]
        assert "456 tokens" in seen[0]
    if draft:
        assert "ENTER" in seen[0]


def test_short_approval_keeps_all_choices_visible() -> None:
    output = Terminal()
    output.size = Size(rows=12, columns=42)
    menu = Menu(
        "Access a path outside this project?",
        "Folder " + "a long name " * 18,
        [
            Choice("y", "Allow once", hotkey="y"),
            Choice("a", "Allow folder", hotkey="a"),
            Choice("n", "Deny", hotkey="n"),
        ],
        2,
        TuiConsole(file=io.StringIO()),
        status=StatusInfo("project"),
    )
    with create_pipe_input() as pipe, set_app(Application[None](input=pipe, output=output)):
        text = fragment_list_to_text(menu.view())
    assert "[Y] Allow once" in text
    assert "[A] Allow folder" in text
    assert "[N] Deny" in text
    assert "PGUP/PGDN" in text
    assert "↑↓" in text
    assert "ENTER" in text


@pytest.mark.parametrize("height", [11, 12, 13, 14, 15, 16])
def test_approval_with_live_banner_keeps_choices(height: int) -> None:
    output = FrameOutput(
        io.StringIO(), lambda: Size(rows=height, columns=42), term="xterm-kitty", enable_cpr=False
    )
    status = StatusInfo("project")
    output.start_chat(status)
    menu = Menu(
        "Approve change?",
        "Details " * 40,
        [
            Choice("y", "Allow once", hotkey="y"),
            Choice("a", "Allow folder", hotkey="a"),
            Choice("n", "Deny", hotkey="n"),
        ],
        2,
        TuiConsole(file=io.StringIO()),
        status=status,
    )
    layout = choice_layout(
        Window(FormattedTextControl(menu.view), wrap_lines=False), status, approval=True
    )
    screen = Screen()
    with (
        create_pipe_input() as pipe,
        set_app(Application[None](layout=layout, input=pipe, output=output)),
    ):
        layout.container.write_to_screen(
            screen, MouseHandlers(), WritePosition(0, 0, 42, height), "", True, None
        )
    text = "\n".join(
        "".join(screen.data_buffer[y][x].char for x in range(42)) for y in range(height)
    )
    for name in ("Approve change?", "[Y] Allow once", "[A] Allow folder", "[N] Deny", "PGUP/PGDN"):
        assert name in text


def test_untitled_session_choices_are_distinguishable(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = Mock()
    ctx.sessions.list_sessions.return_value = [
        Mock(session_id=key, title="", last_active_at=lambda _: "12:00")
        for key in ("a123456789ab", "b123456789ab")
    ]
    ctx.sessions.context_size.return_value = 65
    picker = Mock(return_value=None)
    monkeypatch.setattr("jarvis.tui.slash.pick_one", picker)
    assert handle_slash("/resume", ctx)
    first, second = picker.call_args.args[1]
    assert first.label != second.label


def test_stream_redraw_with_wheel_and_jump_preserves_draft(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TERM", "xterm")
    status = StatusInfo("work")
    output = FrameOutput(
        io.StringIO(), lambda: Size(rows=19, columns=70), term="xterm", enable_cpr=False
    )
    output.start_chat(status)
    console = TuiConsole(file=io.StringIO(), force_terminal=True)
    console.frames = output
    print_prompt(console, "A question")
    words = [f"Item {i}" for i in range(40)]
    draft = Buffer()
    draft.insert_text("preserve me")
    panel = activity.Activity(
        lambda: ("\n\n".join(words), "Writing", "", draft.text),
        lambda _: None,
        status=status,
        buffer=draft,
    )
    seen = []

    def check() -> bool:
        app = get_app()
        if app.is_done:
            return True
        screen = app.renderer.last_rendered_screen
        assert screen
        rows = [
            "".join(screen.data_buffer[y][x].char for x in range(70)).strip() for y in range(19)
        ]
        seen.append(rows)
        if len(seen) == 1:
            pipe.send_text("\x1b[<64;7;8M")
        elif len(seen) == 2:
            words.extend(["extra", "last"])
        elif len(seen) == 3:
            pipe.send_text("\x1b[1;5F")
        return len(seen) >= 4

    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        panel.display(io.StringIO(), check)
    assert "Item 39" in seen[0]
    assert "Jump to bottom (Ctrl+End) ↓" in seen[1][-5]
    assert seen[1][4:-5] == seen[2][4:-5]
    assert not seen[3][-5]
    assert "last" in seen[3]
    assert draft.text == "preserve me"


@pytest.mark.parametrize("live", [True, False])
def test_reflow_keeps_first_visible_words_in_long_paragraph(tmp_path: Path, *, live: bool) -> None:
    width = 90
    status = StatusInfo("project")
    output = FrameOutput(io.StringIO(), lambda: Size(rows=20, columns=width), term="xterm")
    output.start_chat(status)
    console = TuiConsole(file=io.StringIO(), force_terminal=False)
    console.frames = output
    words = " ".join(
        f"Row{n:03}  Station forecast measured in millimeters according to the seasonal table."
        for n in range(100)
    )
    print_prompt(console, "Review the station history.")
    console.print()
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        composer = Composer(tmp_path, status, on_cycle_mode=lambda: status.mode, console=console)
        if not live:
            composer.viewport.show_reply(reply_turn(words, "", links=False, clock=""))
        anchor = ""
        for width in [90, *([54, 132, 90] * 5)]:
            if live:
                output.stream_rows = [line + "\n" for line in preview_lines(words, width, "")]
            output.show_history(8)
            if not anchor:
                output.scroll(66)
                output.show_history(8)
                anchor = re.findall(r"Row\d+", output.opening or "")[0]
            else:
                assert anchor
                assert anchor in "\n".join((output.opening or "").splitlines()[:4])
                assert output.offset > 0


def test_live_resize_uses_one_width_for_preview_and_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    width = 54
    status = StatusInfo("work")
    output = FrameOutput(
        io.StringIO(), lambda: Size(rows=22, columns=width), term="xterm", enable_cpr=False
    )
    output.start_chat(status)
    sizes = []

    def resize(text: str, columns: int, clock: str) -> list[str]:
        nonlocal width
        sizes.append(columns)
        width = 132
        return preview_lines(text, columns, clock)

    monkeypatch.setattr(activity, "preview_lines", resize)
    panel = activity.Activity(
        lambda: ("Example " * 700, "Writing", "", ""),
        lambda _: None,
        status=status,
        buffer=Buffer(),
    )
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        panel.display(io.StringIO(), lambda: True)
    assert sizes[0] == output.wrap_width


@pytest.mark.parametrize("samples", [500, 640])
def test_resize_does_not_resume_following_without_a_scroll(samples: int) -> None:
    width = 90
    output = FrameOutput(io.StringIO(), lambda: Size(rows=22, columns=width), term="xterm")
    output.start_chat(StatusInfo("work"))
    text = " ".join(f"Sample {i:03}" for i in range(samples))
    output.stream_rows = [s + "\n" for s in preview_lines(text, width, "")]
    output.show_history(12)
    output.scroll(27)
    output.show_history(12)
    before = output.opening
    for width, height in [(180, 34), (90, 12)]:
        output.stream_rows = [s + "\n" for s in preview_lines(text, width, "")]
        output.show_history(height)
    assert output.offset == 27
    assert output.opening == before


def test_jump_while_all_rows_fit_clears_resize_anchor() -> None:
    output = FrameOutput(io.StringIO(), lambda: Size(rows=30, columns=80), term="xterm")
    output.start_chat(StatusInfo("work"))
    output.stream_rows = [f"line {i}\n" for i in range(20)]
    output.show_history(10)
    output.scroll(5)
    output.show_history(30)
    output.jump_to_bottom()
    output.show_history(10)
    assert output.offset == 0
    assert "line 19" in (output.opening or "")


@pytest.mark.parametrize("finish_width", [54, 132])
@pytest.mark.parametrize("during", [False, True])
@pytest.mark.parametrize("paragraph_scroll", [0, 51, 52])
def test_resize_at_stream_completion_preserves_exact_rows(
    tmp_path: Path, finish_width: int, *, during: bool, paragraph_scroll: int
) -> None:
    width = 90
    status = StatusInfo("work")
    output = FrameOutput(io.StringIO(), lambda: Size(rows=24, columns=width), term="xterm")
    output.start_chat(status)
    console = TuiConsole(file=io.StringIO(), force_terminal=False)
    console.frames = output
    words = " ".join(
        f"Passage {i:04} about the annual report for the accounting department." for i in range(150)
    )
    if paragraph_scroll:
        words = "\n\n".join(f"Paragraph {i:04}" for i in range(100))
    print_prompt(console, "Summarize this")
    console.print()
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        composer = Composer(tmp_path, status, on_cycle_mode=lambda: status.mode, console=console)
        output.stream_rows = [line + "\n" for line in preview_lines(words, width, "")]
        output.show_history(14)
        output.scroll(paragraph_scroll or 52)
        output.show_history(14)
        original = output.opening
        width = finish_width
        if during:
            output.stream_rows = [line + "\n" for line in preview_lines(words, width, "")]
            output.show_history(14)
        output.stream_rows = []
        composer.viewport.show_reply(reply_turn(words, "", links=False, clock=""))
        output.show_history(14)
        width = 90
        output.show_history(14)
        assert output.opening == original
