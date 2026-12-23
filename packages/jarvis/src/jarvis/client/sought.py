"""What is taken out of a document, as `cli-rs/documents/src/matches.rs` does it.

The shapes are in `contracts/document.json`. Text is compared as a reader sees it; a span says where
in the text as it was.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from itertools import pairwise
from typing import TYPE_CHECKING, Final

from jarvis import contract

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

type Span = tuple[int, int]

_RULES = contract.DOCUMENT
VALUES: Final = {name: re.compile(shape, re.IGNORECASE) for name, shape in _RULES["values"].items()}
_LABELS = {name: re.compile(shape, re.IGNORECASE) for name, shape in _RULES["labels"].items()}
_WHOLE_LABELS = {
    name: re.compile(_RULES["before_label"] + f"(?:{shape})", re.IGNORECASE)
    for name, shape in _RULES["labels"].items()
}
# An address is looked for from its `@`: a long text without one took the square of its length.
_NAME, _HOST = (re.compile(shape) for shape in _RULES["values"]["email"].split("@"))
# The text after a number is part of the shape: a longer one would otherwise pass for a short one.
_PHONE = re.compile(rf"({_RULES['values']['phone']})(?:\D|\Z)", re.IGNORECASE)
_UNSEEN = re.compile(f"[{_RULES['unseen']}]")
_DASHES = re.compile(f"[{_RULES['dashes']}]")
# What only names or measures something in the file's own terms: a number, a colour, a GUID.
_TECHNICAL = re.compile(
    r"[-+]?[0-9]*\.?[0-9]+(?:[eE][-+]?[0-9]+)?|[0-9A-Fa-f]+"
    r"|\{?[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}\}?"
)
# Of writing without spaces, such as Chinese or Thai.
_UNSPACED = re.compile(
    r"[\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u2e80-\u9fff\uf900-\ufaff\U00020000-\U0003ffff]"
)
# Letters without a number in them, for the same reason. The last of them may belong to one.
_LETTERS = re.compile(r"(?<![\w./-])(?:[^\W\d]|[./-]){60,}+(?!\d)")
# A shorter record number or date may be anything where no label stands beside it.
TELLING: Final = 5

_LONGEST_LABEL = 160
_WIDEST = 256
_MAX_PLACES = 2_000_000  # that all cells take together; merged labels would take any number
_FULL_WIDTH = range(0xFF01, 0xFF5F)
_SERIAL_DAYS = (1000, 100_000)


def _plain(text: str) -> tuple[str, Sequence[int]]:
    """Return text with one kind of space, dash and digit, and where each character stood."""
    if text.isascii():
        return re.sub(r"\s", " ", text), range(len(text))
    seen: list[str] = []
    at: list[int] = []
    for i, char in enumerate(text):
        if _UNSEEN.match(char):
            continue
        if char.isspace():
            char = " "  # ruff: ignore[redefined-for-or-with-target] - the one kind of it
        elif _DASHES.match(char):
            char = "-"  # ruff: ignore[redefined-for-or-with-target] - the one kind of it
        elif ord(char) in _FULL_WIDTH:
            char = chr(ord(char) - 0xFEE0)  # ruff: ignore[redefined-for-or-with-target] - its plain form
        seen.append(char)
        at.append(i)
    return "".join(seen), at


def _phones(text: str) -> list[Span]:
    spans: list[Span] = []
    start = 0
    while found := _PHONE.search(text, start):
        if found.start() and text[found.start() - 1].isnumeric():
            start = found.start() + 1
            continue
        spans.append(found.span(1))
        start = found.end(1)
    return spans


def _emails(text: str) -> list[Span]:
    spans: list[Span] = []
    backwards, end = text[::-1], 0
    for at in (m.start() for m in re.finditer(r"@", text)):
        name = _NAME.match(backwards, len(text) - at, len(text) - end)
        if at >= end and name and (host := _HOST.match(text, at + 1)):
            spans.append(_emailed(text, (len(text) - name.end(), host.end())))
            end = host.end()
    return spans


def _emailed(text: str, span: Span) -> Span:
    """Leave the words around an address that are written without spaces."""
    start, end = span
    at = text.rindex("@", start, end)
    if text[at - 1].isascii():
        start = max([start, *(m.end() for m in _UNSPACED.finditer(text, start, at))])
    if text[at + 1].isascii() and (after := _UNSPACED.search(text, at + 1, end)):
        end = after.start() if "." in text[at + 1 : after.start()] else end
    return start, end


def _within(name: str, text: str, *, labeled: bool) -> list[Span]:
    if name in _LABELS and not labeled:
        return [
            # The label of "MRN-12345" is part of the number.
            (
                label.start() if name == "record_number" and value[0][0] == "-" else value.start(),
                value.end(),
            )
            for label in _LABELS[name].finditer(text)
            if (value := VALUES[name].match(text, label.end()))
        ]
    if name == "phone":
        return _phones(text)
    if name == "email":
        return _emails(text)
    if name == "record_number":
        text = _LETTERS.sub(lambda long: long[0][-4:].rjust(len(long[0])), text)
    return [m.span() for m in VALUES[name].finditer(text)]


def _is_day(text: str) -> bool:
    """Tell whether a sheet may hold a date of birth as this number of days."""
    try:
        return _SERIAL_DAYS[0] <= float(text) < _SERIAL_DAYS[1]
    except ValueError:
        return False


def bare(text: str) -> str:
    """Return a text as a reader sees it, without its spaces: a file may have them anywhere."""
    return _plain(text)[0].replace(" ", "")


def phrase(text: str, target: str) -> list[Span]:
    """Return where a phrase is in a text, both as a reader sees them."""
    (plain, at), sought = _plain(text), _plain(target)[0]
    if not sought:
        return []
    found = (m.span() for m in re.finditer(re.escape(sought), plain))
    return [(at[start], at[end - 1] + 1) for start, end in found]


def merged(spans: Iterable[Span]) -> list[Span]:
    """Return the spans in order, with those that overlap as one."""
    found: list[Span] = []
    for start, end in sorted(spans):
        if found and found[-1][1] > start:
            found[-1] = (found[-1][0], max(found[-1][1], end))
        else:
            found.append((start, end))
    return found


def label(text: str) -> str:
    """Return the field that a whole text, such as a cell's, is the label of, or ""."""
    if len(text) > _LONGEST_LABEL:
        return ""
    plain = _plain(text)[0].strip()
    return next((name for name, shape in _WHOLE_LABELS.items() if shape.fullmatch(plain)), "")


