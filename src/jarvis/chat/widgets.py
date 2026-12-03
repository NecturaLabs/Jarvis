"""The chat window's pieces: transcript entries, replies in Markdown, the input and the toolbar.

Every colour is a terminal colour name (`ansi_*` in CSS, plain names in Rich styles), so the window
takes the terminal's palette and with it the Omarchy theme. Colour only repeats what words and
marks say, and nothing is drawn on black: Omarchy's terminals make colour 0 the background, so
structure comes from marks, rules and spacing instead of shaded bands. Cyan is the one accent: the
caret, the owner's requests, and the option the keyboard is on.
"""

import re
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, ClassVar, Protocol, TypedDict, Unpack, cast, override
from urllib.parse import urlsplit

from PIL import Image as PillowImage
from rich import box
from rich.cells import cell_len
from rich.console import Group
from rich.measure import Measurement
from rich.panel import Panel
from rich.table import Table
from rich.text import Text
from textual import events  # ruff: ignore[typing-only-third-party-import] - Textual reads handler annotations
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.widgets import Markdown, OptionList, Static, TextArea

# Textual exports no public way to change how a list is numbered, so these two come from its
# private module; tests/test_chat.py checks the numbers, and would catch a Textual change.
from textual.widgets._markdown import (  # ruff: ignore[import-private-name] - see above
    MarkdownBullet,
    MarkdownOrderedList,
)
from textual.widgets.option_list import Option
from textual_image.widget import Image

from jarvis.activity import clock_time
from jarvis.sysinfo import in_unit

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from datetime import datetime
    from pathlib import Path

    from rich.console import Console, ConsoleOptions, RenderableType, RenderResult
    from textual.app import ComposeResult
    from textual.widget import Widget
    from textual.widgets.markdown import MarkdownBlock

    from jarvis.activity import Shown
    from jarvis.agent import ContextUse
    from jarvis.chat.project import Project
    from jarvis.sysinfo import Stats, TemperatureUnit
    from jarvis.todos import Todo

DOT = "\N{BLACK CIRCLE}"  # a step or a reply
CHEVRON = "\N{HEAVY RIGHT-POINTING ANGLE QUOTATION MARK ORNAMENT}"  # the input, a request, a choice
ACCENT = "cyan"
ELBOW = "\N{DENTISTRY SYMBOL LIGHT VERTICAL AND BOTTOM RIGHT}"  # a result under its step
STAR = "\N{TEARDROP-SPOKED ASTERISK}"
DOWN_ARROW = "\N{DOWNWARDS ARROW}"  # tokens written, entries below
UP_ARROW = "\N{UPWARDS ARROW}"  # a menu's rows above
BAR_FULL = "\N{BOX DRAWINGS HEAVY HORIZONTAL}"
BAR_EMPTY = "\N{BOX DRAWINGS LIGHT HORIZONTAL}"
BAR_CELLS = 10
PICTURE_CELLS = 64  # the widest a shown picture is drawn, in terminal cells
PICTURE_ROWS = 24  # and the tallest
CELL_SHAPE = 2  # a terminal cell is about twice as tall as it is wide
GIB = 1024**3
WARN_AT = 0.7
ALARM_AT = 0.9

# How each kind of entry is marked: the mark, its colour, and the colour of the words.
MARKS: dict[str, tuple[str, str, str]] = {
    "jarvis": (DOT, "bold", ""),
    "step": (DOT, "green", ""),
    "ask": (DOT, "yellow", ""),
    "result": (ELBOW, "bright_black", "bright_black"),
    "warn": (DOT, "yellow", "yellow"),
    "error": (DOT, "red", "red"),
    "detail": (ELBOW, "bright_black", "bright_black italic"),
    "note": (STAR, "cyan", "bright_black"),
}


def gutter_line(
    mark: str, mark_style: str, words: RenderableType, *, nested: bool = False
) -> Table:
    """Return a line with its mark in a gutter and the words wrapped under themselves."""
    gutter = Text(f"  {mark}  " if nested else f"{mark} ", style=mark_style)
    grid = Table.grid(padding=0)
    grid.add_column(width=gutter.cell_len, no_wrap=True)
    grid.add_column(ratio=1)
    grid.add_row(gutter, words)
    return grid


RESULT_ROWS = 2  # the rows of a long result shown before it says how many more there are


class Clamped:
    """Words cut to their first `rows` rows at the width they get, then how many rows are left.

    Claude Code shows a long tool result the same way: its start, then "… +12 lines (ctrl+o to
    expand)". One row more than `rows` is shown whole, since saying so would take that row too.
    """

    def __init__(self, words: Text, rows: int) -> None:
        """Cut `words` to `rows` rows."""
        super().__init__()
        self.words = words
        self.rows = rows

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:  # ruff: ignore[bad-dunder-method-name] - Rich's render protocol
        """The rows that fit, then the count of the rest."""
        lines = self.words.wrap(console, options.max_width)
        if len(lines) <= self.rows + 1:
            yield self.words
            return
        yield from lines[: self.rows]
        hidden = len(lines) - self.rows
        yield Text(
            f"\N{HORIZONTAL ELLIPSIS} +{hidden} lines (ctrl+o to expand)",
            style="bright_black",
            no_wrap=True,
            overflow="ellipsis",
        )

    def __rich_measure__(self, console: Console, options: ConsoleOptions) -> Measurement:  # ruff: ignore[bad-dunder-method-name] - Rich's measure protocol
        """As wide as the words."""
        return Measurement.get(console, options, self.words)


