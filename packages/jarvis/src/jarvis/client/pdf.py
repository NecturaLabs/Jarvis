"""Rebuild simple text PDFs from redacted pixels in a new document."""

from __future__ import annotations

import io
import math
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from PIL import Image, ImageDraw

from jarvis.client import documents

if TYPE_CHECKING:
    from pathlib import Path

    from jarvis.operations import Operation

_COLUMN_TOLERANCE = 8
_ROW_TOLERANCE = 4
_TSV_COLUMNS = 12
_MAX_POINTS = 1440
_MAX_PAGES = 10
_MAX_AREA = 5000000
_IMAGE_HEADER_ROWS = 2
_BINARIES = ("bwrap", "prlimit", "pdftotext", "pdftoppm", "pdfimages")
_FILTER_BYTES = 32 * 1024 * 1024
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
        "render": ["pdftoppm", "-cropbox", "-singlefile", *interval, "-r", "216", "-png", "-"],
        "text": ["pdftotext", "-", "-"],
    }[mode]
    namespace = ["/usr/bin/bwrap", "--unshare-all", "--die-with-parent", "--new-session"]
    namespace.extend(["--ro-bind", "/usr", "/usr", "--ro-bind", "/etc/fonts", "/etc/fonts"])
    for lib in ("/lib", "/lib64"):
        namespace.extend(["--symlink", "usr/lib", lib])
    namespace.extend(["--proc", "/proc", "--dev", "/dev"])
    limits = ["/usr/bin/prlimit", "--as=805306368", "--cpu=12", f"--fsize={_FILTER_BYTES}"]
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
        if out.tell() >= _FILTER_BYTES:
            raise ValueError("PDF reader output exceeded the limit.")
        out.seek(0)
        return out.read()


@dataclass
class Page:
    """Page size and rectangles in PDF points relative to the crop box."""

    width: float
    height: float
    masks: list[Box] = field(default_factory=list)


@dataclass
class Line:
    """Keep Poppler word boxes paired with their offsets in one line."""

    text: str = ""
    words: list[tuple[int, int, Box]] = field(default_factory=list)

    def add(self, text: str, box: Box) -> None:
        """Append a word and its location."""
        if self.text:
            self.text += " "
        start = len(self.text)
        self.text += text
        self.words.append((start, len(self.text), box))

    def box(self, start: int, end: int) -> Box:
        """Cover the complete words in a match."""
        boxes = [box for a, b, box in self.words if b > start and a < end]
        return (
            min(b[0] for b in boxes),
            min(b[1] for b in boxes),
            max(b[2] for b in boxes),
            max(b[3] for b in boxes),
        )


def _mark(page: Page, lines: list[Line], counts: dict[str, int]) -> None:
    if not any(line.words for line in lines):
        raise ValueError("Missing text layer.")
    for key in counts:
        labels = documents.LABELS.get(key)
        anchors = [line.words[0][2] for line in lines if labels and labels.fullmatch(line.text)]
        for line in lines:
            if not line.words:
                continue
            x, y, _, _ = line.words[0][2]
            labeled = any(
                (abs(x - left) <= _COLUMN_TOLERANCE and bottom <= y <= bottom + 24)
                or (abs(y - top) <= _ROW_TOLERANCE and right <= x <= right + 200)
                for left, top, right, bottom in anchors
            )
            for start, end in documents.matches(line.text, key, labeled=labeled):
                page.masks.append(line.box(start, end))
                counts[key] += 1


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
    pages: list[Page] = []
    lines: list[Line] = []
    counts = dict.fromkeys(fields, 0)
    for row in tsv.decode().splitlines():
        cols = row.split("\t", 11)
        if cols[0] not in {"1", "4", "5"}:
            continue
        if len(cols) != _TSV_COLUMNS:
            raise ValueError("Invalid layout.")
        x, y, w, h = map(float, cols[6:10])
        if cols[0] == "1":
            if pages:
                _mark(pages[-1], lines, counts)
            lines = []
            pages.append(Page(w, h))
            if not (0 < w <= _MAX_POINTS and 0 < h <= _MAX_POINTS and len(pages) <= _MAX_PAGES):
                raise ValueError("Unsupported page size.")
        elif cols[0] == "4":
            lines.append(Line())
        elif (
            pages
            and lines
            and 0 <= x < x + w <= pages[-1].width + 1
            and 0 <= y < y + h <= pages[-1].height + 1
            and cols[11]
        ):
            lines[-1].add(cols[11], (x, y, x + w, y + h))
        else:
            raise ValueError("Invalid word coordinates.")
    if pages:
        _mark(pages[-1], lines, counts)
    _verify(pages, counts)
    return pages, counts


def _render(data: bytes, n: int, page: Page) -> Image.Image:
    with Image.open(io.BytesIO(extract(data, "render", n)), formats=["PNG"]) as original:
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
    if (
        not data.startswith(b"%PDF-")
        or len(extract(data, "images").splitlines()) != _IMAGE_HEADER_ROWS
    ):
        raise ValueError("Requires a PDF without embedded images.")
    pages, counts = plan(extract(data, "layout"), fields)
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
        report="pages. Flattened, no text layer, original metadata or links.",
    )
