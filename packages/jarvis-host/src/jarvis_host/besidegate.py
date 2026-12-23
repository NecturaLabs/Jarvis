"""Asks the gate in Rust about each call beside Python's, and logs where they differ (ADR 0086).

Python decides. A call is told to `jarvis-tools` by a thread of its own, so nothing waits for the
answer, and a call that finds the queue full is not compared.
"""

from __future__ import annotations

import functools
import logging
import queue
import threading
from typing import TYPE_CHECKING, Any, Final

from jarvis.gatewire import reason_of
from jarvis.logline import event

if TYPE_CHECKING:
    from jarvis.config_tools import ToolsConfig
    from jarvis.operations import Result
    from jarvis_host.toolprogram import ToolProgram

LOG = logging.getLogger(__name__)
NAME: Final = "gate"  # the call that `host-rs/tools` answers with `jarvis-gate`
WITHIN_S: Final = 5.0
WAITING: Final = 16  # calls that wait to be compared; each may hold all that a request read


class BesideGate:
    """Compares what Rust says of a call with what Python decided."""

    def __init__(self, program: ToolProgram) -> None:
        """Use `program`, which starts with the first call."""
        super().__init__()
        self._program = program
        self._asked = queue.Queue[tuple[dict[str, Any], str]](WAITING)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def __call__(self, asked: dict[str, Any], refused: Result | None) -> None:
        """Compare later: `refused` is what Python answered, None for a call that may run."""
        with self._lock:
            if self._thread is None:
                thread = threading.Thread(target=self._go_on, name="gate", daemon=True)
                thread.start()  # the next call tries again when there is no room for one now
                self._thread = thread
        try:
            self._asked.put_nowait((asked, "" if refused is None else refused.text))
        except queue.Full:
            event(LOG, "gate.compare.skipped", "A call was not compared: too many wait")

    def settle(self) -> None:
        """Wait until each call told so far was compared."""
        self._asked.join()

    def _go_on(self) -> None:
        while True:
            asked, text = self._asked.get()
            try:
                self.compare(asked, text)
            except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - no comparison may end the next ones
                tool = asked["tool"]["name"]
                event(LOG, "gate.compare.failed", "No answer to compare", tool=tool, error=exc)
            finally:
                self._asked.task_done()

    def compare(self, asked: dict[str, Any], text: str) -> None:
        """Ask Rust about a call, and log a difference without a word of what was asked."""
        tool = asked["tool"]["name"]
        said = self._program.call(NAME, asked, session=NAME, within=WITHIN_S, only_reads=True)
        if not said:
            event(LOG, "gate.compare.failed", "No answer to compare", tool=tool)
            return
        theirs: str = said["refusal"]["text"] if said["refusal"] else ""
        if theirs != text or said["runs"] is not (not text):
            event(
                LOG,
                "gate.differed",
                "The gates in Python and in Rust decided differently, and Python's holds",
                level=logging.WARNING,
                tool=tool,
                python=reason_of(text),
                rust=reason_of(theirs),
            )


def beside(tools: ToolsConfig) -> BesideGate | None:
    """Return what compares, when `[tools] gate` says so."""
    if tools.gate != "compare":
        return None  # Python decides alone, or Rust does (`rustgate`)
    from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

    return _of(toolprogram.shared(toolprogram.chosen(tools), use=NAME))


@functools.cache
def _of(program: ToolProgram) -> BesideGate:
    """Return the one that asks `program`, however many registries tell it their calls."""
    return BesideGate(program)
