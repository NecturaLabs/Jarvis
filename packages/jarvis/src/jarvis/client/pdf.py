"""Rebuild simple text PDFs from redacted pixels in a new document."""

from __future__ import annotations

import io
import math
import os
import subprocess
import sys
import tempfile
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from itertools import pairwise
from typing import TYPE_CHECKING

from PIL import Image, ImageDraw

from jarvis import contract
from jarvis.client import documents
from jarvis.client.sought import TELLING, Sought, beside_label, label

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

    from jarvis.operations import Operation

_COLUMN_TOLERANCE = 8
_ROW_TOLERANCE = 4
_COLUMN_GAP = 48
_TSV_COLUMNS = 12
_MAX_POINTS = 1440
_MAX_PAGES = 10
_MAX_AREA = 5000000
_HEADER_ROWS = 2
_BINARIES = ("bwrap", "prlimit", "pdftotext", "pdftoppm", "pdfimages", "pdffonts")
_FILTER_BYTES = 32 * 1024 * 1024
_PICTURE_BYTES = 2 * _FILTER_BYTES  # of the largest page, three for each pixel
type Box = tuple[float, float, float, float]


def available() -> bool:
    """The isolated PDF reader needs the local Linux Poppler tools."""
    return sys.platform == "linux" and all(
        os.access("/usr/bin/" + name, os.X_OK) for name in _BINARIES
    )


def extract(data: bytes, mode: str, page: int = 1) -> bytes:
    """Read a single PDF over stdin in a private, offline namespace.

    Raises:
        ValueError: the reader failed or exceeded its limits.
    """
    sandbox_temp = "/tmp"  # ruff: ignore[hardcoded-temp-file] - private tmpfs in the sandbox
    interval = ["-f", str(page), "-l", str(page)]
    args = {
        "images": ["pdfimages", "-list", "-"],
        "layout": ["pdftotext", "-cropbox", "-tsv", "-", "-"],
        "render": ["pdftoppm", "-cropbox", "-singlefile", *interval, "-r", "216", "-"],
        "fonts": ["pdffonts", "-"],
        "written": ["pdftotext", "-cropbox", "-raw", "-", "-"],
        "straight": ["pdftotext", "-cropbox", "-raw", "-nodiag", "-", "-"],
        "text": ["pdftotext", "-", "-"],
    }[mode]
    most = _PICTURE_BYTES if mode == "render" else _FILTER_BYTES
    namespace = ["/usr/bin/bwrap", "--unshare-all", "--die-with-parent", "--new-session"]
    namespace.extend(["--ro-bind", "/usr", "/usr", "--ro-bind", "/etc/fonts", "/etc/fonts"])
    namespace.extend(["--ro-bind-try", *["/var/cache/fontconfig"] * 2])  # or it is made each time
    for lib in ("/lib", "/lib64"):
        namespace.extend(["--symlink", "usr/lib", lib])
    namespace.extend(["--proc", "/proc", "--dev", "/dev"])
    limits = ["/usr/bin/prlimit", "--as=805306368", "--cpu=12", f"--fsize={most}"]
    cmd = [
        *namespace,
        "--tmpfs",
        sandbox_temp,
        "--chdir",
        sandbox_temp,
        *limits,
        "--",
        "/usr/bin/" + args[0],
        *args[1:],
    ]
    with tempfile.TemporaryFile() as out:
        try:
            subprocess.run(
                cmd,
                input=data,
                stdout=out,
                stderr=subprocess.DEVNULL,
                env={"HOME": sandbox_temp, "LANG": "C", "PATH": "/usr/bin"},
                check=True,
                timeout=18,
            )
        except subprocess.SubprocessError as exc:
            raise ValueError(
                "PDF processing failed. Check the file and local Poppler support."
            ) from exc
        if out.tell() >= most:
            raise ValueError("PDF reader output exceeded the limit.")
        out.seek(0)
        return out.read()


@dataclass
class Page:
    """Page size and rectangles in PDF points relative to the crop box."""

    width: float
    height: float
    masks: list[Box] = field(default_factory=list)


def _joined(boxes: list[Box]) -> Box:
    left, top, right, bottom = zip(*boxes, strict=True)
    return min(left), min(top), max(right), max(bottom)