def entry_renderable(shown: Shown, *, whole: bool = True) -> RenderableType:
    """Return a step, result, warning or note as one marked line.

    A row under a step (a result, a failure, a detail) is cut to `RESULT_ROWS` rows unless it is
    shown `whole`. A failure there keeps the result's elbow, in its own colour.
    """
    mark, mark_style, style = MARKS.get(shown.kind, MARKS["detail"])
    nested = shown.nested or shown.kind in {"result", "detail"}
    if nested and shown.kind in {"warn", "error"}:
        mark = ELBOW
    words = Text.assemble((shown.text, f"{style} bold".strip() if shown.kind == "step" else style))
    if shown.note:
        words.append(f"  {shown.note}", style="bright_black")
    body: Text | Clamped = words if whole or not nested else Clamped(words, RESULT_ROWS)
    return gutter_line(mark, mark_style, body, nested=nested)


def shows_whole(widget: Widget) -> bool:
    """Whether rows under a step show whole: they do with every detail shown."""
    return widget.screen.has_class("-everything")


class Entry(Static):
    """One step, result, warning or note; its level decides at which verbosity it shows."""

    def __init__(self, shown: Shown) -> None:
        """Show `shown`, marked for its verbosity level."""
        spaced = " spaced" if not shown.nested and shown.kind not in {"result", "detail"} else ""
        super().__init__(
            entry_renderable(shown, whole=False), classes=f"entry level-{shown.level}{spaced}"
        )
        self.shown = shown

    def on_mount(self) -> None:
        """Show a row under a step whole when every detail shows."""
        self.fit()

    def fit(self) -> None:
        """Cut a long row under a step, or show it whole, as the verbosity says."""
        self.update(entry_renderable(self.shown, whole=shows_whole(self)))


MAX_CHAIN_TARGETS = 1  # the different targets a chain's row names before it says "+N more"


class Chain(Vertical):
    """Calls of one tool in a row, as one step: how many, on what, and the newest result.

    With every detail shown, each call's result is listed under it too.
    """

    def __init__(self, first: Shown, op: str, target: str, session: object) -> None:
        """Start the chain with its first call."""
        super().__init__(classes="chain")
        self.op = op
        self.session = session
        self.shown = first  # the step, as an `Entry` has it
        self._targets = [target]
        self._results: list[Shown] = []
        self._earlier: list[Static] = []  # earlier results waiting to be composed
        self._composed = False
        self._failed = False  # a call failed: its failure has a row of its own after the chain
        self._whole = False  # every detail shows: the newest result is not cut
        self._head = Static(classes=f"entry level-{first.level} spaced")
        # Mounted with the first result. Never shown by its own `display`: that would outrank
        # the verbosity's rule and show the result with its step hidden.
        self._newest = Static(classes=f"entry level-{first.level}")

    @override
    def compose(self) -> ComposeResult:
        """The step's line, then its newest result."""
        yield self._head
        yield from self._earlier
        self._earlier = []
        if self._results:
            yield self._newest
        self._composed = True
        self._draw()

    def on_mount(self) -> None:
        """Show the newest result whole when every detail shows."""
        self.fit()

    def fit(self) -> None:
        """Cut a long newest result, or show it whole, as the verbosity says."""
        self._whole = shows_whole(self)
        self._draw()

    def add_call(self, target: str) -> None:
        """Count one more call of the tool."""
        self._targets.append(target)
        self._draw()

    def add_result(self, result: Shown) -> None:
        """Show `result` as the newest; it is listed with every detail shown."""
        self._results.append(result)
        if len(self._results) > 1:  # the one before moves into the list of every result
            earlier = Static(entry_renderable(self._results[-2]), classes="entry level-everything")
            if not self._composed:  # it comes with the rest
                self._earlier.append(earlier)
            else:
                self.mount(earlier, before=self._newest)
        elif self._composed:
            self.mount(self._newest)
        self._draw()

    def fail(self) -> None:
        """A call failed: its dot turns red; the failure shows in a row of its own."""
        self._failed = True
        self._draw()

    @property
    def dot_style(self) -> str:
        """The step's dot: grey while a call waits for its result, red when one failed.

        It is green when every call is done.
        """
        if self._failed:
            return "red"
        if len(self._results) < len(self._targets):
            return "bright_black"
        return "red" if self._results[-1].kind in {"warn", "error"} else "green"

    def _draw(self) -> None:
        calls = len(self._targets)
        named = [_address(t) for t in dict.fromkeys(t for t in self._targets if t)]
        shown = ", ".join(named[:MAX_CHAIN_TARGETS])
        if len(named) > MAX_CHAIN_TARGETS:
            shown += f", +{len(named) - MAX_CHAIN_TARGETS} more"
        words = Text(self.shown.text, style="bold")
        if shown:
            words.append(f"({shown})", style="bright_black")
        if calls > 1:
            words.append(f"{SEPARATOR}{calls} calls", style="bright_black")
        self._head.update(gutter_line(DOT, self.dot_style, words))
        if self._results:
            newest = self._results[-1]
            done = len(self._results)
            if done > 1:
                newest = replace(newest, text=_joined_note(newest.text, f"newest of {done}"))
            self._newest.update(entry_renderable(newest, whole=self._whole))


def _address(target: str) -> str:
    """Return a call's target as it reads in a step: a web address without its scheme."""
    return target.removeprefix("https://").removeprefix("http://")


def _joined_note(*parts: str) -> str:
    return " · ".join(part for part in parts if part)


class Note(Static):
    """Something the window itself says (help, context, status): always shown."""

    def __init__(self, body: RenderableType) -> None:
        """Show `body`."""
        super().__init__(body, classes="entry note")


