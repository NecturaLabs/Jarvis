#!/usr/bin/env python3
"""Measure how well the model reads pictures at Strata's picture budget (`vision.max_tokens`).

The picture set is drawn here, the same every run, with no personal content: screenshots with
small text (a terminal, a settings dialog, a code editor, a spreadsheet), a document page with a
footnote in small print, a bar chart, a scene of shapes to count (the stand-in for a photo) and a
large title as the control. Each picture goes through `jarvis.pictures.prepare`, as a picture
Jarvis sends does, then to Strata's chat endpoint with one question whose answer is known. The
model answers with thinking off, and the answer is right when it matches the case's pattern.

For each case it records whether each run was right, the seconds the first run took (the picture
is read then; Strata keeps what its reader made of a picture it saw, so later runs skip the
reader), the image tokens Strata counted (the prompt's tokens less the same question without the
picture) and the highest RAM the picture reader held. The budget is whatever the Strata at
`--base-url` was started with: run once per budget, restarting Strata between runs, and compare
the JSON files.

    uv run python tools/picture_bench.py --label cpu-300 --json /tmp/cpu-300.json
    uv run python tools/picture_bench.py --pictures-only --out /tmp/pictures  # look at the set

It sends requests to a Strata server only; it writes nothing but `--json` and `--out`.
"""

import argparse
import base64
import io
import json
import re
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from PIL import Image, ImageDraw, ImageFont

from jarvis.pictures import MAX_SIDE, prepare
from jarvis.secretfile import read_api_key

SANS = "/usr/share/fonts/liberation/LiberationSans-Regular.ttf"
SANS_BOLD = "/usr/share/fonts/liberation/LiberationSans-Bold.ttf"
SERIF = "/usr/share/fonts/liberation/LiberationSerif-Regular.ttf"
MONO = "/usr/share/fonts/liberation/LiberationMono-Regular.ttf"
BOLT_ROW = 17  # the table row the question asks about
READER_NAMES = ("strata-vision", "strata-vision-hip")
ASK = "Answer in a few words only, with no explanation."


@dataclass(frozen=True, slots=True)
class Case:
    """One picture, its question and the pattern a right answer matches."""

    name: str
    picture: Image.Image
    question: str
    answer: str  # a regular expression, matched case-insensitively


def _font(path: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(path, size)


def _filler(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], size: int, skip: int) -> int:
    """Fill `box` with lines of plain log text, all but line `skip`; return that line's top."""
    font = _font(MONO, size)
    words = [
        "info",
        "worker",
        "started",
        "queue",
        "drained",
        "cache",
        "warm",
        "request",
        "served",
        "in",
        "ms",
        "retry",
        "scheduled",
        "socket",
        "opened",
        "handshake",
        "complete",
        "index",
        "rebuilt",
        "snapshot",
        "saved",
        "metrics",
        "flushed",
    ]
    x0, y0, x1, y1 = box
    y, n, left = y0, 0, y0
    while y < y1 - size:
        if n == skip:
            left, y, n = y, y + int(size * 1.45), n + 1
            continue
        line = " ".join(words[(n * 7 + k) % len(words)] for k in range(9 + n % 5))
        draw.text(
            (x0, y),
            f"[{10 + n % 50:02d}:{n % 60:02d}:{(n * 13) % 60:02d}] {line}",
            font=font,
            fill=(170, 178, 186),
        )
        y += int(size * 1.45)
        n += 1
    del x1
    return left


def terminal() -> Case:
    """A 2560x1440 screen with a terminal of 14-pixel text; one line has the error code."""
    image = Image.new("RGB", (2560, 1440), (36, 40, 46))
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, 2560, 30), fill=(20, 22, 26))
    draw.rectangle((60, 70, 1700, 1380), fill=(16, 18, 22))
    y = _filler(draw, (80, 90, 1680, 1360), 14, skip=41)
    draw.text(
        (80, y),
        "error: build failed with code E4817 in module parser",
        font=_font(MONO, 14),
        fill=(235, 110, 100),
    )
    return Case("terminal", image, "What error code does the terminal show?", r"E\s*4817")


