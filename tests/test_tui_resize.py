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
from prompt_toolkit.buffer import CompletionState
from prompt_toolkit.completion import Completion
from prompt_toolkit.data_structures import Size
from prompt_toolkit.document import Document
from prompt_toolkit.formatted_text import fragment_list_to_text
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.utils import get_cwidth
from rich.table import Table

from jarvis.client import trust
from jarvis.tui import activity
from jarvis.tui import app as terminal_app
from jarvis.tui.composer import SLASH_COMMANDS, Composer
from jarvis.tui.console import TuiConsole
from jarvis.tui.footer import StatusInfo
from jarvis.tui.live import TurnRunner
from jarvis.tui.modes import PermissionMode
from jarvis.tui.picker import Choice, Menu
from jarvis.tui.settings import Settings
from jarvis.tui.slash import handle_slash
from jarvis.tui.viewport import fit, suggestions, title_rule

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
    assert output.written.getvalue().count("/help") == 1
    assert "Jarvis" in output.written.getvalue().splitlines()[0]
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
    assert get_cwidth(fit("字字字", 4)) <= 4
    assert fit("unsafe\nname", 20) == "unsafe name"
    assert not fit("no room", 0)


def test_approval_paging_resets_on_expansion() -> None:
    subtitle = "echo " + "abcdefgh " * 12 + "last"
    menu = Menu("Command?", subtitle, [Choice("n", "Deny")], 0, TuiConsole(file=io.StringIO()))
    small = fragment_list_to_text(menu.render(25, 5))
    assert "Deny" in small
    assert "PgDn" in small
    menu.offset = 10
    assert "last" in fragment_list_to_text(menu.render(25, 5))
    full = fragment_list_to_text(menu.render(140, 15))
    assert "Command?" in full
    assert subtitle in full
    assert menu.offset == 0


@pytest.mark.parametrize(
    ("keys", "expected"), [("/eff\r", "/effort"), ("\x1b[A\r", "/usage"), ("/zz\x7f\x03", None)]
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
    assert re.search(r"\n\n\u276f You  \d\d:\d\d\n  some words\n", out.getvalue())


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
        assert "Esc" in rows[-1]
        assert rows[-2] == "─" * width
        assert rows[-3] == "\u276f next draft"
        assert rows[-4] == "─" * width
        assert "last" in rows[-5]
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
        "Settings",
        "Status",
        "Config",
        "Usage",
        "Tier T1",
        "28%",
        "1.00M",
        "Resets",
        "Weekly",
        "Uploads",
        "Downloads",
        "█",
        "Esc",
    ):
        assert word in text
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
                    assert "Tier T1" in text if panel.tab == "Usage" else "Tier T1" not in text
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
    assert "Ctrl+C" in line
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
    assert re.fullmatch(r"\u276f You  \d\d:\d\d\n  draft\n", out.getvalue())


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
        visible.extend(
            "".join(screen.data_buffer[y][x].char for x in range(output.size.columns)).rstrip()
            for y in range(output.size.rows)
        )
        return True

    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        display.display(io.StringIO(), ready)
    assert "Esc" in visible[-1]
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


def test_prompt_pinned_to_the_bottom_of_the_available_area(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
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
                first.append(screen.get_cursor_position(current.layout.current_window).y)
                pipe.send_text("\r")

        composer.viewport.session.app.after_render += capture
        assert composer.prompt(prefill="draft") == "draft"
    assert first == [output.get_rows_below_cursor_position() - 3]


def test_kitty_marks_only_the_live_prompt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TERM", "xterm-kitty")
    output = Terminal()
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        composer = Composer(
            tmp_path, StatusInfo("project"), on_cycle_mode=lambda: PermissionMode.ASK
        )
        pipe.send_text("message\r")
        assert composer.prompt() == "message"
    text = output.written.getvalue()
    assert text.index("/help") < text.index("\x1b]133;A") < text.index("\u276f")
    assert "\x1b[?1049h" not in text


@pytest.mark.parametrize(
    ("keys", "command"), [("\x1b[F\r", "/usage"), ("\x1b[F\x1b[H\r", "/effort")]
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
