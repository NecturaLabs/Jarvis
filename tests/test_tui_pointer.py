"""Drive the live terminal with mouse events at rendered cell coordinates."""

from __future__ import annotations

import io
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest
from prompt_toolkit.application import Application, get_app
from prompt_toolkit.application.current import create_app_session, set_app
from prompt_toolkit.data_structures import Point, Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.layout import Window
from prompt_toolkit.layout.mouse_handlers import MouseHandlers
from prompt_toolkit.layout.screen import Screen, WritePosition
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType
from prompt_toolkit.output import ColorDepth

from jarvis.client import gate
from jarvis.tui.console import TuiConsole
from jarvis.tui.footer import StatusInfo
from jarvis.tui.frames import FrameOutput
from jarvis.tui.transcript import print_prompt, reply_turn, user_turn
from jarvis.tui.viewport import choice_layout, input_style

if TYPE_CHECKING:
    from collections.abc import Iterator


class View:
    def __init__(self) -> None:
        self.size = Size(rows=24, columns=60)
        self.output = FrameOutput(io.StringIO(), lambda: self.size, term="xterm", enable_cpr=False)
        self.status = StatusInfo("fixture", title="Notes")
        self.output.start_chat(self.status)
        self.console = TuiConsole(file=io.StringIO(), force_terminal=True)
        self.console.frames = self.output
        self.layout = choice_layout(Window(height=0), self.status)

    def paint(self) -> list[str]:
        get_app().render_counter += 1
        self.screen = Screen()
        self.handlers = MouseHandlers()
        height, width = self.size
        self.layout.container.write_to_screen(
            self.screen, self.handlers, WritePosition(0, 0, width, height), "", True, None
        )
        return [
            "".join(self.screen.data_buffer[y][x].char for x in range(width)).rstrip()
            for y in range(height)
        ]

    def mouse(self, kind: MouseEventType, x: int, y: int) -> None:
        self.handlers.mouse_handlers[y][x](
            MouseEvent(Point(x=x, y=y), kind, MouseButton.LEFT, frozenset())
        )

    def click(self, x: int, y: int) -> None:
        self.mouse(MouseEventType.MOUSE_DOWN, x, y)
        self.mouse(MouseEventType.MOUSE_UP, x, y)


@pytest.fixture
def view(monkeypatch: pytest.MonkeyPatch) -> Iterator[View]:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm")
    ui = View()
    with (
        create_pipe_input() as pipe,
        set_app(Application[None](input=pipe, output=ui.output, layout=ui.layout)),
    ):
        yield ui


def test_click_markdown_and_literal_urls_after_wrap(
    view: View, monkeypatch: pytest.MonkeyPatch
) -> None:
    visit = Mock(return_value=True)
    monkeypatch.setattr(gate, "open_web_link", visit)
    address = "https://example.org/notes/lesson"
    view.console.print(
        reply_turn(f"Read [Documentation]({address}) and {address}.", "", links=True, clock="")
    )
    rows = view.paint()
    y = next(i for i, r in enumerate(rows) if "Documentation" in r)
    view.click(rows[y].index("Document"), y)
    visit.assert_called_once_with(address)
    view.size = Size(rows=24, columns=30)
    rows = view.paint()
    y = next(i for i, r in enumerate(rows) if "lesson" in r)
    view.click(rows[y].index("lesson"), y)
    assert visit.call_args_list[-1].args == (address,)
    assert visit.call_count == 2


def test_drag_over_link_copies_visible_text_and_shows_count(
    view: View, monkeypatch: pytest.MonkeyPatch
) -> None:
    visit, copy = Mock(), Mock(return_value=True)
    monkeypatch.setattr(gate, "open_web_link", visit)
    monkeypatch.setattr(gate, "copy_selection", copy)
    view.console.print(reply_turn("[Guide](https://example.org) notes", "", links=True, clock=""))
    view.console.commit("next line\n")
    rows = view.paint()
    y = next(i for i, r in enumerate(rows) if "Guide" in r)
    view.mouse(MouseEventType.MOUSE_DOWN, 2, y)
    view.mouse(MouseEventType.MOUSE_MOVE, 3, y + 1)
    view.paint()
    assert "class:selected" in view.screen.data_buffer[y][2].style
    view.mouse(MouseEventType.MOUSE_UP, 3, y + 1)
    visit.assert_not_called()
    copy.assert_called_once_with("Guide notes\nnext")
    rows = view.paint()
    assert "Copied 16 chars to clipboard" in rows[-5]
    assert "Notes" in rows[-4]
    assert "class:selected" in view.screen.data_buffer[y][2].style
    view.click(0, y)
    view.paint()
    assert "class:selected" not in view.screen.data_buffer[y][2].style


