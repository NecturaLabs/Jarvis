# SPDX-FileCopyrightText: 2026 Jarvis contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""A progress line for the model's load, so a wait of a minute never looks like a hang.

Strata has no API that reports a load's progress, but its journal names each step, and one step
(copying the experts the card does not hold) counts layers. `stage` reads those lines; the bar shows
the step, the seconds so far and, once one load was measured, the time the last one took. Without
a counted step the bar moves by time against that measure and stops short of full until the load
ends. A line Strata does not write any more leaves the bar on time alone: nothing depends on it.
"""

from __future__ import annotations

import re
import sys
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Self

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from contextlib import AbstractContextManager
    from types import TracebackType
    from typing import TextIO

WIDTH = 20  # cells of the bar
TICK_S = 0.25
TIME_CAP = 0.95  # a bar moved only by time never shows full before the load ends
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

_LAYER = re.compile(r"copied cache complement through layer (\d+)/(\d+)")
_STAGES = (
    ("starting the engine", "Starting the engine"),
    ("loading the experts", "Reading the model into memory"),
    ("filling the GPU's expert cache", "Filling the graphics card's cache"),
    ("allocating", "Setting memory aside"),
    ("almost ready", "Almost ready"),
    ("session is up", "Ready"),
)


@dataclass(frozen=True, slots=True)
class Stage:
    """One step of a load: its words and, for a counted step, how far it is (0 to 1)."""

    text: str
    done: float | None = None


def stage(line: str) -> Stage | None:
    """Return the step a Strata journal line names, or None for a line that names none."""
    if found := _LAYER.search(line):
        layer, layers = int(found[1]), int(found[2])
        if layers > 0:
            return Stage(f"Copying experts, layer {layer} of {layers}", min(layer / layers, 1.0))
    lowered = line.lower()
    for marker, text in _STAGES:
        if marker.lower() in lowered:
            return Stage(text)
    return None


def render(step: Stage | None, seconds: float, expected: float | None, frame: int) -> str:
    """Return the progress line for a load `seconds` in."""
    if step is not None and step.done is not None:
        done = step.done
    elif expected:
        done = min(seconds / expected, TIME_CAP)
    else:
        done = None
    spin = SPINNER[frame % len(SPINNER)]
    words = step.text if step is not None else "Loading the model"
    took = f"{seconds:.0f} s" + (f" of about {expected:.0f} s" if expected else "")
    if done is None:
        return f"{spin} {words} · {took}"
    filled = round(done * WIDTH)
    return f"{spin} [{'█' * filled}{'░' * (WIDTH - filled)}] {words} · {took}"


class LoadBar:
    """Draw the progress line on a terminal while the model loads; a context manager.

    On anything but a terminal it draws nothing. The journal reader `journal` opens is closed
    when the bar ends.
    """

    def __init__(
        self,
        expected: float | None,
        journal: Callable[[], AbstractContextManager[Iterator[str]]],
        *,
        out: TextIO | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Show a load expected to take `expected` seconds (None: not measured yet).

        `journal` opens the model server's new journal lines (the caller's reader process, which
        closing it stops).
        """
        super().__init__()
        self._expected = expected
        self._journal = journal
        self._out = out if out is not None else sys.stderr
        self._clock = clock
        self._step: Stage | None = None
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._lines: AbstractContextManager[Iterator[str]] | None = None
        self._iterator: Iterator[str] | None = None
        self._lock = threading.Lock()

    def __enter__(self) -> Self:
        """Start drawing when the output is a terminal."""
        if not self._out.isatty():
            return self
        try:
            self._lines = self._journal()
            self._iterator = self._lines.__enter__()
        except OSError:
            self._lines = self._iterator = None
        for target in (self._follow, self._draw):
            thread = threading.Thread(target=target, name="jarvis-loadbar", daemon=True)
            thread.start()
            self._threads.append(thread)
        return self

    def __exit__(
        self,
        _kind: type[BaseException] | None,
        _error: BaseException | None,
        _trace: TracebackType | None,
    ) -> None:
        """Stop the reader and the drawing, and clear the line."""
        self._stop.set()
        if self._lines is not None:
            self._lines.__exit__(None, None, None)  # ends the reader, so `_follow` ends too
        for thread in self._threads:
            thread.join(timeout=2)
        if self._threads:
            self._out.write("\r\x1b[2K")
            self._out.flush()

    def _follow(self) -> None:
        if self._iterator is None:
            return
        for line in self._iterator:
            if self._stop.is_set():
                return
            if (found := stage(line)) is not None:
                with self._lock:
                    self._step = found

    def _draw(self) -> None:
        began = self._clock()
        frame = 0
        while not self._stop.wait(TICK_S):
            with self._lock:
                step = self._step
            line = render(step, self._clock() - began, self._expected, frame)
            self._out.write(f"\r\x1b[2K{line}")
            self._out.flush()
            frame += 1
