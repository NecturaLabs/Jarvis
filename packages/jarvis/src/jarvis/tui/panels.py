"""Responsive rows for the inline settings tabs, measured in terminal cells."""

from __future__ import annotations

from textwrap import wrap
from typing import Final

from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.utils import get_cwidth
from rich.cells import chop_cells

from jarvis.client.client import format_amount, format_local_reset
from jarvis.tui.console import sanitize_terminal
from jarvis.tui.viewport import fit

type Row = list[tuple[str, str]]

TABS: Final = ("Status", "Config", "Usage")
FULL_TABS: Final = 41
_CAP: Final = 74
_WINDOWS: Final = (
    ("five_hours", "Five hours", "tokens"),
    ("week", "Weekly", "tokens"),
    ("upload", "Uploads", "bytes"),
    ("download", "Downloads", "bytes"),
)


def tabs(active: str, width: int) -> Row:
    """Keep the active page visible even when only a single tab fits."""
    if width < len(" Status  Config  Usage "):
        return [("reverse bold", fit(f" {active} ", width))]
    row: Row = [("bold", "  Settings  ")] if width >= FULL_TABS else []
    for title in TABS:
        row.append(("reverse bold" if active == title else "", f" {title} "))
        if width >= FULL_TABS:
            row.append(("", "  "))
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
            result.append((style if color else style.replace("ansicyan", ""), clipped))
            room -= get_cwidth(clipped)
            if room <= 0:
                break
    return result


def columns(label: str, value: str, width: int, *, selected: bool = False) -> Row:
    """Align values across the page and keep selection independent of colour."""
    stop = min(30, width * 3 // 5)
    prefix = "  \u276f " if selected else "    "
    left = fit(prefix + label, stop - 1)
    right = fit(value, width - stop)
    return [
        ("ansicyan bold" if selected else "", left + " " * (stop - get_cwidth(left))),
        ("ansicyan" if selected else "", right),
    ]


def _meter(ratio: float, width: int) -> Row:
    percent = f"  {ratio:4.0%} used"
    size = max(1, width - len(percent))
    filled, fraction = divmod(round(size * 8 * min(1, ratio)), 8)
    bar = "█" * filled + " ▏▎▍▌▋▊▉"[fraction].strip()
    return [
        ("", "  "),
        ("ansicyan", bar),
        ("dim", "░" * (size - len(bar))),
        ("bold", percent),
    ]


def _window(label: str, unit: str, raw: object, width: int) -> list[Row]:
    unavailable = [[("bold", f"  {label}"), ("", "   Unavailable")]]
    if not isinstance(raw, dict):
        return unavailable
    try:
        return _values(label, unit, raw, width)
    except TypeError, ValueError, OverflowError, OSError:
        return unavailable


def _values(label: str, unit: str, raw: dict[str, object], width: int) -> list[Row]:
    used, limit = raw.get("used", 0), raw.get("limit")
    if not isinstance(used, int) or (limit is not None and not isinstance(limit, int)):
        raise TypeError
    used = max(0, used)
    amount = format_amount(used, unit=unit)
    if limit is not None and limit > 0:
        amount += " / " + format_amount(limit, unit=unit)
    if unit == "tokens":
        amount += " tokens"
    space = width - len(label) - len(amount)
    rows: list[Row] = [[("bold", f"  {label}")]]
    if space > 1:
        rows[0].append(("", " " * space + amount))
    else:
        rows.append([("", "  " + amount)])
    if limit is None or limit <= 0:
        rows.append([("ansicyan", "  Unlimited")])
        return rows
    rows.append(_meter(used / limit, width))
    reset = raw.get("resets", raw.get("resets_at"))
    if isinstance(reset, int | float) and reset > 0:
        rows.append([("", "  Resets " + format_local_reset(reset))])
    return rows


def status_rows(details: tuple[tuple[str, str], ...], width: int) -> list[Row]:
    """Keep long gateway addresses and file paths available on narrow screens."""
    stop = min(22, width // 3)
    rows: list[Row] = []
    for label, value in details:
        name = fit("  " + label, stop - 1)
        text = " ".join(sanitize_terminal(value).splitlines()).expandtabs(2)
        chunks = chop_cells(text, max(2, width - stop - 1)) or [""]
        rows.append([("", name + " " * (stop - get_cwidth(name))), ("", chunks[0])])
        rows.extend([("", " " * stop + chunk)] for chunk in chunks[1:])
    return rows


def _wrap_usage(row: Row, width: int) -> list[Row]:
    text = "".join(value for _, value in row)
    if get_cwidth(text) <= width:
        return [row]
    return [[(row[0][0], "  " + line)] for line in wrap(text.strip(), max(1, width - 2))]


def usage_rows(data: dict[str, object], width: int, room: int) -> list[Row]:
    """Render account limits in two groups without inventing unavailable windows."""
    tier = str(data.get("tier") or "—")
    heading: Row = [("bold", "  Token usage"), ("", f"  ·  Tier {tier}")]
    if data.get("paused"):
        heading.append(("bold", "  ·  Paused"))
    rows: list[Row] = [heading]
    transfers = False
    for key, label, unit in _WINDOWS:
        if unit == "bytes" and key not in data:
            continue
        if unit == "bytes" and not transfers:
            transfers = True
            rows.extend([[], [("bold", "  Transfers"), ("", "  ·  Hourly")]])
        rows.append([])
        rows.extend(_window(label, unit, data.get(key), min(_CAP, width - 4)))
    rows = [part for row in rows for part in _wrap_usage(row, width)]
    for index in range(len(rows) - 1, -1, -1):
        if len(rows) <= room:
            break
        if not rows[index]:
            rows.pop(index)
    return rows