def beside_label(name: str, text: str) -> tuple[bool, list[Span]]:
    """Tell whether `text` is nothing but such a value, and where such values are in it."""
    plain = _plain(text)[0]
    found = _within(name, plain, labeled=True)
    whole = len(found) == 1 and plain[slice(*found[0])].strip() == plain.strip()
    return whole, found


@dataclass
class Sought:
    """The fields to take out, how often each was found, and the values that a label told."""

    counts: dict[str, int]
    known: set[tuple[str, str]] = field(default_factory=set)

    def again(self) -> Sought:
        """Return the same search with nothing found so far, to look a result over."""
        return replace(self, counts=dict.fromkeys(self.counts, 0), known=set(self.known))

    def _told(self, name: str, value: str) -> None:
        value = value.strip()
        if name in _LABELS and len(value) >= TELLING and any(c.isnumeric() for c in value):
            self.known.add((name, value.lower()))

    def _known(self, name: str, text: str) -> list[Span]:
        """Find a value where nothing names it too, once a label has told what it is."""
        if not self.known or name not in _LABELS:
            return []
        found: list[Span] = []
        for start, end in _within(name, text, labeled=True):
            after = start + text[start:end].find(" ") + 1
            for begin in dict.fromkeys((start, after)):
                if (name, text[begin:end].lower()) in self.known:
                    found.append((begin, end))
                    break
        return found

    def _look(self, text: str, near: str) -> dict[str, list[Span]]:
        return {
            name: merged([*_within(name, text, labeled=near == name), *self._known(name, text)])
            for name in self.counts
        }

    def spans(self, text: str, near: str = "") -> list[Span]:
        """Return where the fields are in text that stands beside or below the label `near`."""
        plain, at = _plain(text)
        spans: list[Span] = []
        for name, found in self._look(plain, near).items():
            self.counts[name] += len(found)
            for span in found:
                self._told(name, plain[slice(*span)])
            spans.extend(found)
        return [(at[start], at[end - 1] + 1) for start, end in merged(spans)]

    def across(
        self, first: str, second: str, have: list[Span], near: str
    ) -> list[tuple[Span, Span]]:
        """Return where the fields go on from one line to the next, as ranges of both.

        An address or number may have been broken at a mark in it. `have` is known of the second.
        """
        first = first.rstrip()
        last = first.rsplit(" ", 1)[-1]
        broken = last.endswith(("-", "@", "_", "/")) or (last.endswith(".") and "@" in last)
        spans: list[tuple[Span, Span]] = []
        for glue in ("", " ") if broken or second.startswith(("@", ".", "-")) else (" ",):
            begins, size = len(first) + len(glue), len(first)
            joined = first + glue + second
            plain, at = _plain(joined)
            for name, found in self._look(plain, near).items():
                for a, b in found:
                    start, end = at[a], at[b - 1] + 1
                    ours = (
                        (min(start, size), min(end, size)),
                        (max(start, begins) - begins, max(end, begins) - begins),
                    )
                    known = any(h[0] <= ours[1][0] and ours[1][1] <= h[1] for h in have)
                    crosses = start < size and end > begins
                    named = name in _LABELS and start >= begins and not known
                    if (crosses or named) and ours not in spans:
                        self._told(name, plain[a:b])
                        self.counts[name] += 1
                        spans.append(ours)
        return spans

    def cleared(self, name: str, value: str) -> None:
        """Count a whole cell that is taken out for the label over or beside it."""
        self.counts[name] += 1
        plain = _plain(value)[0]
        if name == "date_of_birth" and _is_day(plain):
            self.known.add((name, plain.strip()))
        for span in _within(name, plain, labeled=True):
            self._told(name, plain[slice(*span)])

    def is_day(self, value: str) -> bool:
        """Tell whether it is the date of birth, where a cell holds it as a bare number."""
        name = "date_of_birth"
        return name in self.counts and (name, value.strip()) in self.known and _is_day(value)

    def unseen(self, text: str, *, written: bool) -> list[Span]:
        """Return where they are in what a reader does not see at once, which is not counted.

        `written` tells that people write there; elsewhere a bare number is the file's own.
        """
        if not self.counts or (not written and _TECHNICAL.fullmatch(text.strip())):
            return []
        plain, at = _plain(text)
        spans = merged(span for found in self._look(plain, "").values() for span in found)
        return [(at[start], at[end - 1] + 1) for start, end in spans]


