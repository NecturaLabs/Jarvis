"""Responsive rows for the inline settings tabs, measured in terminal cells."""

from __future__ import annotations

from textwrap import wrap
from typing import TYPE_CHECKING, Final

from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.utils import get_cwidth
from rich.cells import chop_cells

from jarvis.client.client import format_amount, format_local_reset
from jarvis.tui.console import sanitize_terminal, usage_color
from jarvis.tui.viewport import fit

if TYPE_CHECKING:
    from jarvis.config import TimeFormat

type Row = list[tuple[str, str]]

TABS: Final = ("Status", "Config", "Usage")
FULL_TABS: Final = 41
_CAP: Final = 74
_ONE_PERCENT: Final = 0.01
_WINDOWS: Final = (
    ("five_hours", "Five hours", "tokens"),
    ("week", "Weekly", "tokens"),
    ("upload", "Uploads", "bytes"),
    ("download", "Downloads", "bytes"),
)


def tabs(active: str, width: int, *, focused: bool = False) -> Row:
    """Distinguish the active page from keyboard focus on its heading."""
    marker = "\u276f " if focused else ""
    style = "ansicyan bold" if focused else "reverse bold"
    if width < len(" Status  Config  Usage ") + len(marker):
        return [(style, fit(f" {marker}{active} ", width))]
    row: Row = [("", "  ")] if width >= FULL_TABS else []
    for title in TABS:
        if title == active:
            row.append((style, f" {marker}{title} "))
        else:
            row.append(("", f" {title} "))
        if width >= FULL_TABS:
            row.append(("", "  "))
    return row


def shortcuts(actions: list[tuple[str, str]], width: int, position: str) -> Row:
    """Keep keys intact on small screens and expand their descriptions when space permits."""
    suffix = "  " + position if position else ""
    keys = " ".join(key for key, _ in actions)
    if len(keys) + len(suffix) > width:
        suffix = ""
    room = width - len(suffix)
    full = " · ".join(f"{key} {action}" for key, action in actions)
    detailed = len(full) <= room
    separator = " · " if detailed else " "
    row: Row = [("dim", "  ")] if len(full if detailed else keys) + 2 <= room else []
    extra = room - len(keys) - 2
    for index, (key, action) in enumerate(actions):
        if index:
            row.append(("dim", separator))
        row.append(("nodim", key))
        if detailed or (action in {"refresh", "open", "select"} and len(action) < extra):
            row.append(("dim", " " + action))
    if suffix:
        row.append(("dim", suffix))
    return row


def lines(rows: list[Row], width: int, *, color: bool) -> FormattedText:
    """Clip by cells without allowing server-provided controls or newlines."""
    result = FormattedText()
    for i, row in enumerate(rows):
        if i:
            result.append(("", "\n"))
        room = width
        for style, text in row:
            clipped = fit(text, room)
            result.append(
                (
                    (style or "dim")
                    if color
                    else " ".join(word for word in style.split() if not word.startswith("ansi")),
                    clipped,
                )
            )
            room -= get_cwidth(clipped)
            if room <= 0:
                break
    return result