@dataclass
class Line:
    """Keep Poppler word boxes paired with their offsets in one line."""

    text: str = ""
    words: list[tuple[int, int, Box]] = field(default_factory=list)

    def add(self, text: str, box: Box) -> None:
        """Append a word and its location. Letters set wide apart come one by one."""
        spread = False
        if self.words:
            start, end, last = self.words[-1]
            spread = len(text) == end - start == 1 and box[0] - last[2] < last[3] - last[1]
        if self.text and not spread:
            self.text += " "
        start = len(self.text)
        self.text += text
        self.words.append((start, len(self.text), box))

    def box(self, start: int, end: int) -> Box:
        """Cover the complete words in a match."""
        return _joined([box for a, b, box in self.words if b > start and a < end])

    @property
    def whole(self) -> Box:
        """Cover the line."""
        return _joined([box for _, _, box in self.words])


def _below(lines: list[Line], own: list[str], i: int, *, given: bool) -> list[int]:
    """Return the lines of the column below a label that it tells of."""
    name, (left, _, right, bottom) = own[i], lines[i].whole
    under = []
    for j, line in enumerate(lines):
        x, y, end, _ = line.whole
        aligned = min(abs(x - left), abs(end - right), abs(x + end - left - right) / 2)
        if j != i and y >= bottom - 1 and aligned <= _COLUMN_TOLERANCE:
            under.append((y, j))
    found, reached = [], bottom
    for n, (y, j) in enumerate(sorted(under)):
        x, _, _, end = lines[j].whole
        if own[j] or y > reached + _COLUMN_GAP:
            break
        near = y <= bottom + 24 and abs(x - left) <= _COLUMN_TOLERANCE
        if near or (not given and (n == 0 or beside_label(name, lines[j].text)[0])):
            found.append(j)
        reached = end
    return found


def _labels(lines: list[Line]) -> list[str]:
    """Return the field that a label tells each line of: the next in its row, or those below it."""
    own = [label(line.text) for line in lines]
    told = [""] * len(lines)
    for i, name in enumerate(own):
        if not name:
            continue
        _, top, right, _ = lines[i].whole
        row = sorted(
            (line.whole[0], j)
            for j, line in enumerate(lines)
            if not own[j] and abs(line.whole[1] - top) <= _ROW_TOLERANCE and line.whole[0] >= right
        )
        beside = [j for n, (x, j) in enumerate(row) if n == 0 or x <= right + 200]
        given = bool(row) and bool(beside_label(name, lines[row[0][1]].text)[1])
        for j in [*beside, *_below(lines, own, i, given=given)]:
            told[j] = told[j] or name
    return told


def _coded(line: str) -> bool:
    """Tell whether it is in a font's own numbers: a search finds nothing in it, a reader does."""
    count = sum(unicodedata.category(char) == "Cc" for char in line)
    return count > 1 and count * 2 >= len("".join(line.split()))


def named(fonts: bytes) -> None:
    """Refuse a font whose glyphs have numbers only: what they say is not known.

    Raises:
        ValueError: the file has such a font.
    """
    for row in fonts.decode(errors="replace").splitlines()[_HEADER_ROWS:]:
        # The name and the kind before these may hold spaces.
        *_, encoding, _embedded, _part, mapped, _object, _generation = row.split()
        if encoding.startswith("Identity") and mapped != "yes":
            raise ValueError("Text without letters.")


def straight(written: bytes, level: bytes, fields: Iterable[str]) -> None:
    """Refuse slanted text that may hold one of the fields.

    Its words come in pieces, so they are not covered.

    Raises:
        ValueError: there is such text.
    """
    lines = [Counter(map(str.strip, text.decode().splitlines())) for text in (written, level)]
    text = " ".join((lines[0] - lines[1]).elements())
    bare = "".join(text.split())
    digits = sum(char.isnumeric() for char in bare)
    for name in fields:
        if name == "email":
            found = not {"@", "\uff20", "\ufe6b"}.isdisjoint(bare)
        elif name == "phone":
            found = any(beside_label(name, one)[1] for one in (text, bare))
        else:
            found = digits >= TELLING
        if found:
            raise ValueError("Slanted text.")


def _mark(page: Page, lines: list[Line], fields: Sought, *, labels: bool) -> None:
    lines = [line for line in lines if line.words]
    if not lines:
        raise ValueError("Missing text layer.")
    if any(_coded(line.text) for line in lines):
        raise ValueError("Text without letters.")
    told = _labels(lines) if labels else [""] * len(lines)
    found = []
    for line, name in zip(lines, told, strict=True):
        spans = fields.spans(line.text, name)
        page.masks.extend(box for span in spans if (box := line.box(*span)) not in page.masks)
        found.append(spans)
    for i, (one, other) in enumerate(pairwise(lines) if labels else ()):
        a, b = one.whole, other.whole
        close = b[1] > a[1] and b[1] - a[3] < 1.5 * (a[3] - a[1])
        if not (close and b[0] < a[2] and a[0] < b[2]):
            continue
        name = told[i] if told[i] == "date_of_birth" else ""
        for pair in fields.across(one.text, other.text, found[i + 1], name):
            for line, (start, end) in zip((one, other), pair, strict=True):
                if start < end:
                    page.masks.append(line.box(start, end))


