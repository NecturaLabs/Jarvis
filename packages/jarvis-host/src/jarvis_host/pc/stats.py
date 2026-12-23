"""`pc_stats`: what this PC is and how busy it is (processor, memory, graphics card, disks).

`jarvis-tools` reads every figure and words the answer (ADR 0080). A graphics driver, a disk or a
process that hangs costs it a few seconds and its own figures, never the program. Without the
program there are no figures. Python keeps what the operation is.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal

from pydantic import BaseModel, ValidationError

from jarvis import contract
from jarvis.operations import Operation, OperationError, Result
from jarvis.policy import Origin
from jarvis.shortcuts import Shortcut
from jarvis_host.pc.processes import SESSION, WITHIN_S

if TYPE_CHECKING:
    from jarvis_host.pc.processes import ProcessOps

type TemperatureUnit = Literal["celsius", "fahrenheit"]

LOG = logging.getLogger(__name__)
_FACTS: Final = contract.PROCESSES["stats"]
HOT_C: Final[float] = _FACTS["hot_c"]  # a part at this temperature (in °C) is named as hot
# Memory, video memory or a disk used this far is named as nearly full.
NEARLY_FULL: Final[float] = _FACTS["nearly_full"]
MOUNTS: Final = "/proc/self/mountinfo"
MISSING: Final[str] = contract.PROCESSES["said"]["stats"]["missing"]


# What a plain question names, as the part of the PC the spoken line gives the figure of.
_PARTS = {"cpu": "cpu", "ram": "memory", "memory": "memory", "gpu": "graphics", "vram": "graphics"}


def _plain(groups: dict[str, str]) -> dict[str, Any]:
    """A plain question gets the short report, spoken or laid out for a window: no programs.

    A question about one part (the CPU, the graphics card) gets that part's figure.
    """
    part = _PARTS.get(groups.get("part", ""))
    return {"programs": False, **({"about": part} if part else {})}


_STATS = (
    Shortcut(r"(?:how is|hows) (?:my |the )?(?:pc|computer|system) (?:doing|running)", _plain),
    Shortcut(r"(?:my |the )?(?:pc|computer|system) (?:stats|status|load|usage|specs)", _plain),
    Shortcut(
        r"(?:(?:whats|what is) (?:my |the )?)?(?P<part>cpu|gpu|vram|ram|memory) "
        r"(?:usage|load|temperature|temp)",
        _plain,
    ),
)


class _Report(BaseModel):
    text: str
    spoken: str
    written: str
    outside: bool  # it names programs or drives, in their own words


class StatsOps:
    """The `pc_stats` operation, whose figures and words are the program's."""

    def __init__(
        self,
        processes: ProcessOps,
        *,
        system: Path = Path("/sys"),
        unit: TemperatureUnit = "celsius",
    ) -> None:
        """Ask the program behind `processes`, which reads the parts of the PC in `system`.

        Temperatures are given in `unit`, the owner's (`[weather] temperature_unit`).
        """
        super().__init__()
        self._processes = processes
        self._system = system
        self._unit: TemperatureUnit = unit

    def stats(self, args: dict[str, Any]) -> Result:
        """Report what is near its limit, the PC's specs and load, and the busiest programs.

        Program names are other programs' words, and a drive names itself: a result that holds
        one has the `process` origin, as that of `find_processes` does.

        Raises:
            OperationError: the program gave no figures.
        """
        setting = {
            **self._processes.place(),
            "system": str(self._system),
            "mounts": MOUNTS,
            "disks": self.places(),
            "threads": os.cpu_count() or 0,
            "unit": self._unit,
        }
        try:
            said = self._processes.tools.call(
                "pc_stats", args, session=SESSION, within=WITHIN_S, setting=setting
            )
        except TimeoutError as exc:
            raise OperationError(MISSING) from exc
        try:
            report = _Report.model_validate((said or {}).get("done"))
        except ValidationError:
            if said:  # the message of the error may hold a program's name
                LOG.warning("the PC's figures from jarvis-tools have another form")
            raise OperationError(MISSING) from None
        origin = Origin.PROCESS if report.outside else Origin.TOOL_STATUS
        return Result(report.text, origin, spoken=report.spoken, written=report.written)

    @staticmethod
    def places() -> list[tuple[str, str]]:
        """Return a folder on each disk to tell of, with the disk's name."""
        return [("~", str(Path.home())), ("/", "/")]

    def operations(self) -> list[Operation]:
        """Return `pc_stats`."""
        return [Operation.of("pc_stats", self.stats, shortcuts=_STATS)]