class Request(Static):
    """What was asked: the owner's words after the accent's chevron, how and when at the right."""

    def __init__(self, text: str, note: str, *, pc: bool = False) -> None:
        """Show `text` with `note` after it; `pc` marks speech heard from the PC's audio."""
        super().__init__(self._grid(text, note, pc=pc), classes="request")
        self.text = text
        self._pc = pc

    @staticmethod
    def _grid(text: str, note: str, *, pc: bool) -> Table:
        words = Text()
        if pc:
            words.append("PC audio: ", style="bold magenta")
        words.append(text, style="magenta" if pc else "")
        grid = Table.grid(padding=0, expand=True)
        grid.add_column(width=2, no_wrap=True)
        grid.add_column(ratio=1)
        grid.add_column(no_wrap=True, justify="right")
        grid.add_row(
            Text(f"{CHEVRON} ", style=f"bold {'magenta' if pc else ACCENT}"),
            words,
            Text(f"  {note}", style="bright_black") if note else Text(""),
        )
        return grid

    def set_note(self, note: str) -> None:
        """Replace the note at the right."""
        self.update(self._grid(self.text, note, pc=self._pc))


class ReplyOrderedList(MarkdownOrderedList):
    """A numbered list whose numbers start at the text's edge, as Claude Code sets them.

    Textual pads each number one space more than the widest needs; that space is taken off, so
    "1." lines up with a dash and "10." still lines up with "9.".
    """

    def on_mount(self) -> None:
        """Take the extra space off this list's own numbers (not a nested list's)."""
        for row in self.query_children(Horizontal):
            for bullet in row.query_children(MarkdownBullet):
                bullet.symbol = bullet.symbol.removeprefix(" ")


class _Opener(Protocol):
    def open_url(self, url: str) -> None: ...


def link_opens(href: str) -> bool:
    """Whether a clicked link in a reply may be opened: web addresses only.

    A reply carries words from pages and files, so a `file:`, `javascript:` or app link in it is
    someone else's, and clicking it does nothing.
    """
    parts = urlsplit(href.strip())
    return parts.scheme in {"http", "https"} and bool(parts.netloc)


class ReplyMarkdown(Markdown):
    """A reply's Markdown, set as Claude Code sets it: dashes for lists, numbers at the edge."""

    BULLETS = ["- "]  # ruff: ignore[mutable-class-default] - Textual reads the shared list

    def __init__(self, markdown: str | None = None, *, classes: str | None = None) -> None:
        """Set `markdown`; Textual's own link opening is off, `on_markdown_link_clicked` opens."""
        super().__init__(markdown, classes=classes, open_links=False)

    @override
    def on_markdown_link_clicked(self, event: Markdown.LinkClicked) -> None:
        """Open a clicked web link in the browser; any other kind of link stays shut."""
        href = event.href.strip()
        if link_opens(href):
            app = cast("_Opener", self.app)
            app.open_url(href)

    @override
    def get_block_class(self, block_name: str) -> type[MarkdownBlock]:
        """Number lists with `ReplyOrderedList`; every other block is Textual's own."""
        if block_name == "ordered_list_open":
            return ReplyOrderedList
        return super().get_block_class(block_name)


class Reply(Vertical):
    """A reply: the dot, then the words rendered as Markdown; under them, how long it took."""

    def __init__(
        self, text: str, note: str = "", *, draft: bool = False, saying: bool = False
    ) -> None:
        """Show `text`; a `draft` is still being written and is replaced when it is whole.

        A reply the voice is `saying` is shown as far as it was said, until the voice's reply
        event replaces it; it is not the window's own draft.
        """
        super().__init__(classes="reply draft" if draft else "reply saying" if saying else "reply")
        self.text = text
        self._note = note

    @override
    def compose(self) -> ComposeResult:
        """The mark and the body, then the note in the mark's column, as Claude Code's is."""
        with Horizontal(classes="reply-line"):
            yield Static(DOT, classes="reply-mark")
            yield ReplyMarkdown(self.text, classes="reply-body")
        if self._note:
            yield Static(self._note, classes="reply-note", markup=False)

    async def write(self, text: str) -> None:
        """Show `text` in place of what the draft held: only its new end, when it grew."""
        before, self.text = self.text, text
        markdown = self.query_one(Markdown)
        if before and text.startswith(before):
            await markdown.append(text[len(before) :])
        else:
            await markdown.update(text)


class PictureView(Vertical):
    """A picture Jarvis shows, drawn with the terminal's own graphics, with its caption.

    In kitty it is drawn with the terminal graphics protocol, in a Sixel terminal with Sixel, and
    elsewhere in coloured half cells (textual-image picks when the window starts).
    """

    def __init__(self, path: Path, caption: str) -> None:
        """Show the picture file at `path`, which the chat's own picture folder holds.

        A file that cannot be read as a picture raises `OSError` here, not while it is drawn.
        """
        super().__init__(classes="picture")
        self.path = path
        self._caption = caption
        self._cells = self.cells(path)

    @staticmethod
    def cells(path: Path) -> int:
        """Return how many cells wide to draw the picture so it is at most `PICTURE_ROWS` tall."""
        with PillowImage.open(path) as picture:
            width, height = picture.size
        fitting = (PICTURE_ROWS * CELL_SHAPE * width) // max(1, height)
        return max(1, min(PICTURE_CELLS, fitting))

    @override
    def compose(self) -> ComposeResult:
        """The picture, then its caption."""
        picture = Image(self.path, classes="picture-image")
        picture.styles.width = self._cells
        yield picture
        yield Static(f"{STAR} {self._caption}", classes="picture-caption", markup=False)


MINUTE = 60
HOUR = 3600


def duration(seconds: float) -> str:
    """Return how long something took the way Claude Code says it: 34s, 4m 41s, 1h 2m."""
    whole = max(1, round(seconds))
    if whole < MINUTE:
        return f"{whole}s"
    if whole < HOUR:
        return f"{whole // MINUTE}m {whole % MINUTE}s"
    return f"{whole // HOUR}h {whole % HOUR // MINUTE}m"