def dialog() -> Case:
    """A 2560x1440 desktop with a small settings dialog of 13-pixel labels."""
    image = Image.new("RGB", (2560, 1440), (58, 84, 110))
    draw = ImageDraw.Draw(image)
    draw.rectangle((1500, 500, 1980, 820), fill=(244, 244, 246), outline=(160, 160, 170))
    draw.rectangle((1500, 500, 1980, 528), fill=(220, 222, 228))
    small = _font(SANS, 13)
    draw.text((1512, 507), "Connection settings", font=small, fill=(30, 30, 30))
    rows = [
        ("Host name", "backup.example.org"),
        ("Server port", "47213"),
        ("Protocol", "TLS 1.3"),
        ("Timeout", "30 s"),
        ("User", "service"),
    ]
    for i, (label, value) in enumerate(rows):
        y = 550 + i * 44
        draw.text((1520, y), label, font=small, fill=(60, 60, 60))
        draw.rectangle((1660, y - 4, 1960, y + 18), fill=(255, 255, 255), outline=(190, 190, 196))
        draw.text((1666, y), value, font=small, fill=(20, 20, 20))
    return Case("dialog", image, "What server port is set in the dialog?", r"47\s*,?213")


def editor() -> Case:
    """A 2560x1440 code editor with 13-pixel code; one line sets the constant asked about."""
    image = Image.new("RGB", (2560, 1440), (30, 32, 38))
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, 260, 1440), fill=(24, 26, 31))
    mono = _font(MONO, 13)
    lines = [
        f"def handler_{i}(request):"
        if i % 6 == 0
        else f"    value_{i} = compute(request, step={i})"
        for i in range(60)
    ]
    lines[23] = "TIMEOUT_MS = 7350"
    for i, line in enumerate(lines):
        draw.text((300, 40 + i * 22), f"{i + 1:>3}  {line}", font=mono, fill=(200, 205, 212))
    return Case("editor", image, "What value is assigned to TIMEOUT_MS in the code?", r"7\s*,?350")


def spreadsheet() -> Case:
    """A 1920x1080 table of 24 rows in 13-pixel text; the question names one row."""
    image = Image.new("RGB", (1920, 1080), (255, 255, 255))
    draw = ImageDraw.Draw(image)
    small = _font(SANS, 13)
    items = [
        "Washer M4",
        "Nut M5",
        "Screw M3",
        "Bolt M8",
        "Rivet 4mm",
        "Spacer 10",
        "Hinge A",
        "Bracket L",
    ]
    for row in range(25):
        y = 40 + row * 34
        draw.line((40, y, 1880, y), fill=(210, 210, 214))
        if row == 0:
            cells = ["Part", "Supplier", "Quantity", "Unit price", "Shelf"]
        else:
            name = "Bolt M6" if row == BOLT_ROW else f"{items[row % len(items)]}-{row}"
            quantity = "286" if row == BOLT_ROW else str(100 + (row * 37) % 400)
            cells = [
                name,
                f"Supplier {row % 5 + 1}",
                quantity,
                f"{(row * 0.37) % 9 + 0.2:.2f}",
                f"S{row % 9}",
            ]
        for col, cell in enumerate(cells):
            draw.text((50 + col * 360, y + 9), cell, font=small, fill=(25, 25, 25))
    return Case(
        "spreadsheet",
        image,
        "In the table, what is the quantity for the part named Bolt M6?",
        r"\b286\b",
    )


def document() -> Case:
    """An A4 page at 150 dpi with 22-pixel text and a 15-pixel footnote holding the total."""
    image = Image.new("RGB", (1240, 1754), (252, 252, 250))
    draw = ImageDraw.Draw(image)
    body = _font(SERIF, 22)
    draw.text((120, 110), "Quarterly maintenance report", font=_font(SERIF, 40), fill=(20, 20, 20))
    sentence = (
        "The inspection covered every pump, valve and filter on the site, and found them in "
        "working order. "
    )
    for i in range(34):
        draw.text((120, 200 + i * 38), sentence[: 60 + (i * 7) % 30], font=body, fill=(40, 40, 40))
    draw.line((120, 1560, 500, 1560), fill=(80, 80, 80))
    draw.text(
        (120, 1575),
        "1. Invoice total for parts and labour: 3,862.50, payable within 30 days.",
        font=_font(SERIF, 15),
        fill=(40, 40, 40),
    )
    return Case(
        "document", image, "What invoice total does the footnote give?", r"3\s*,?\s*862[.,]50"
    )


