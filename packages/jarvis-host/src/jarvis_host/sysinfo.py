"""How much of the graphics card's memory is taken, read from /sys.

Reading these files starts no program and costs a few hundred microseconds. A file that is missing
or unreadable (another kernel, a card without the driver's counters) leaves its figure out instead
of failing.
"""

import contextlib
import operator
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class Gpu:
    """The memory of one graphics card, in bytes."""

    vram_used: int | None
    vram_total: int | None


def _number(path: Path) -> int | None:
    try:
        return int(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None


class Sampler:
    """Reads the memory of the graphics card."""

    def __init__(self, sys: Path = Path("/sys")) -> None:
        """Read from `sys` (tests point it at a fake tree)."""
        super().__init__()
        self._sys = sys

    def gpu(self) -> Gpu | None:
        """Return the graphics card with the most memory (the one models and games run on)."""
        cards = (self._sys / "class/drm").glob("card*/device")
        found: list[tuple[int, Path]] = []
        with contextlib.suppress(OSError):
            known = ((_number(card / "mem_info_vram_total"), card) for card in sorted(cards))
            found.extend((total, card) for total, card in known if total is not None)
        if not found:
            return None
        total, card = max(found, key=operator.itemgetter(0))
        return Gpu(_number(card / "mem_info_vram_used"), total)