@dataclass
class Cell:
    """A cell of a table: what it says, and the columns it goes over."""

    row: int
    start: int
    end: int
    text: str


@dataclass(frozen=True)
class Told:
    """The field a label tells of another cell, `below` it or beside it."""

    name: str
    below: bool


def _fits(name: str, text: str, *, serial: bool, start: bool = False) -> bool:
    """Tell whether a cell holds nothing but such a value, or, with `start`, begins with it."""
    whole, spans = beside_label(name, text)
    if whole or (start and spans and (name == "date_of_birth" or spans[0][0] == 0)):
        return True
    return serial and name == "date_of_birth" and _is_day(text)


def _columns(cells: list[Cell], labels: list[str], order: list[int]) -> Iterable[list[int]]:
    columns: dict[int, list[int]] = {}
    places = 0
    for i in order:
        cell = cells[i]
        end = min(cell.end, cell.start + _WIDEST) if labels[i] else cell.start + 1
        places += end - cell.start
        if places > _MAX_PLACES:
            raise ValueError("Table too large.")
        for column in range(cell.start, end):
            columns.setdefault(column, []).append(i)
    return columns.values()


def told(cells: list[Cell], *, serial: bool) -> list[Told | None]:
    """Return which cells a label tells the field of.

    A label tells of the next filled cell of its row when that holds such a value, and of its column
    when one of the cells below does. `serial`: a date may be a bare number, as in a sheet.
    """
    found: list[Told | None] = [None] * len(cells)
    labels = [label(cell.text) for cell in cells]
    if not any(labels):
        return found

    order = sorted(
        (i for i, cell in enumerate(cells) if cell.text.strip()),
        key=lambda i: (cells[i].row, cells[i].start),
    )
    beside: set[int] = set()
    for i, following in pairwise(order):
        name = labels[i]
        if not name or labels[following] or cells[following].row != cells[i].row:
            continue
        if _fits(name, cells[following].text, serial=serial, start=True):
            found[following] = Told(name, below=False)
            beside.add(i)
    leftmost = min(cells[i].start for i in order)
    for column in _columns(cells, labels, order):
        heads = [n for n, i in enumerate(column) if labels[i]]
        for n, end in pairwise([*heads, len(column)]):
            i, below = column[n], column[n + 1 : end]
            values = sum(_fits(labels[i], cells[j].text, serial=serial) for j in below)
            if i in beside:
                is_head = values > 0 and values * 2 >= len(below)
            else:
                is_head = values > 0 or cells[i].start > leftmost
            for j in below if is_head else ():
                found[j] = found[j] or Told(labels[i], below=True)
    return found
