"""The looks of a watch through the Rust program `jarvis-tools` (ADR 0080).

The program looks at the process, the window and the picture, and compares them with the look
before. It keeps nothing: each look is handed what the last one left. Python keeps the list of
watches, asks the model about a picture and chooses when to speak, and does it all when there is no
program.
"""

from __future__ import annotations

import base64
import logging
import os
from dataclasses import asdict, replace
from typing import TYPE_CHECKING, Any, Final, override

from pydantic import TypeAdapter, ValidationError

from jarvis import contract
from jarvis.operations import OperationStoppedError
from jarvis_host.pc.rustdesktop import SCREEN
from jarvis_host.pc.rustprocesses import SESSION, RustProcesses
from jarvis_host.pc.screenshot import MAX_PICTURE_BYTES
from jarvis_host.pc.watch import AbandonedError, Look, ScreenWatch, window_identity

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis_host.pc.processes import ProcessOps
    from jarvis_host.pc.screenshot import ScreenshotOps
    from jarvis_host.pc.watch import Watch
    from jarvis_host.pc.windows import Win, WindowOps

LOG = logging.getLogger(__name__)
_TIMES: Final = contract.PROCESSES["watch"]
# For a program that hangs. It waits for each part of a look itself, and not nearly as long.
WITHIN_S: Final[float] = 10 + _TIMES["process_s"] + _TIMES["windows_s"] + _TIMES["picture_s"]
LATE: Final = "the tool program did not answer in time"
_LOOK: Final = TypeAdapter(Look)


class RustWatch(ScreenWatch):
    """The watches, whose looks are the program's."""

    def __init__(
        self,
        windows: WindowOps,
        shots: ScreenshotOps,
        processes: RustProcesses,
        **given: Any,  # ruff: ignore[any-type] - as `ScreenWatch` takes them
    ) -> None:
        """Ask the program behind `processes`; the rest is as for `ScreenWatch`."""
        super().__init__(windows, shots, processes, **given)
        self._asked = processes

    @override
    def find(self, identity: tuple[str, str, str, int]) -> Win | None:
        found = self._asked.target(window=identity)
        return super().find(identity) if found is None else found.window

    @override
    def look(self, watch: Watch, stop: Callable[[], bool], *, judged: bool) -> Look:
        asked = {
            "of": _of(watch),
            "process": {"pid": watch.pid, "started": watch.started} if watch.pid else None,
            "wait": asdict(watch.wait),
            "freeze": None if watch.freeze is None else asdict(watch.freeze),
            "has_condition": bool(watch.condition),
            "judged": judged,
            "sees": judged and self.sees(),
            "frame": watch.condition_frame,
        }
        setting = {
            **self._asked.place(),
            "environment": {name: os.environ[name] for name in SCREEN if name in os.environ},
            "largest": MAX_PICTURE_BYTES,
            "awake": self.awake(),
        }
        # A process is looked at in a moment, whatever else goes on.
        stopped = None if watch.kind == "process" else stop
        try:
            said = self._asked.tools.call(
                "watch_look",
                asked,
                session=SESSION,
                within=WITHIN_S,
                setting=setting,
                stopped=stopped,
                only_reads=True,
            )
        except OperationStoppedError as exc:
            raise AbandonedError from exc
        except TimeoutError:
            # Nobody saw it wait for a disk this time.
            unseen = replace(watch.wait, since=0.0, looks=0)
            return Look(unseen, watch.freeze, failed=LATE)
        seen = _read(said) if said else None
        if seen is None:
            return super().look(watch, stop, judged=judged)
        if seen.frame and stop():
            raise AbandonedError
        return seen


def _of(watch: Watch) -> str | dict[str, Any]:
    if watch.window is not None:
        return {"window": window_identity(watch.window)}
    return {"workspace": watch.workspace} if watch.kind == "workspace" else watch.kind


def _read(said: dict[str, Any]) -> Look | None:
    """Return a look as the program tells it, None when it has another form."""
    done = said.get("done")
    try:
        if isinstance(done, dict) and isinstance(picture := done.get("picture"), str):
            done["picture"] = base64.b64decode(picture, validate=True)
        return _LOOK.validate_python(done)
    except ValueError as exc:  # a `ValidationError` may hold what was seen
        kind = "form" if isinstance(exc, ValidationError) else "picture"
        LOG.warning("a look by jarvis-tools has another %s; Python looks", kind)
        return None


def screen_watch(
    windows: WindowOps,
    shots: ScreenshotOps,
    processes: ProcessOps,
    **given: Any,  # ruff: ignore[any-type] - as `ScreenWatch` takes them
) -> ScreenWatch:
    """Return the watches beside the process tools, as `[tools] processes` chose them."""
    if isinstance(processes, RustProcesses):
        return RustWatch(windows, shots, processes, **given)
    return ScreenWatch(windows, shots, processes, **given)