def chart() -> Case:
    """A 1600x1000 bar chart with each bar's value written above it."""
    image = Image.new("RGB", (1600, 1000), (255, 255, 255))
    draw = ImageDraw.Draw(image)
    months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug"]
    values = [412, 388, 455, 431, 467, 519, 498, 476]
    label = _font(SANS, 16)
    draw.text((80, 30), "Orders per month", font=_font(SANS_BOLD, 26), fill=(20, 20, 20))
    for i, (month, value) in enumerate(zip(months, values, strict=True)):
        x = 120 + i * 175
        top = 900 - int(value * 1.5)
        draw.rectangle((x, top, x + 110, 900), fill=(70, 120, 180))
        draw.text((x + 30, top - 24), str(value), font=label, fill=(20, 20, 20))
        draw.text((x + 35, 912), month, font=label, fill=(20, 20, 20))
    return Case("chart", image, "What number is written above the tallest bar?", r"\b519\b")


def shapes() -> Case:
    """A 1600x1200 scene of shapes: seven small red circles among other shapes and colours."""
    image = Image.new("RGB", (1600, 1200), (236, 232, 220))
    draw = ImageDraw.Draw(image)
    red = [(180, 200), (620, 150), (1380, 260), (300, 860), (820, 640), (1220, 980), (1480, 720)]
    for x, y in red:
        draw.ellipse((x - 26, y - 26, x + 26, y + 26), fill=(205, 40, 40))
    others = [
        (420, 420, "square"),
        (1000, 300, "circle"),
        (700, 1000, "square"),
        (1150, 560, "triangle"),
        (260, 560, "circle"),
        (960, 860, "triangle"),
        (1420, 1060, "square"),
    ]
    for x, y, kind in others:
        if kind == "square":
            draw.rectangle((x - 30, y - 30, x + 30, y + 30), fill=(40, 90, 190))
        elif kind == "circle":
            draw.ellipse((x - 28, y - 28, x + 28, y + 28), fill=(60, 160, 80))
        else:
            draw.polygon([(x, y - 34), (x - 32, y + 26), (x + 32, y + 26)], fill=(205, 40, 40))
    return Case(
        "shapes",
        image,
        "How many red circles are in the picture? Answer with a number.",
        r"\b(7|seven)\b",
    )


def title() -> Case:
    """The control: a 1920x1080 picture whose one word is 120 pixels tall."""
    image = Image.new("RGB", (1920, 1080), (250, 246, 238))
    draw = ImageDraw.Draw(image)
    draw.text((560, 440), "LIGHTHOUSE", font=_font(SANS_BOLD, 120), fill=(30, 50, 80))
    return Case("title", image, "What word is written in the picture?", r"lighthouse")


def cases() -> list[Case]:
    """Return the picture set, drawn the same way every run."""
    return [title(), shapes(), chart(), document(), spreadsheet(), dialog(), editor(), terminal()]


class ReaderMemory:
    """Samples the picture reader's resident memory every 0.2 s and keeps the highest."""

    def __init__(self) -> None:
        """Start empty; `start` begins sampling."""
        super().__init__()
        self.peak_mib = 0.0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        """Begin sampling on a thread of its own."""
        self._thread.start()

    def stop(self) -> float:
        """Stop sampling and return the highest memory seen, in MiB."""
        self._stop.set()
        self._thread.join()
        return self.peak_mib

    def _run(self) -> None:
        while not self._stop.wait(0.2):
            for process in Path("/proc").iterdir():
                if not process.name.isdigit():
                    continue
                try:
                    status = (process / "status").read_text(encoding="utf-8")
                except OSError:
                    continue
                name = status.split("\n", 1)[0].removeprefix("Name:").strip()
                if not any(name.startswith(reader[:15]) for reader in READER_NAMES):
                    continue
                for line in status.splitlines():
                    if line.startswith("VmRSS:"):
                        self.peak_mib = max(self.peak_mib, int(line.split()[1]) / 1024)


