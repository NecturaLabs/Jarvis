"""Readable conversation turns in native terminal history."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import datetime
from math import floor, isfinite
from typing import TYPE_CHECKING, ClassVar, override
from urllib.parse import urlsplit

from rich.console import Console, ConsoleRenderable
from rich.markdown import CodeBlock, Heading, ListItem, Markdown, Paragraph, TableElement
from rich.segment import Segment
from rich.style import Style
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text

from jarvis.client.timestamps import format_clock
from jarvis.redact import MARK, credential_input
from jarvis.tui.console import sanitize_terminal
from jarvis.tui.pointer import addresses

if TYPE_CHECKING:
    from rich.console import ConsoleOptions, RenderResult
    from rich.markdown import MarkdownContext, MarkdownElement
    from rich.text import JustifyMethod

    from jarvis.config import TimeFormat
    from jarvis.tui.console import TuiConsole


class _Paragraph(Paragraph):
    @override
    def on_text(self, context: MarkdownContext, text: str | Text) -> None:
        """Give plain URLs the same terminal hyperlinks as Markdown before line wrapping."""
        start = len(self.text)
        super().on_text(context, text)
        if isinstance(text, str) and not context.current_style.link:
            for index, link in addresses(text):
                self.text.stylize(
                    Style(link=link, underline=True), start + index, start + index + len(link)
                )


class _Item(ListItem):
    # Rich inserts a separator before a list based on the last item's spacing.
    new_line = False


class _Section(Heading):
    new_line = False
    LEVEL_ALIGN: ClassVar[dict[str, JustifyMethod]] = {"h1": "left"}


class _Source(CodeBlock):
    @override
    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        # The streaming preview has no colour. Keep Rich's tab expansion and wrapping
        # without running the language lexer on every partial code block.
        language = self.lexer_name if console.color_system else "text"
        yield Syntax(str(self.text).rstrip(), language, theme="ansi_dark", word_wrap=True)


class _CompactTable(TableElement):
    @override
    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        for element in super().__rich_console__(console, options):
            if isinstance(element, Table):
                element.show_edge = False
            yield element


def _misleading(label: str, url: str) -> bool:
    if "://" in label:
        return label != url
    return bool(re.search(r"\b[\w-]+(?:\.[\w-]+)+\b", label))


def _show_destination(url: str, label: str) -> bool:
    """Expose local targets and conflicting URL labels before a browser click."""
    try:
        page = urlsplit(url)
    except ValueError:
        return True
    host = page.hostname or ""
    return (
        page.scheme not in {"http", "https"}
        or page.username is not None
        or not host.rpartition(".")[2].isalpha()
        or "." not in host
        or host.endswith((".local", ".localhost", ".internal", ".lan", ".home", ".arpa"))
        or _misleading(label, url)
    )


class _Answer(Markdown):
    def preserve_operators(self) -> None:
        """Keep paired numeric operators such as 7*4 + 3*5 out of Markdown emphasis."""
        for token in self.parsed:
            parts = token.children or []
            for index in range(1, len(parts) - 3):
                first = parts[index]
                if first.markup not in {"*", "**"}:
                    continue
                middle, second, right = parts[index + 1 : index + 4]
                # Outer emphasis can make the operators close and reopen a span.
                if first.markup != second.markup or (first.nesting, second.nesting) not in {
                    (1, -1),
                    (-1, 1),
                }:
                    continue
                if (
                    parts[index - 1].content[-1:].isdecimal()
                    and middle.content[:1].isdecimal()
                    and middle.content[-1:].isdecimal()
                    and right.content[:1].isdecimal()
                ):
                    for marker in (first, second):
                        marker.type = "text"
                        marker.nesting = 0
                        marker.content = marker.markup

    def expose_links(self) -> None:
        """Use Rich's visible address format when a label could mislead."""
        for token in self.parsed:
            url = label = ""
            for child in token.children or []:
                if child.type == "link_open":
                    url, label = str(child.attrs.get("href", "")), ""
                elif child.type == "link_close":
                    if _show_destination(url, label):
                        self.hyperlinks = False
                        return
                    url = ""
                elif url:
                    label += child.content

    elements: ClassVar[dict[str, type[MarkdownElement]]] = {
        **Markdown.elements,
        "paragraph_open": _Paragraph,
        "heading_open": _Section,
        "list_item_open": _Item,
        "table_open": _CompactTable,
        "code_block": _Source,
        "fence": _Source,
    }


