"""Whether a spoken request's Whisper run uses the graphics card, judged before each run.

Voxtype's GPU build loads the model onto the card for every run. When it does not fit, the kernel
moves another program's memory off the card to make room: the local model's, all of it, so the run
waits seconds for both to take turns, and a game loses frames. The same build without a card to
use runs on the CPU, in about twice its usual time.

Measured 2026-12-10 (Voxtype's Vulkan build, large-v3-turbo, a 4.9 s request, a 20 GB card with the
local model on it): 0.78 s with room, up to 2.9 s once the card overflowed, 1.5 s on the CPU. Two
requests the day before took 9.6 and 7.4 s, and the kernel had the local model off the card for
17.3 s in all (`evicted_ms` under /sys/class/kfd).

Where it runs also decides Whisper's window. Sized to the clip (`audio.transcribe_short_window`),
it made the model repeat itself in 7 of 39 real requests and misspell more names; the full window
did not. On the card that costs 0.07 s a request; on the CPU the full window takes 6 to 12 s, so it
stays short there.
"""

import logging
import shutil
from pathlib import Path
from typing import TYPE_CHECKING

from jarvis_host.sysinfo import Sampler

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis_host.sysinfo import Gpu

log = logging.getLogger(__name__)

# What a run takes on the card: the model's file with about a third more for its work (2.0 GiB
# measured for a 1.5 GiB file), and room for the desktop to grow meanwhile.
WORK = 1.33
SPARE_BYTES = 200 << 20
# The Vulkan loader's own switch: no driver is loaded, so a program finds no card.
NO_CARD = {"VK_LOADER_DRIVERS_DISABLE": "*"}
WHISPER = frozenset({"", "whisper"})  # the engines this is asked of; empty is Voxtype's own
_CARD = Sampler()


def gpu_build() -> bool:
    """Whether the `voxtype` on the path is the build that runs Whisper on the graphics card.

    Voxtype installs each build under its own name and links `voxtype` to the one in use.
    """
    found = shutil.which("voxtype")
    return found is not None and "vulkan" in Path(found).resolve().name


def on_card(
    engine: str,
    model_file: Path | None,
    *,
    card: Callable[[], Gpu | None] = _CARD.gpu,
    built_for_it: Callable[[], bool] = gpu_build,
) -> bool:
    """Return whether a run with the model in `model_file` goes on the graphics card.

    Only Whisper's is judged: the GGUF engine has its own setting (`audio.transcribe_backend`), and
    the others run on the CPU. A card or a model whose size cannot be read counts as having room.
    """
    if engine not in WHISPER or not built_for_it():
        return False
    try:
        size = 0 if model_file is None else model_file.stat().st_size
    except OSError, ValueError:  # ValueError: a NUL in the path
        size = 0
    gpu = card()
    if not size or gpu is None or gpu.vram_used is None or not gpu.vram_total:
        return True
    needed, free = int(size * WORK) + SPARE_BYTES, gpu.vram_total - gpu.vram_used
    if free < needed:
        log.info(
            "transcribing on the CPU: the model takes %d MiB of the graphics card and %d are free",
            needed >> 20,
            free >> 20,
        )
    return free >= needed