def ask(
    base_url: str, key: str, question: str, picture: bytes | None, mime: str
) -> tuple[str, int, float]:
    """Return the model's answer, the prompt's tokens and the seconds the request took."""
    content: list[dict[str, Any]] = [{"type": "text", "text": f"{question} {ASK}"}]
    if picture is not None:
        url = f"data:{mime};base64,{base64.b64encode(picture).decode('ascii')}"
        content.insert(0, {"type": "image_url", "image_url": {"url": url}})
    body = {
        "messages": [{"role": "user", "content": content}],
        "max_tokens": 48,
        "temperature": 0.7,
        "reasoning_effort": "none",
        "chat_template_kwargs": {"enable_thinking": False},
        "stream": False,
    }
    started = time.monotonic()
    response = httpx.post(
        f"{base_url.rstrip('/')}/v1/chat/completions",
        json=body,
        headers={"Authorization": f"Bearer {key}"},
        timeout=600,
    )
    response.raise_for_status()
    reply = response.json()
    seconds = time.monotonic() - started
    text = str(reply["choices"][0]["message"].get("content") or "").strip()
    return text, int(reply.get("usage", {}).get("prompt_tokens", 0)), seconds


def run(args: argparse.Namespace) -> dict[str, Any]:
    """Run every case `args.runs` times and return the results."""
    key = read_api_key(args.key_file) or ""
    warm = prepare(_encoded(Image.new("RGB", (64, 64), (200, 30, 30))), "warm.png")
    ask(args.base_url, key, "What colour is this square?", warm.data, warm.mime)  # reader start
    results: list[dict[str, Any]] = []
    for case in cases():
        picture = prepare(_encoded(case.picture), f"{case.name}.png", max_side=args.max_side)
        _, plain_tokens, _ = ask(args.base_url, key, case.question, None, "")
        memory = ReaderMemory()
        memory.start()
        runs: list[dict[str, Any]] = []
        for _ in range(args.runs):
            answer, tokens, seconds = ask(
                args.base_url, key, case.question, picture.data, picture.mime
            )
            right = re.search(case.answer, answer, re.IGNORECASE) is not None
            runs.append(
                {
                    "answer": answer,
                    "right": right,
                    "seconds": round(seconds, 2),
                    "image_tokens": tokens - plain_tokens,
                }
            )
        peak = memory.stop()
        row: dict[str, Any] = {
            "case": case.name,
            "sent": f"{picture.width}x{picture.height}",
            "right": sum(int(r["right"]) for r in runs),
            "runs": runs,
            "first_s": runs[0]["seconds"],
            "image_tokens": runs[0]["image_tokens"],
            "reader_peak_mib": round(peak),
        }
        results.append(row)
        print(
            f"{case.name:12} {row['right']}/{args.runs} right  first {row['first_s']:6.2f} s  "
            f"{row['image_tokens']:5} image tokens  reader {row['reader_peak_mib']} MiB  "
            f"{runs[0]['answer'][:60]!r}",
            flush=True,
        )
    total = sum(int(r["right"]) for r in results)
    print(f"{args.label}: {total}/{len(results) * args.runs} right", flush=True)
    return {"label": args.label, "runs": args.runs, "cases": results, "right": total}


def _encoded(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


def main() -> int:
    """Draw the picture set, or measure the Strata at `--base-url` on it."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--base-url", default="http://127.0.0.1:8080")
    parser.add_argument(
        "--key-file", type=Path, default=Path("~/.local/state/jarvis/strata.env").expanduser()
    )
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument(
        "--max-side", type=int, default=MAX_SIDE, help="longest side Jarvis sends a picture at"
    )
    parser.add_argument("--label", default="run")
    parser.add_argument("--json", type=Path)
    parser.add_argument(
        "--pictures-only", action="store_true", help="write the picture set to --out and stop"
    )
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if args.pictures_only:
        if args.out is None:
            parser.error("--pictures-only needs --out")
        args.out.mkdir(parents=True, exist_ok=True)
        for case in cases():
            case.picture.save(args.out / f"{case.name}.png")
        return 0
    result = run(args)
    if args.json is not None:
        args.json.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
