"""The wake word models a signed-in page listens with, read from Jarvis's own.

The page runs them itself, so no sound leaves the device before a wake word. Only the files that
`audio.wake_words` names are served, by their sha256 and in parts: a slow link carries several
parts at once faster than one whole file.
"""

import contextlib
import errno
import hashlib
import re
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from jarvis.cli.common import WAKE_DIR

if TYPE_CHECKING:
    from pathlib import Path

    from jarvis.config import Config

PART_BYTES = 1024 * 1024
MAX_MODEL_BYTES = 32 * 1024 * 1024
_VERSION = re.compile(r"_v\d+$")


@dataclass(frozen=True, slots=True)
class WakeModel:
    """One wake word model, as it was read."""

    name: str
    threshold: float
    sha256: str
    data: bytes

    def about(self) -> dict[str, object]:
        """Return what the page needs to fetch it, check it and listen with it."""
        return {
            "phrase": _VERSION.sub("", self.name).replace("_", " ").title(),
            "threshold": self.threshold,
            "sha256": self.sha256,
            "bytes": len(self.data),
            "parts": -(-len(self.data) // PART_BYTES),
        }

    def part(self, number: int) -> bytes:
        """Return one part of the file, empty when there is no such part."""
        return self.data[number * PART_BYTES : (number + 1) * PART_BYTES] if number >= 0 else b""


@dataclass(slots=True)
class WakeModels:
    """Reads the configured models when a page first asks, and again when a file changed."""

    cfg: Config
    _read: dict[Path, tuple[tuple[int, int], WakeModel]] = field(
        default_factory=dict["Path", tuple[tuple[int, int], WakeModel]]
    )
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def paths(self) -> dict[str, Path]:
        """Return the configured model files that are there, by name."""
        folder = self.cfg.data_dir / WAKE_DIR
        paths = {name: folder / f"{name}.onnx" for name in self.cfg.audio.wake_words}
        return {name: path for name, path in paths.items() if path.is_file()}

    def models(self) -> list[WakeModel]:
        """Return the configured models; one that can't be read is left out."""
        models: list[WakeModel] = []
        for name, path in self.paths().items():
            with self._lock, contextlib.suppress(OSError):
                models.append(self._model(name, path))
        return models

    def _model(self, name: str, path: Path) -> WakeModel:
        about = path.stat()
        seen = (about.st_mtime_ns, about.st_size)
        kept = self._read.get(path)
        if kept is None or kept[0] != seen:
            if about.st_size > MAX_MODEL_BYTES:
                raise OSError(errno.EFBIG, "too large for a wake word model")
            audio, data = self.cfg.audio, path.read_bytes()
            needed = audio.wake_thresholds.get(name, audio.wake_threshold)
            kept = seen, WakeModel(name, needed, hashlib.sha256(data).hexdigest(), data)
            self._read[path] = kept
        return kept[1]
