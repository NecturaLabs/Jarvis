"""Readable conversation turns in native terminal history."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, ClassVar, override

from rich.console import Console
from rich.markdown import CodeBlock, Heading, Markdown, TableElement
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text

from jarvis.tui.console import sanitize_terminal

if TYPE_CHECKING:
    from rich.console import ConsoleOptions, RenderResult
    from rich.markdown import MarkdownElement
    from rich.text import JustifyMethod


class _Section(Heading):
    LEVEL_ALIGN: ClassVar[dict[str, JustifyMethod]] = {"h1": "left"}


class _Source(CodeBlock):
    @override
    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        yield Syntax(str(self.text).rstrip(), self.lexer_name, theme="ansi_dark", word_wrap=True)


class _CompactTable(TableElement):
    @override
    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        for element in super().__rich_console__(console, options):
            if isinstance(element, Table):
                element.show_edge = False
            yield element


class _Answer(Markdown):
    elements: ClassVar[dict[str, type[MarkdownElement]]] = {
        **Markdown.elements,
        "heading_open": _Section,
        "table_open": _CompactTable,
        "code_block": _Source,
        "fence": _Source,
    }


def rate_label(rate: float) -> str:
    """The agent estimates tokens from characters in the current model step."""
    return f"~{rate:.1f} TPS" if rate > 0 else ""


def _speaker(name: str, color: str) -> Text:
    clock = datetime.now().astimezone().strftime("%H:%M")
    return Text.assemble((name, "bold " + color), ("  " + clock, "jarvis.muted"))


def user_turn(raw: str) -> Text:
    """Separate submitted messages from commands and the still editable draft."""
    plain = sanitize_terminal(raw)
    if plain.lstrip().startswith(("/", "!")):
        return Text.assemble(("\u276f ", "bold magenta"), plain)
    out = Text("\u276f ", style="bold magenta")
    out.append_text(_speaker("You", "magenta"))
    out.append("\n  " + plain.replace("\n", "\n  "), style="not bold default")
    return out


def reply_turn(
    raw: str, rate: float, *, links: bool, measured: bool = False, elapsed: float = 0
) -> Table:
    """Keep the role and time outside Markdown, including for lists and code-first answers."""
    heading = _speaker("Jarvis", "cyan")
    heading.append(f"  ·  {elapsed:.1f}s", style="jarvis.muted")
    if label := rate_label(rate):
        if measured:
            label = label.removeprefix("~")
        heading.append("  ·  " + label, style="jarvis.muted")
    reply = Table.grid(expand=True)
    reply.add_column(width=2)
    reply.add_column(ratio=1)
    reply.add_row(Text("● ", style="jarvis.accent"), heading)
    reply.add_row("", _Answer(sanitize_terminal(raw).strip(), hyperlinks=links))
    return reply


def preview_lines(raw: str, width: int) -> list[str]:
    """Render the live tail with the same heading, table and code rules as the final turn."""
    console = Console(width=max(1, min(width - 2, 102)), color_system=None)
    with console.capture() as capture:
        console.print(_Answer(sanitize_terminal(raw).strip()))
    return [line.rstrip() for line in capture.get().splitlines()]