def _verify(pages: list[Page], counts: dict[str, int]) -> None:
    if (
        not pages
        or not counts
        or not all(counts.values())
        or sum(p.width * p.height for p in pages) > _MAX_AREA
    ):
        raise ValueError("Unsupported document or missing field.")


def plan(tsv: bytes, fields: set[str]) -> tuple[list[Page], dict[str, int]]:
    """Validate page geometry and locate requested fields before rendering.

    Raises:
        ValueError: the layout is unsupported or a selected field was not found.
    """
    pages: list[tuple[Page, list[Line]]] = []
    for row in tsv.decode().splitlines():
        cols = row.split("\t", 11)
        if cols[0] not in {"1", "4", "5"}:
            continue
        if len(cols) != _TSV_COLUMNS:
            raise ValueError("Invalid layout.")
        x, y, w, h = map(float, cols[6:10])
        if cols[0] == "1":
            pages.append((Page(w, h), []))
            if not (0 < w <= _MAX_POINTS and 0 < h <= _MAX_POINTS and len(pages) <= _MAX_PAGES):
                raise ValueError("Unsupported page size.")
        elif cols[0] == "4" and pages:
            pages[-1][1].append(Line())
        elif (
            pages
            and pages[-1][1]
            and 0 <= x < x + w <= pages[-1][0].width + 1
            and 0 <= y < y + h <= pages[-1][0].height + 1
            and cols[11]
        ):
            pages[-1][1][-1].add(cols[11], (x, y, x + w, y + h))
        else:
            raise ValueError("Invalid word coordinates.")
    sought = Sought(dict.fromkeys(fields, 0))
    for page, lines in pages:
        _mark(page, lines, sought, labels=True)
    counts = dict(sought.counts)
    for page, lines in pages:  # what a label told, where nothing names it
        _mark(page, lines, sought, labels=False)
    clean = [page for page, _ in pages]
    _verify(clean, counts)
    return clean, counts


def _render(data: bytes, n: int, page: Page) -> Image.Image:
    with Image.open(io.BytesIO(extract(data, "render", n)), formats=["PPM"]) as original:
        if original.size != (math.ceil(page.width * 3), math.ceil(page.height * 3)):
            raise ValueError("Rendering does not match text coordinates.")
        clean = Image.new("RGB", original.size)
        clean.paste(original)
    draw = ImageDraw.Draw(clean)
    for x, y, right, bottom in page.masks:
        draw.rectangle(
            (int(x * 3) - 3, int(y * 3) - 5, math.ceil(right * 3) + 3, math.ceil(bottom * 3) + 5),
            fill="#182e46",
        )
    return clean


def redact(data: bytes, fields: set[str]) -> documents.Conversion:
    """Save only clean page images, dropping original links, text, metadata and objects.

    Raises:
        ValueError: the PDF has embedded images or fails verification.
    """
    if not data.startswith(b"%PDF-") or len(extract(data, "images").splitlines()) != _HEADER_ROWS:
        raise ValueError("Requires a PDF without embedded images.")
    named(extract(data, "fonts"))
    pages, counts = plan(extract(data, "layout"), fields)
    straight(extract(data, "written"), extract(data, "straight"), fields)
    rendered = [_render(data, n, page) for n, page in enumerate(pages, 1)]
    out = io.BytesIO()
    rendered[0].save(
        out,
        "PDF",
        save_all=True,
        append_images=rendered[1:],
        resolution=216,
        quality=96,
        subsampling=0,
    )
    result = out.getvalue()
    if extract(result, "text").strip():
        raise ValueError("Unexpected text in output.")
    return result, len(pages), counts


def operation(root: Path, access: documents.Workspace) -> Operation:
    """Register isolated PDF redaction."""
    return documents.operation(
        root,
        access,
        "pdf",
        "Remove selected fields locally from a text PDF without embedded images. "
        "Create a new flattened PDF. No original links, metadata or selectable text.",
        convert=redact,
        report=contract.TEXTS["document"]["pdf"],
    )
