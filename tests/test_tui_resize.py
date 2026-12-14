"""Resize a running editor and its transient panels without a display or real audio."""

from __future__ import annotations

import asyncio
import io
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

from jarvis.tui import activity
from jarvis.tui.composer import Composer
from jarvis.tui.console import TuiConsole
from jarvis.tui.footer import StatusInfo
from jarvis.tui.live import TurnRunner
from jarvis.tui.modes import PermissionMode
from jarvis.tui.picker import Choice, Menu
from jarvis.tui.settings import Settings
from jarvis.tui.viewport import fit, suggestions

if TYPE_CHECKING:
    from pathlib import Path


class Terminal(DummyOutput):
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
        assert "Ask" in rows[-1]
        assert rows[-2] == "─" * (22 if len(rows) == 8 else 96)
        assert sum("\u276f" in line for line in rows) == 1
    assert "Jarvis" in screens[2][0]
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
        composer.viewport.commit_reply()
    assert out.getvalue().count("recent answer") == 1
    assert out.getvalue().count("some words") == 1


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
    for rows in screens:
        assert "Esc" in rows[-4]
        assert "next draft" in rows[-2]
        assert "last" in "".join(rows[:-4])