def worked_line(
    seconds: float,
    done: datetime,
    rate: float | None,
    *,
    twelve_hour: bool,
    stopped: bool = False,
) -> str:
    """Return the line under a reply: "Worked for 4m 41s · done 7:37 PM · 50 TPS".

    `rate` is the model's own writing speed in tokens per second, left out when unknown.
    """
    took = f"{'Stopped after' if stopped else 'Worked for'} {duration(seconds)}"
    parts = [took, f"done {clock_time(done, twelve_hour=twelve_hour)}"]
    if rate:
        parts.append(f"{round(rate)} TPS")
    return " · ".join(parts)


def welcome(name: str, lines: list[Text]) -> Panel:
    """The card the window opens with."""
    body: list[RenderableType] = [
        Text.assemble((f"{STAR} ", "cyan"), ("Welcome to ", ""), (name, "bold")),
        Text(""),
        *lines,
    ]
    return Panel(Group(*body), box=box.ROUNDED, border_style="cyan", padding=(0, 1), expand=False)


class PromptArea(TextArea):
    """The input: Enter sends; Shift+Enter, Ctrl+J or a backslash then Enter start a new line.

    ↑ on the first line and ↓ on the last go to the window (history, or the command menu); Tab
    takes the highlighted command. Ctrl+V and the terminal's own paste go to the window too, which
    attaches a picture or puts the text in (`insert_text`).
    """

    BINDINGS: ClassVar = [
        Binding("enter", "submit", show=False, priority=True),
        Binding("shift+enter,ctrl+j", "newline", show=False, priority=True),
        Binding("tab", "app.complete", show=False, priority=True),
        Binding("up", "up", show=False, priority=True),
        Binding("down", "down", show=False, priority=True),
        Binding("end", "end", show=False, priority=True),
        Binding("ctrl+v", "app.paste", show=False, priority=True),
    ]

    @dataclass
    class Submitted(Message):
        """The owner pressed Enter on what they typed."""

        text: str

    @dataclass
    class Leave(Message):
        """↑ on the first line (`up`) or ↓ on the last (not `up`): for the window to handle."""

        up: bool

    @dataclass
    class Jump(Message):
        """End at the end of a line: for the window to take down to its newest entry."""

    @dataclass
    class Pasted(Message):
        """The terminal pasted `text` (or a file was dropped on it): for the window to place."""

        text: str

    @override
    async def _on_paste(self, event: events.Paste) -> None:
        """Hand a paste to the window, which knows a dropped picture from text."""
        event.prevent_default()
        event.stop()
        if not self.read_only:
            self.post_message(self.Pasted(event.text))

    def insert_text(self, text: str) -> None:
        """Put `text` where the cursor is, in place of any selection."""
        result = self.replace(text, *self.selection)
        self.move_cursor(result.end_location)
        self.focus()

    def action_submit(self) -> None:
        """Enter: send the text, or start a new line after a trailing backslash."""
        row, column = self.cursor_location
        if column > 0 and self.document.lines[row][column - 1 : column] == "\\":
            self.replace("\n", (row, column - 1), (row, column))
            return
        self.post_message(self.Submitted(self.text))

    def action_newline(self) -> None:
        """Shift+Enter: a new line."""
        self.insert("\n")

    def action_up(self) -> None:
        """↑: the line above, or the window's ↑ from the first line."""
        if self.cursor_location[0] == 0:
            self.post_message(self.Leave(up=True))
        else:
            self.action_cursor_up()

    def action_down(self) -> None:
        """↓: the line below, or the window's ↓ from the last line."""
        if self.cursor_location[0] >= self.document.line_count - 1:
            self.post_message(self.Leave(up=False))
        else:
            self.action_cursor_down()

    def action_end(self) -> None:
        """End: the end of the line, or from there the window's end (its newest entry)."""
        row, column = self.cursor_location
        if column >= len(self.document.lines[row]):
            self.post_message(self.Jump())
        else:
            self.action_cursor_line_end()

    def set_text(self, text: str) -> None:
        """Replace what is typed and put the cursor at its end."""
        self.text = text
        self.move_cursor(self.document.end)


SEPARATOR = " · "  # between the items of a line under the input, dim
GAP = "  "  # the least between a line's left part and its right part


def _gib(value: int, *, tenths: bool = True) -> str:
    return f"{value / GIB:.1f}" if tenths else f"{value / GIB:.0f}"


def _level(fraction: float) -> str:
    if fraction >= ALARM_AT:
        return "red"
    if fraction >= WARN_AT:
        return "yellow"
    return ""  # only trouble is coloured


def meter(fraction: float, cells: int = BAR_CELLS) -> Text:
    """Return a bar of `cells` cells, filled to `fraction` and coloured by how full it is."""
    fraction = max(0.0, min(1.0, fraction))
    filled = round(fraction * cells)
    return Text.assemble(
        (BAR_FULL * filled, _level(fraction) or "green"),
        (BAR_EMPTY * (cells - filled), "bright_black"),
    )


def tokens_short(count: int) -> str:
    """Return a token count the way Claude Code shows it: 950, 7.6k, 24.6k."""
    thousand = 1000
    return f"{count}" if count < thousand else f"{count / thousand:.1f}k"


def _joined_parts(parts: list[Text]) -> Text:
    """Join items with the one quiet separator."""
    line = Text()
    for part in parts:
        if line:
            line.append(SEPARATOR, style="bright_black")
        line.append_text(part)
    return line


def _item(label: str, value: str, style: str = "", extra: str = "") -> Text:
    """One figure: a dim label, its value coloured by how loaded it is, a dim extra after."""
    text = Text()
    text.append(f"{label} ", style="bright_black")
    text.append(value, style=style)
    if extra:
        text.append(f" {extra}", style="bright_black")
    return text