def test_reverse_drag_and_notice_expiry(view: View, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = Mock()
    clock.monotonic.return_value = 5
    monkeypatch.setattr("jarvis.tui.pointer.time", clock)
    copy = Mock(return_value=True)
    monkeypatch.setattr(gate, "copy_selection", copy)
    view.console.commit("abc字\n")
    rows = view.paint()
    y = next(i for i, r in enumerate(rows) if "abc" in r)
    view.mouse(MouseEventType.MOUSE_DOWN, 4, y)
    view.mouse(MouseEventType.MOUSE_UP, 1, y)
    copy.assert_called_once_with("bc字")
    clock.monotonic.return_value = 7.9
    assert "Copied 3 chars" in view.paint()[-5]
    clock.monotonic.return_value = 8
    assert not view.paint()[-5]


@pytest.mark.parametrize(
    "url",
    [
        "file:///tmp/x",
        "javascript:alert(1)",
        "https://user@example.org",
        "https://example.org:99999",
        "https://example.org/\n",
        "https://a\\b",
    ],
)
def test_refuses_non_web_and_ambiguous_links(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    launch = Mock()
    monkeypatch.setattr("subprocess.Popen", launch)
    assert not gate.open_web_link(url)
    launch.assert_not_called()


def test_no_divider_when_menu_touches_the_banner(view: View) -> None:
    view.console.commit("\u276f /config\n")
    view.size = Size(rows=14, columns=60)
    view.layout = choice_layout(Window(height=7), view.status, settings=True)
    rows = view.paint()
    assert "Working Directory" in rows[2]
    assert not rows[3]


def test_click_keeps_balanced_parentheses(view: View, monkeypatch: pytest.MonkeyPatch) -> None:
    visit = Mock(return_value=True)
    monkeypatch.setattr(gate, "open_web_link", visit)
    url = "https://example.org/wiki/Foo_(bar)"
    view.console.print(reply_turn(f"See ({url}).", "", links=True, clock=""))
    rows = view.paint()
    y = next(i for i, row in enumerate(rows) if "example" in row)
    view.click(rows[y].index("example"), y)
    visit.assert_called_once_with(url)


def test_small_terminal_shows_copy_above_title(view: View, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gate, "copy_selection", Mock(return_value=True))
    view.size = Size(rows=8, columns=60)
    view.console.commit("copy this\n")
    rows = view.paint()
    y = next(i for i, row in enumerate(rows) if "copy" in row)
    view.mouse(MouseEventType.MOUSE_DOWN, 0, y)
    view.mouse(MouseEventType.MOUSE_UP, 3, y)
    rows = view.paint()
    assert "Copied 4 chars" in rows[-5]
    assert "Notes" in rows[-4]


def test_click_never_opens_disguised_address(view: View, monkeypatch: pytest.MonkeyPatch) -> None:
    launch = Mock()
    monkeypatch.setattr("subprocess.Popen", launch)
    view.console.print(
        reply_turn("[https://example.org](http://127.0.0.1:8080/sample)", "", links=True, clock="")
    )
    rows = view.paint()
    y = next(i for i, row in enumerate(rows) if "example" in row)
    view.click(rows[y].index("example"), y)
    assert all(call.args[0][-1] == "https://example.org" for call in launch.call_args_list)


@pytest.mark.parametrize("plain", [False, True])
def test_long_url_retains_its_target_across_rich_wrapping(
    view: View, monkeypatch: pytest.MonkeyPatch, plain: bool
) -> None:
    visit = Mock(return_value=True)
    monkeypatch.setattr(gate, "open_web_link", visit)
    if plain:
        monkeypatch.setenv("NO_COLOR", "1")
        view.console = TuiConsole(file=io.StringIO(), force_terminal=True)
        view.console.frames = view.output
    address = "https://example.org/" + "word-" * 21 + "end"
    view.console.print(user_turn(address))
    view.console.print(reply_turn(address, "", links=True, clock=""))
    rows = view.paint()
    for i, row in enumerate(rows):
        if "https" in row or "end" in row:
            view.click(row.index("https" if "https" in row else "end"), i)
    assert [c.args[0] for c in visit.call_args_list] == [address] * 4


@pytest.mark.parametrize(
    ("label", "target"),
    [("example.org", "https://example.net/path"), ("Docs", "https://foo.internal")],
)
def test_hidden_link_shows_actual_destination(view: View, label: str, target: str) -> None:
    view.console.print(reply_turn(f"[{label}]({target})", "", links=True, clock=""))
    assert target in "\n".join(view.paint())


def test_copy_notice_preserves_a_full_short_page(
    view: View, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate, "copy_selection", Mock(return_value=True))
    view.size = Size(rows=8, columns=60)
    view.console.commit("line\n" * 15)
    rows = view.paint()
    y = max(i for i, row in enumerate(rows) if "line" in row)
    view.mouse(MouseEventType.MOUSE_DOWN, 0, y)
    view.mouse(MouseEventType.MOUSE_UP, 2, y)
    view.paint()
    assert "class:selected" in view.screen.data_buffer[y][1].style


def test_tool_text_never_becomes_a_browser_target(
    view: View, monkeypatch: pytest.MonkeyPatch
) -> None:
    visit = Mock(return_value=True)
    monkeypatch.setattr(gate, "open_web_link", visit)
    view.console.commit("✓ Bash (curl http://127.0.0.1:8000/se…)\n")
    rows = view.paint()
    y = next(i for i, row in enumerate(rows) if "http" in row)
    view.click(rows[y].index("http"), y)
    visit.assert_not_called()


def test_question_band_covers_wrapped_and_pinned_prompts(view: View) -> None:
    print_prompt(view.console, "Question " * 12)
    view.console.commit("answer\n")
    rows = view.paint()
    first = next(i for i, line in enumerate(rows) if "Question" in line)
    for y in (first, first + 1):
        assert "class:question" in view.screen.data_buffer[y][58].style
    assert "class:question" not in view.screen.data_buffer[first + 2][0].style
    view.console.commit("more\n" * 24)
    view.paint()
    view.output.scroll(1)
    rows = view.paint()
    pinned = next(i for i, line in enumerate(rows) if "Question" in line)
    assert "class:question" in view.screen.data_buffer[pinned][58].style


def test_click_expands_just_one_tool_group(view: View) -> None:
    for title in ("first", "second"):
        view.console.responsive(lambda title=title: title, foldable=True)
    rows = view.paint()
    first = rows.index("first")
    view.click(2, first)
    assert view.output.detail_open(0)
    assert not view.output.detail_open(1)
    view.click(2, first)
    assert not view.output.detail_open(0)


def test_toggle_earlier_groups_keeps_reading_position(view: View) -> None:
    view.console.responsive(
        lambda: "detail\n" * 15 if view.output.detail_open(0) else "one group", foldable=True
    )
    view.console.commit("".join(f"line {i}\n" for i in range(60)))
    view.paint()
    view.output.scroll(10)
    before = view.paint()
    view.output.toggle_details()
    assert view.paint() == before


@pytest.mark.parametrize(
    ("depth", "shade"),
    [
        (ColorDepth.TRUE_COLOR, "1e1e2e"),
        (ColorDepth.DEPTH_8_BIT, "1c1c1c"),
        (ColorDepth.DEPTH_4_BIT, "ansiblack"),
    ],
)
def test_question_band_stays_dark(view: View, depth: ColorDepth, shade: str) -> None:
    view.output.default_color_depth = depth
    print_prompt(view.console, "Prompt")
    rows = view.paint()
    row = next(i for i, line in enumerate(rows) if "Prompt" in line)
    with create_app_session(output=view.output):
        palette = input_style()
    style = palette.get_attrs_for_style_str(view.screen.data_buffer[row][3].style)
    assert style.bgcolor == shade
    assert style.color == "ansiwhite"


def test_click_above_history_cannot_toggle_invisible_group(view: View) -> None:
    view.console.responsive(lambda: "summary", foldable=True)
    view.console.commit("item\n" * 15)
    view.paint()
    assert view.output.page_start == 2
    view.click(1, view.output.pointer.top - 2)
    assert not view.output.detail_open(0)


def test_exit_uses_current_width_and_group_state(view: View) -> None:
    view.console.responsive(
        lambda: "details" if view.output.detail_open(0) else "summary", foldable=True
    )
    view.output.toggle_details()
    view.paint()
    assert "details" in view.output.release_opening()


def test_copy_feedback_while_scrolled_keeps_jump_hint(
    view: View, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate, "copy_selection", lambda _: False)
    view.console.commit("sample text\n" * 30)
    view.paint()
    view.output.scroll(5)
    view.paint()
    view.mouse(MouseEventType.MOUSE_DOWN, 0, 7)
    view.mouse(MouseEventType.MOUSE_MOVE, 5, 7)
    view.mouse(MouseEventType.MOUSE_UP, 5, 7)
    rows = view.paint()
    assert "Clipboard unavailable" in rows[-4]
    assert "Jump to bottom" in rows[-5]


def test_narrow_prompt_reflows_in_native_history_after_growing(view: View) -> None:
    view.size = Size(rows=20, columns=23)
    question = "Review the project and explain how the application works"
    print_prompt(view.console, question)
    view.paint()
    view.size = Size(rows=20, columns=115)
    assert any(question in line for line in view.paint())
    assert question in view.output.release_opening()