_WHOLE_TPS = 100


def rate_label(rate: float, *, measured: bool = False) -> str:
    """The agent estimates tokens from characters in the current model step."""
    if not isfinite(rate) or rate <= 0:
        return ""
    value = str(floor(rate + 0.5)) if rate >= _WHOLE_TPS else f"{rate:.1f}"
    return f"{value} TPS" if measured else f"~{value} TPS"


def duration(seconds: float) -> str:
    """Use Web's hundredths, carrying rounded seconds into minutes."""
    minutes, remainder = divmod(floor(seconds * 100 + 0.5), 6000)
    prefix = f"{minutes}m " if minutes else ""
    return f"{prefix}{remainder / 100:g}s"


def local_clock(mode: TimeFormat = "12h") -> str:
    """Render the viewer's local wall clock."""
    return format_clock(datetime.now().astimezone(), mode)


@dataclass(frozen=True)
class Turn(ConsoleRenderable):
    """Use one terminal marker and a hanging indent, even for multiline Markdown."""

    marker: Text
    body: Text | Markdown
    timing: str = ""

    def with_blocked(self, count: int) -> Turn:
        """Keep the timing, but acknowledge calls that could not run."""
        if not self.timing or not count:
            return self
        noun = "action" if count == 1 else "actions"
        timing = f"{count} {noun} blocked · " + self.timing.removeprefix("Done in ")
        return replace(self, timing=timing)

    @override
    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        """Keep prose, lists and code aligned with the first word."""
        indent = self.marker.cell_len if options.max_width > self.marker.cell_len else 0
        content = options.update(width=max(1, options.max_width - indent))
        lines = console.render_lines(self.body, content, pad=False)
        for index, line in enumerate(lines):
            # Rich justifies Markdown before applying ANSI resets. Padding left in
            # scrollback turns into blank rows when a terminal reflows the history.
            while line and not line[-1].text.rstrip(" "):
                line.pop()
            if line:
                last = line[-1]
                line[-1] = Segment(last.text.rstrip(" "), last.style, last.control)
            if not index and indent:
                yield Segment(self.marker.plain, console.get_style(self.marker.style))
            elif line and indent:
                yield Segment(" " * indent)
            yield from line
            yield Segment.line()
        if self.timing:
            yield Segment.line()
            for line in console.render_lines(Text(self.timing, style="dim"), content, pad=False):
                yield Segment(" " * indent)
                yield from line
                yield Segment.line()


def print_prompt(console: TuiConsole, raw: str, *, question: bool = True) -> None:
    """Mark the first committed row so scrolling can keep the question in view."""
    if (frames := console.frames) and frames.transcript is not None:
        index = len(frames.transcript)
        frames.input_lines[index] = question
        frames.prompt_lines.add(index)
    prompt = user_turn(raw)
    console.responsive(lambda: prompt)


def user_turn(raw: str) -> Turn:
    """Echo the input as it appeared at the prompt."""
    body = Text(MARK if credential_input(raw) else sanitize_terminal(raw))
    for index, url in addresses(body.plain):
        body.stylize(Style(link=url, underline=True), index, index + len(url))
    return Turn(Text("\u276f ", style="bold magenta"), body)


def reply_turn(
    raw: str,
    label: str,
    *,
    links: bool,
    clock: str,
    elapsed: float | None = None,
) -> Turn:
    """Format prose and structured answers identically during and after streaming."""
    answer = _Answer(sanitize_terminal(raw).strip(), hyperlinks=links)
    answer.preserve_operators()
    if links:
        answer.expose_links()
    timing = ""
    if elapsed is not None:
        timing = "Done in " + duration(elapsed)
        if label:
            timing += " · " + label
        timing += " · " + clock
    return Turn(Text("● ", style="cyan"), answer, timing)


def preview_lines(raw: str, width: int, clock: str) -> list[str]:
    """Use the final turn's exact layout while text is still arriving."""
    console = Console(width=max(1, width), color_system=None)
    with console.capture() as capture:
        console.print(reply_turn(raw, "", links=True, clock=clock))
    return [line.rstrip() for line in capture.get().splitlines()]