def columns(label: str, value: str, width: int, *, selected: bool = False) -> Row:
    """Align values across the page and keep selection independent of colour."""
    stop = min(30, max(width * 3 // 5, min(19, width - 9)))
    prefix = "  \u276f " if selected else "    "
    left = fit(prefix + label, stop - 1)
    right = fit(value, width - stop)
    return [
        ("ansicyan bold" if selected else "", left + " " * (stop - get_cwidth(left))),
        ("ansicyan bold" if selected else "", right),
    ]


def _meter(ratio: float, size: int, color: str) -> Row:
    percent = "<1%" if 0 < ratio < _ONE_PERCENT else f"{ratio:.0%}"
    filled, fraction = divmod(max(int(ratio > 0), round(size * 8 * min(1, ratio))), 8)
    bar = "█" * filled + " ▏▎▍▌▋▊▉"[fraction].strip()
    return [
        ("", "  "),
        (color, bar),
        ("dim", "░" * (size - len(bar)) + "  "),
        (color, percent),
        ("dim", " used"),
    ]


def _window(label: str, unit: str, raw: object, width: int, mode: TimeFormat) -> list[Row]:
    unavailable = [[("bold", f"  {label}"), ("", "   Unavailable")]]
    if not isinstance(raw, dict):
        return unavailable
    try:
        return _values(label, unit, raw, width, mode)
    except TypeError, ValueError, OverflowError, OSError:
        return unavailable


def _values(
    label: str, unit: str, raw: dict[str, object], width: int, mode: TimeFormat
) -> list[Row]:
    used, limit = raw.get("used", 0), raw.get("limit")
    if not isinstance(used, int) or (limit is not None and not isinstance(limit, int)):
        raise TypeError
    used = max(0, used)
    amount = format_amount(used, unit=unit)
    ratio = used / limit if limit and limit > 0 else 0
    color = usage_color(ratio * 100) or "nodim"
    figures: Row = [(color, amount)]
    if limit and limit > 0:
        figures.extend([("dim", " / "), ("nodim", format_amount(limit, unit=unit))])
    if unit == "tokens":
        figures.append(("dim", " tokens"))
    # Both lines share a left-aligned value column after the track.
    figures_width = sum(len(value) for _, value in figures)
    column = width - max(len("99.99M / 99.99M tokens"), figures_width)
    if column < len(label) + 2:
        column = width - figures_width
    space = column - len(label)
    rows: list[Row] = [[("bold", f"  {label}")]]
    if space > 1:
        rows[0].extend([("", " " * space), *figures])
    else:
        rows.append([("", "  "), *figures])
        column = width - len("100% used")
    if limit is None or limit <= 0:
        rows.append([("", "  Unlimited")])
        return rows
    rows.append(_meter(ratio, max(1, column - 2), color))
    reset = raw.get("resets", raw.get("resets_at"))
    if isinstance(reset, int | float) and reset > 0:
        rows.append([("dim", "  Resets "), ("nodim", format_local_reset(reset, time_format=mode))])
    return rows


def status_rows(details: tuple[tuple[str, str], ...], width: int) -> list[Row]:
    """Keep long gateway addresses and file paths available on narrow screens."""
    stop = min(22, width // 3)
    rows: list[Row] = []
    for label, value in details:
        name = fit("  " + label, stop - 1)
        text = " ".join(sanitize_terminal(value).splitlines()).expandtabs(2)
        chunks = chop_cells(text, max(2, width - stop - 1)) or [""]
        rows.append([("dim", name + " " * (stop - get_cwidth(name))), ("", chunks[0])])
        rows.extend([("", " " * stop + chunk)] for chunk in chunks[1:])
    return rows


def _wrap_usage(row: Row, width: int) -> list[Row]:
    text = "".join(value for _, value in row)
    if get_cwidth(text) <= width:
        return [row]
    # Retain the style of each value when a line wraps between a count and its unit.
    result: list[Row] = []
    start = 0
    for line in wrap(text.strip(), max(1, width - 2), replace_whitespace=False):
        start = text.index(line, start)
        end = start + len(line)
        parts: Row = [("", "  ")]
        offset = 0
        for style, value in row:
            if offset < end and offset + len(value) > start:
                parts.append((style, value[max(0, start - offset) : end - offset]))
            offset += len(value)
        result.append(parts)
        start = end
    return result


def usage_rows(
    data: dict[str, object], width: int, room: int, mode: TimeFormat = "12h"
) -> list[Row]:
    """Render account limits in two groups without inventing unavailable windows."""
    tier = " ".join(sanitize_terminal(str(data.get("tier") or "")).split())
    title = f"Token usage ({tier})" if tier else "Token usage"
    heading: Row = [("ansicyan bold", "  " + title)]
    if data.get("paused"):
        heading.append(("ansiyellow bold", "  Paused"))
    rows: list[Row] = [heading]
    transfers = False
    for key, label, unit in _WINDOWS:
        if unit == "bytes" and key not in data:
            continue
        if unit == "bytes" and not transfers:
            transfers = True
            rows.extend([[], [("ansicyan bold", "  Hourly transfers (cloud workspace)")]])
        rows.append([])
        rows.extend(_window(label, unit, data.get(key), min(_CAP, width - 4), mode))
    rows = [part for row in rows for part in _wrap_usage(row, width)]
    for index in range(len(rows) - 1, -1, -1):
        if len(rows) <= room:
            break
        if not rows[index]:
            rows.pop(index)
    return rows