@dataclass(frozen=True, slots=True)
class _Fit:
    """How much the toolbar says; it says less in a narrower window."""

    temperatures: bool = True
    meter: int = BAR_CELLS
    tenths: bool = True  # memory in tenths of a gigabyte
    cpu: bool = True
    gpu: bool = True
    label: str = "context"
    vram: bool = True
    ram: bool = True
    warn: str = "compacts soon"  # what the context says when it is nearly full; "" says nothing


# From the widest window down, each step drops the least useful thing left: the temperatures,
# half the context meter, the tenths of a gigabyte, the processor, the graphics card's load, the
# meter itself, the memory figures, the word before the tokens, and last "compacts soon" for a
# mark. Whole items go, never part of one, so the line never wraps or ends mid-word.
FITS = (
    _Fit(),
    _Fit(temperatures=False),
    _Fit(temperatures=False, meter=BAR_CELLS // 2),
    _Fit(temperatures=False, meter=BAR_CELLS // 2, tenths=False),
    _Fit(temperatures=False, meter=BAR_CELLS // 2, tenths=False, cpu=False),
    _Fit(temperatures=False, meter=BAR_CELLS // 2, tenths=False, cpu=False, gpu=False),
    _Fit(temperatures=False, meter=0, tenths=False, cpu=False, gpu=False, label="ctx"),
    _Fit(temperatures=False, meter=0, tenths=False, cpu=False, gpu=False, label="ctx", vram=False),
    _Fit(
        temperatures=False,
        meter=0,
        tenths=False,
        cpu=False,
        gpu=False,
        label="",
        vram=False,
        ram=False,
    ),
    _Fit(
        temperatures=False,
        meter=0,
        tenths=False,
        cpu=False,
        gpu=False,
        label="",
        vram=False,
        ram=False,
        warn="!",
    ),
    _Fit(
        temperatures=False,
        meter=0,
        tenths=False,
        cpu=False,
        gpu=False,
        label="",
        vram=False,
        ram=False,
        warn="",
    ),
)


def toolbar(
    status: str,
    stats: Stats | None,
    use: ContextUse | None,
    width: int | None = None,
    unit: TemperatureUnit = "celsius",
) -> Text:
    """Return the toolbar: the PC's load at the left, how full the context is at the right.

    Given a `width`, it says as much as fits on one line (`FITS`) and the context's right edge
    is on the last cell, as the status above it ends. Figures have a fixed width, so the line
    does not move as they change.
    """
    line = Text()
    for fit in FITS:
        line = _toolbar(status, stats, use, fit, width, unit=unit)
        if width is None or line.cell_len <= width:
            break
    return line


def _toolbar(  # ruff: ignore[too-many-arguments] - what one line is made from, and its fit
    status: str,
    stats: Stats | None,
    use: ContextUse | None,
    fit: _Fit,
    width: int | None,
    *,
    unit: TemperatureUnit,
) -> Text:
    left = Text()
    if status:
        left.append(status, style="bright_black")
    if stats is not None:
        load = _load(stats, fit, unit)
        if load:
            if left:
                left.append(SEPARATOR, style="bright_black")
            left.append_text(load)
    right = _context(use, fit) if use is not None and use.window else Text()
    if not right:
        return left
    if width is None:
        gap = GAP if left else ""
        return Text.assemble(left, gap, right)
    least = len(GAP) if left else 0  # with nothing at the left, the right still ends at the edge
    pad = max(least, width - left.cell_len - right.cell_len)
    return Text.assemble(left, " " * pad, right)


def _context(use: ContextUse, fit: _Fit) -> Text:
    text = Text()
    if fit.label:
        text.append(f"{fit.label} ", style="bright_black")
    if fit.meter:
        text.append_text(meter(use.used / use.window, fit.meter))
        text.append(" ")
    window = tokens_short(use.window)
    used = tokens_short(use.used)
    text.append(
        f"{used:>{len(window)}}/{window}" if fit.label else f"{used}/{window}", style="bright_black"
    )
    nearly_full = use.memory_budget and use.memory >= WARN_AT * use.memory_budget
    if nearly_full and fit.warn:
        text.append(SEPARATOR if len(fit.warn) > 1 else " ", style="bright_black")
        text.append(fit.warn, style="yellow")
    return text


def _load(stats: Stats, fit: _Fit, unit: TemperatureUnit) -> Text:
    """Return the processor, graphics card and memory figures that are known."""
    parts: list[Text] = []
    gpu = stats.gpu
    if fit.cpu and stats.cpu_percent is not None:
        temperature = stats.cpu_temperature_c
        parts.append(
            _item(
                "CPU",
                f"{stats.cpu_percent:>2.0f}%",
                _level(stats.cpu_percent / 100),
                _degrees(temperature, fit, unit),
            )
        )
    if fit.gpu and gpu is not None and gpu.busy_percent is not None:
        parts.append(
            _item(
                "GPU",
                f"{gpu.busy_percent:>2}%",
                _level(gpu.busy_percent / 100),
                _degrees(gpu.temperature_c, fit, unit),
            )
        )
    if fit.vram and gpu is not None and gpu.vram_used is not None and gpu.vram_total:
        parts.append(_memory("VRAM", gpu.vram_used, gpu.vram_total, fit))
    if fit.ram and stats.ram_used is not None and stats.ram_total:
        parts.append(_memory("RAM", stats.ram_used, stats.ram_total, fit))
    return _joined_parts(parts)


def _degrees(temperature: float | None, fit: _Fit, unit: TemperatureUnit) -> str:
    """Return a temperature read in °C in the owner's `unit`, and the sign, or blanks when unknown.

    Celsius takes two cells and Fahrenheit three (a hot card is over 100 °F), so the line keeps
    its place as the figure changes.
    """
    if not fit.temperatures:
        return ""
    cells = 3 if unit == "fahrenheit" else 2
    if temperature is None:
        return " " * (cells + 1)
    return f"{in_unit(temperature, unit):>{cells}.0f}°"


def _memory(label: str, used: int, total: int, fit: _Fit) -> Text:
    whole = _gib(total, tenths=fit.tenths)
    value = f"{_gib(used, tenths=fit.tenths):>{len(whole)}}/{whole}G"
    return _item(label, value, _level(used / total))


# A menu's or the settings' keys beside the service status: which wording of the keys, and how
# much of the status (all, its first part, none), from the most said to the least.
_HINT_STEPS = ((0, 0), (0, 1), (1, 1), (1, 2), (2, 2))


def footer_line(hints: Sequence[str], status: str, width: int) -> tuple[str, str]:
    """Return the hint and the status that fit side by side in `width` cells, as most as can.

    For the rows that give a menu's or the settings' keys. `hints` run from the longest wording
    to the shortest. The status is "voice inactive · model server not running": its first part
    is kept when the whole does not fit. What goes first is the status's second part, then the
    longer hint, then the rest of the status; whole items only, so nothing is cut mid-word.
    """
    parts = [part for part in status.split(SEPARATOR) if part]
    statuses = [status, parts[0] if parts else "", ""]
    for hint_at, status_at in _HINT_STEPS:
        hint = hints[min(hint_at, len(hints) - 1)]
        said = statuses[status_at]
        if cell_len(hint) + (cell_len(said) + len(GAP) if said else 0) <= width:
            return hint, said
    return hints[-1], ""


# How much each thing in the footer matters: the lower the rank, the longer it stays as the
# window narrows. Anything that is not healthy comes first, what has failed before the rest.
FAILING, TROUBLE, MODEL, EFFORT, PASSING, PROJECT, HEALTHY, TESTS, LIVE = range(9)
_RANK_OF = {"red": FAILING, "yellow": TROUBLE}
# The parts of the service status that need no attention; every other part does.
_WELL = frozenset({"voice active", "model loaded"})
_FAILED_PARTS = frozenset({"voice failed", "model failed", "model server not running"})
_REMOTE = re.compile(r"remote model server (?:reachable, .*\((?P<state>[\w ]+), \d+ ms\)|.*)")
_CI_WORDS = {  # the CI state's words, its short form and its colour
    "pass": ("\N{CHECK MARK} passing", "\N{CHECK MARK}", ""),
    "fail": ("\N{BALLOT X} failing", "\N{BALLOT X}", "red"),
    "running": ("running", "running", "yellow"),
}


@dataclass(frozen=True, slots=True)
class FooterItem:
    """One thing the footer says, in a long and a short wording, and how much it matters."""

    long: Text
    short: Text
    rank: int
    right: bool = False  # part of the service status, at the right


def _health(part: str) -> tuple[str, str]:
    """Return a status part's colour ("" when healthy) and its short wording."""
    if part in _WELL:
        return "", part
    if part in _FAILED_PARTS:
        return "red", part
    if remote := _REMOTE.fullmatch(part):
        state = remote.group("state")
        if state is None:
            return "red", "remote model unreachable"
        colour = "" if state == "loaded" else "red" if state == "failed" else "yellow"
        return colour, f"remote model {state}"
    return "yellow", "paused" if part.startswith("paused:") else part


def status_text(said: str) -> Text:
    """Return the service status as the footer draws it: dim, with what is wrong coloured."""
    return _joined_parts(
        [
            Text(part, style=_health(part)[0] or "bright_black")
            for part in said.split(SEPARATOR)
            if part
        ]
    )


def footer_items(
    model: str, effort: str, project: Project | None, status: str, environment: str = ""
) -> list[FooterItem]:
    """Return what the footer has to say, in the order it says it.

    The model in the terminal's own colour, labels and healthy states dim, trouble in colour. The
    environment comes last: the sandbox in yellow and kept as long as trouble is, so nobody takes
    it for the owner's own Jarvis; live dim and dropped first.
    """
    items: list[FooterItem] = []
    if model:
        items.append(FooterItem(Text(model), Text(model), MODEL))
    if effort:  # "" until the effort is read, or when it cannot be
        long = Text(f"effort {effort}", style="bright_black")
        items.append(FooterItem(long, Text(effort, style="bright_black"), EFFORT))
    if project is not None:
        if project.name:
            name = Text(project.name, style="bright_black")
            items.append(FooterItem(name, name, PROJECT))
        if project.ci in _CI_WORDS:
            words, short, colour = _CI_WORDS[project.ci]
            label = ("CI ", "bright_black")
            style = colour or "bright_black"
            items.append(
                FooterItem(
                    Text.assemble(label, (words, style)),
                    Text.assemble(label, (short, style)),
                    _RANK_OF.get(colour, PASSING),
                )
            )
        if project.tests:
            count = Text(f"{project.tests:,} tests", style="bright_black")
            items.append(FooterItem(count, count, TESTS))
    if environment:
        sandbox = environment == "sandbox"
        shown = Text(environment, style="yellow" if sandbox else "bright_black")
        items.append(FooterItem(shown, shown, TROUBLE if sandbox else LIVE))
    for part in status.split(SEPARATOR):
        if part:
            colour, short = _health(part)
            style = colour or "bright_black"
            rank = _RANK_OF.get(colour, HEALTHY)
            items.append(
                FooterItem(Text(part, style=style), Text(short, style=style), rank, right=True)
            )
    return items


def fit_footer(items: Sequence[FooterItem], width: int) -> tuple[Text, Text]:
    """Return the footer's left and right sides, saying as much as fits `width` cells.

    As many of the items as fit are kept, whole, the most important first: before one is left
    out, the less important ones take their short wording, the least important first.
    """
    ranked = sorted(range(len(items)), key=lambda at: items[at].rank)
    for kept in range(len(ranked), 0, -1):
        for short in range(kept + 1):
            shortened = set(ranked[kept - short : kept])
            left, right = _sides(items, sorted(ranked[:kept]), shortened)
            if left.cell_len + (right.cell_len + len(GAP) if right else 0) <= width:
                return left, right
    if not ranked:
        return Text(), Text()
    return _sides(items, ranked[:1], set(ranked[:1]))  # too narrow even for one: it is clipped


def _sides(items: Sequence[FooterItem], kept: list[int], short: set[int]) -> tuple[Text, Text]:
    said = [(items[at].short if at in short else items[at].long, items[at].right) for at in kept]
    return (
        _joined_parts([text for text, right in said if not right]),
        _joined_parts([text for text, right in said if right]),
    )


@dataclass(frozen=True, slots=True)
class Working:
    """What the working line says: the verb, how long, the work's figures and its last action."""

    frame: str  # the spinner's frame
    verb: str
    seconds: float
    tokens: str = ""  # "1.8k", written so far
    rate: str = ""  # "153 tok/s"
    step: str = ""  # "step 2"
    last: str = ""  # the last action's sentence, "Created game.js"
    interrupt: bool = True  # esc stops it


def working_rows(work: Working, width: int) -> Text:
    """Return the working line in the `width` cells it has: at most two rows, neither wrapping.

    The verb in the accent, then the facts dim: the time, the tokens, the rate and how to stop.
    The last action is on a second dim row, under an elbow. Whole items go when the row is too
    narrow, the rate first, then the tokens; never the verb, the time or how to stop. The last
    action goes before the step does.
    """
    head = Text(f"{work.frame} {work.verb}\N{HORIZONTAL ELLIPSIS}", style=ACCENT)
    optional = [f"{DOWN_ARROW} {work.tokens} tokens" if work.tokens else "", work.rate]
    optional = [item for item in optional if item]
    facts = Text()
    for kept in range(len(optional), -1, -1):
        items = [duration(work.seconds), *optional[:kept]]
        if work.interrupt:
            items.append("esc to interrupt")
        facts = Text(f" ({SEPARATOR.join(items)})", style="bright_black")
        if head.cell_len + facts.cell_len <= width:
            break
    line = Text.assemble(head, facts)
    if not (work.step or work.last):
        return line
    elbow = f"  {ELBOW}  "
    words = SEPARATOR.join(part for part in (work.step, work.last) if part)
    if len(elbow) + cell_len(words) > width:
        words = work.step or work.last  # the last action goes before the step
    return Text.assemble(line, "\n", (elbow + words, "bright_black"))


class PointerList(OptionList):
    """Options in aligned columns, the highlighted one pointed at, as in Claude Code's menus.

    The highlighted row gets the chevron and the accent; the others keep each column's own style.
    """

    _rows: tuple[tuple[str, ...], ...] = ()
    _styles: tuple[str, ...] = ()
    _widths: tuple[int, ...] = ()
    _pointed: int | None = None
    _marks: tuple[tuple[int, ...], ...] | None = None

    def show(  # ruff: ignore[too-many-arguments] - the rows and how to draw them
        self,
        rows: Sequence[tuple[str, ...]],
        styles: tuple[str, ...],
        ids: Sequence[str | None] = (),
        highlighted: int = 0,
        *,
        widths: Sequence[int] = (),
        marks: Sequence[tuple[int, ...]] | None = None,
    ) -> None:
        """List `rows` (their cells styled by `styles`, column by column) and point at one.

        `widths` are the columns' least widths, so a list that is filtered keeps its columns
        where they were. `marks` makes it a filtered list, as Claude Code draws its command
        menu: each row's typed letters (places in its first cell) in bold, the chosen row lit
        whole in the accent and the others dim, no name in bold.
        """
        self._marks = None if marks is None else tuple(marks)
        self._rows = tuple(rows)
        self._styles = styles
        columns = max((len(row) for row in rows), default=0)
        least = tuple(widths) + (0,) * columns
        self._widths = tuple(
            max([least[column], *(cell_len(row[column]) for row in rows if column < len(row))])
            for column in range(columns)
        )
        self.clear_options()
        self._pointed = highlighted
        self.add_options(
            Option(self._prompt(index, chosen=index == highlighted), id=ids[index] if ids else None)
            for index in range(len(self._rows))
        )
        self.highlighted = highlighted if self._rows else None

    def _prompt(self, index: int, *, chosen: bool) -> Text:
        row = self._rows[index]
        text = Text(no_wrap=True, overflow="ellipsis")
        text.append(f"{CHEVRON} " if chosen else "  ", style=f"bold {ACCENT}")
        filtered = self._marks is not None
        for column, cell in enumerate(row):
            last = column == len(row) - 1
            padded = cell if last else cell + " " * (self._widths[column] - cell_len(cell) + 3)
            if chosen:
                style = f"bold {ACCENT}" if column == 0 and not filtered else ACCENT
            else:
                style = self._styles[column] if column < len(self._styles) else ""
            start = len(text)
            text.append(padded, style=style)
            if column == 0 and self._marks is not None and index < len(self._marks):
                for place in self._marks[index]:
                    text.stylize(
                        "bold" if chosen else "bold default", start + place, start + place + 1
                    )
        return text

    @override
    def watch_highlighted(self, highlighted: int | None) -> None:
        """Move the pointer to the highlighted row."""
        super().watch_highlighted(highlighted)
        for index in {self._pointed, highlighted} - {None}:
            if index is not None and index < self.option_count:
                self.replace_option_prompt_at_index(
                    index, self._prompt(index, chosen=index == highlighted)
                )
        self._pointed = highlighted


BOX_EMPTY = "\N{BALLOT BOX}"
# A tick, not a checked box: the ballot box with a check is missing from common terminal fonts
# and showed as a filled block (the owner, 2026-12-02).
BOX_DONE = "\N{CHECK MARK}"
PLAY = "\N{BLACK RIGHT-POINTING TRIANGLE}"
SHORT_WINDOW = 24  # rows: a window this short or shorter shows the todo list as one line
TODO_ROWS = 8  # the most tasks the panel lists; the rest are counted
TODO_MARKS = {"pending": BOX_EMPTY, "in_progress": PLAY, "completed": BOX_DONE}


def todo_rows_for(height: int) -> int:
    """Return how many tasks the panel lists in a window `height` rows tall."""
    return max(3, min(TODO_ROWS, height // 4))


def _clipped(text: str, width: int) -> str:
    return (
        text
        if cell_len(text) <= width
        else text[: max(0, width - 1)].rstrip() + "\N{HORIZONTAL ELLIPSIS}"
    )


def todo_summary(items: Sequence[Todo], width: int) -> Text:
    """Return the list as one line: how many are done and what is being done now."""
    done = sum(1 for item in items if item.status.value == "completed")
    current = next((item for item in items if item.status.value == "in_progress"), None)
    waiting = next((item for item in items if item.status.value == "pending"), None)
    line = Text(no_wrap=True, overflow="ellipsis")
    line.append(
        f"{BOX_DONE if done == len(items) else BOX_EMPTY} {done} of {len(items)} done", style="bold"
    )
    if current is not None:
        line.append(f"{SEPARATOR}{PLAY} ", style="bright_black")
        line.append(current.content, style=ACCENT)
    elif waiting is not None:
        line.append(f"{SEPARATOR}next: ", style="bright_black")
        line.append(waiting.content)
    line.append(f"{SEPARATOR}ctrl+t", style="bright_black")
    if cell_len(line.plain) > width:
        line.truncate(width, overflow="ellipsis")
    return line


def todo_panel(items: Sequence[Todo], width: int, rows: int) -> Text:
    """Return the list: a heading, then up to `rows` tasks around the one being done.

    Waiting tasks keep the plain box, the one in progress is lit with the accent's arrow, and
    a finished one is dim and struck through. Tasks left out are counted on the last line.
    """
    done = sum(1 for item in items if item.status.value == "completed")
    text = Text(no_wrap=True, overflow="ellipsis")
    text.append(f"Tasks{SEPARATOR}{done} of {len(items)} done", style="bold")
    text.append(f"{SEPARATOR}ctrl+t folds", style="bright_black")
    first_open = next((n for n, item in enumerate(items) if item.status.value != "completed"), 0)
    start = max(0, min(first_open - 1, len(items) - rows))
    shown = items[start : start + rows]
    for item in shown:
        status = item.status.value
        text.append("\n")
        mark = TODO_MARKS[status]
        body = _clipped(item.content, max(1, width - 3))
        match status:
            case "in_progress":
                text.append(f"{mark} ", style=f"bold {ACCENT}")
                text.append(body, style=f"bold {ACCENT}")
            case "completed":
                text.append(f"{mark} ", style="bright_black")
                text.append(body, style="bright_black strike")
            case _:
                text.append(f"{mark} {body}")
    hidden = len(items) - len(shown)
    if hidden:
        text.append(f"\n  and {hidden} more", style="bright_black")
    return text


class _TodoOptions(TypedDict, total=False):
    expand: bool
    shrink: bool
    name: str | None
    id: str | None
    classes: str | None
    disabled: bool


class TodoPanel(Static):
    """The conversation's todo list above the input: all of it, or one line; hidden when empty."""

    def __init__(self, **kwargs: Unpack[_TodoOptions]) -> None:
        """Start hidden and empty."""
        super().__init__("", markup=False, **kwargs)
        self.items: tuple[Todo, ...] = ()
        self.folded: bool | None = None  # the owner's choice (ctrl+t); None: the window decides
        self.expanded = False

    def draw(self, items: tuple[Todo, ...], width: int, height: int, *, room: bool = True) -> None:
        """Show `items` for a window `width` by `height`; no `room`: another panel is open.

        The list folds to one line when every task is done or the window is short, unless the
        owner chose with ctrl+t.
        """
        self.items = items
        auto = all(item.status.value == "completed" for item in items) or height <= SHORT_WINDOW
        folded = auto if self.folded is None else self.folded
        self.expanded = bool(items) and not folded
        self.display = bool(items) and room
        if not items:
            return
        self.update(
            todo_summary(items, width)
            if folded
            else todo_panel(items, width, todo_rows_for(height))
        )

    def toggle(self) -> bool:
        """Fold or unfold by the owner's hand (ctrl+t); return whether there is a list to change."""
        if not self.items:
            return False
        shown_open = self.expanded
        self.folded = shown_open
        return True


class AskList(PointerList):
    """The options of a question: ↑ ↓ and Enter; a number picks; space marks, when several may be.

    The window answers through the callbacks, which get the row's place.
    """

    on_number: Callable[[int], None] | None = None
    on_space: Callable[[], None] | None = None

    def on_key(self, event: events.Key) -> None:
        """Take a digit as a pick of that row, and a space as a mark on the row pointed at."""
        char = event.character
        if char is not None and char.isdigit() and char != "0" and self.on_number is not None:
            event.stop()
            event.prevent_default()
            self.on_number(int(char) - 1)
        elif char == " " and self.on_space is not None:
            event.stop()
            event.prevent_default()
            self.on_space()
