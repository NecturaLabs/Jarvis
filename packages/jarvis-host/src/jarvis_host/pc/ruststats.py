"""`pc_stats` through the Rust program `jarvis-tools` (ADR 0080).

The program reads every figure and words the answer. A graphics driver, a disk or a process that
hangs costs it a few seconds and its own figures, never the program. Python keeps what the
operation is, and all of it for when there is no program.
"""

from __future__ import annotations

import logging
import os
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Final, override

from pydantic import BaseModel, ValidationError

from jarvis.operations import OperationError, Result
from jarvis.policy import Origin
from jarvis_host.pc.rustprocesses import SESSION, WITHIN_S, RustProcesses
from jarvis_host.pc.stats import ABOUT, StatsOps
from jarvis_host.sysinfo import Sampler

if TYPE_CHECKING:
    from jarvis_host.pc.processes import ProcessOps
    from jarvis_host.sysinfo import TemperatureUnit

LOG = logging.getLogger(__name__)
MOUNTS: Final = "/proc/self/mountinfo"
DISK_HEALTH: Final = "disk_health"
NO_HEALTH: Final = (
    "The health of the drives is not known: the program that reads it gave no answer."
)
LATE: Final = "the PC did not give its figures in time."


class _Report(BaseModel):
    text: str
    spoken: str
    written: str
    outside: bool  # it names programs or drives, in their own words


class RustStats(StatsOps):
    """`pc_stats`, whose figures and words are the program's. Only it reads the drives' health."""

    covers: ClassVar[str] = "disks, disk health"
    about: ClassVar[tuple[str, ...]] = (*ABOUT, DISK_HEALTH)

    def __init__(self, processes: RustProcesses, sampler: Sampler, **given: Any) -> None:  # ruff: ignore[any-type] - as `StatsOps` takes them
        """Ask the program behind `processes`; the rest is as for `StatsOps`."""
        super().__init__(sampler, **given)
        self._processes = processes

    @override
    def stats(self, args: dict[str, Any]) -> Result:
        setting = {
            **self._processes.place(),
            "system": str(self._sampler.system),
            "mounts": MOUNTS,
            "disks": self.places(),
            "threads": os.cpu_count() or 0,
            "unit": self._unit,
        }
        try:
            said = self._processes.tools.call(
                "pc_stats", args, session=SESSION, within=WITHIN_S, setting=setting
            )
        except TimeoutError as exc:  # Python would wait for the same, and for longer
            raise OperationError(LATE) from exc
        if not said:
            return self._without_program(args)
        try:
            report = _Report.model_validate(said.get("done"))
        except ValidationError:  # its message may hold a program's name
            LOG.warning("the PC's figures from jarvis-tools have another form; Python reads them")
            return self._without_program(args)
        origin = Origin.PROCESS if report.outside else Origin.TOOL_STATUS
        return Result(report.text, origin, spoken=report.spoken, written=report.written)

    def _without_program(self, args: dict[str, Any]) -> Result:
        """Return Python's own figures, and that it knows nothing of the drives when it is asked."""
        said = super().stats(args)
        if args.get("about") != DISK_HEALTH:
            return said
        return replace(said, text=f"{NO_HEALTH}\n{said.text}", spoken=NO_HEALTH)

    @staticmethod
    def places() -> list[tuple[str, str]]:
        """Return a folder on each disk to tell of, with the disk's name."""
        return [("~", str(Path.home())), ("/", "/")]


def stats_ops(processes: ProcessOps, unit: TemperatureUnit) -> StatsOps:
    """Return `pc_stats` beside the process tools, as `[tools] processes` chose them."""
    given: dict[str, Any] = {"usage": processes.usage, "unit": unit}
    if isinstance(processes, RustProcesses):
        return RustStats(processes, Sampler(), **given)
    return StatsOps(Sampler(), **given)
