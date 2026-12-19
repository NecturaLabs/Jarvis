"""Keeping a model file in memory: read ahead, pinned, and warmed again when it cooled."""

import ctypes
import logging
import mmap
import os
import stat
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, cast

from jarvis import paths
from jarvis.clock import boot_clock
from jarvis_host.audio.cardroom import WHISPER
from jarvis_host.audio.stt import FILE_ENGINES

if TYPE_CHECKING:
    from collections.abc import Callable


log = logging.getLogger(__name__)


# A file larger than this is not read ahead: no speech model is, and a wrong path may be.
MAX_WARM_BYTES = 8 << 30
# Measured on Linux 7.2 with ext4 (2026-11-25): read 2 MiB or more at a time, only half of a 2 GB
# file was still in the cache afterwards; read 1 MiB or less at a time, all of it was.
_WARM_CHUNK = 1 << 20
_CACHE_SAMPLES = 64
# `preadv2`'s flag for "do not wait for the disk" (Linux 4.14). A Python built against older
# headers does not name it; the number is the kernel's own.
RWF_NOWAIT: int = getattr(os, "RWF_NOWAIT", 8)


def _cached(fd: int, size: int) -> bool | None:
    """Whether a file's data is in the system's file cache, judged from samples spread over it.

    None when this system or this Python cannot say (a file system without `RWF_NOWAIT`).
    """
    sample = bytearray(1)
    for number in range(_CACHE_SAMPLES):
        try:
            os.preadv(fd, [sample], size * number // _CACHE_SAMPLES, RWF_NOWAIT)
        except BlockingIOError:
            return False  # that part is on the disk
        except OSError, NotImplementedError:
            return None
    return True


def _in_memory(fd: int, size: int) -> bool:
    """Whether a file's data is surely in the file cache: one that cannot be told is read."""
    return _cached(fd, size) is True


def in_memory(path: Path) -> bool | None:
    """Whether a file's data is in the system's file cache, judged from samples; None: unknown.

    Asks without waiting for the disk (`RWF_NOWAIT`), so it costs microseconds. A file that is
    not a regular one with data, or cannot be opened, is unknown.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError, ValueError:  # ValueError: a NUL in the path
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
            return None
        return _cached(fd, info.st_size)
    except OSError:
        return None
    finally:
        os.close(fd)


def read_into_memory(path: Path, clock: Callable[[], float] = time.monotonic) -> float | None:
    """Read a file into the system's file cache; return the seconds it took, None when not read.

    The program that opens the file next then finds it in memory instead of waiting for the
    disk. Nothing is read when it is there already (so this costs nothing then), when it is not a
    regular file (a named pipe would block), is empty or larger than `MAX_WARM_BYTES`, or cannot
    be opened or read.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError, ValueError:  # ValueError: a NUL in the path
        return None
    try:
        return _read_ahead(fd, clock)
    except OSError:
        return None
    finally:
        os.close(fd)


def _read_ahead(fd: int, clock: Callable[[], float]) -> float | None:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_WARM_BYTES:
        return None
    if _in_memory(fd, info.st_size):
        return None
    began = clock()
    os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_SEQUENTIAL)
    chunk = bytearray(_WARM_CHUNK)
    while os.readv(fd, [chunk]):
        pass
    return clock() - began


WARM_COOL_S = 300.0  # after a whole read the file is in memory still; no new read sooner


class _Libc(Protocol):
    """The C library calls `pin_into_memory` makes (`ctypes.CDLL`); a test passes its own."""

    def mmap(self, *args: object) -> int | None: ...
    def mlock(self, *args: object) -> int: ...
    def munlock(self, *args: object) -> int: ...
    def munmap(self, *args: object) -> int: ...


def _c_library() -> _Libc:
    libc = ctypes.CDLL(None, use_errno=True)
    libc.mmap.restype = ctypes.c_void_p
    libc.mmap.argtypes = [
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_long,
    ]
    for name in ("mlock", "munlock", "munmap"):
        call = getattr(libc, name)
        call.restype = ctypes.c_int
        call.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
    return cast("_Libc", libc)


_MAP_FAILED = ctypes.c_void_p(-1).value


@dataclass(slots=True)
class PinnedFile:
    """A file's data held in memory (`pin_into_memory`) until `release` or the process ends."""

    path: Path
    size: int
    _address: int
    _libc: _Libc

    def release(self) -> None:
        """Let the system evict the file's data again."""
        if self._address:
            self._libc.munlock(self._address, self.size)
            self._libc.munmap(self._address, self.size)
            self._address = 0


def pin_into_memory(path: Path, libc: _Libc | None = None) -> PinnedFile | None:
    """Map a file and lock its pages in memory (`mlock`); None, with a warning, when it cannot.

    Voxtype loads the speech model anew for each request; while the file's pages are locked,
    memory pressure cannot evict them, so that load never waits for the disk. The cost is the
    file's size in memory that nothing else can use. Locking needs the service's locked-memory
    limit (`LimitMEMLOCK`) to be at least the file's size: the usual 8 MiB is not.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    except (OSError, ValueError) as exc:
        log.warning("audio.transcribe_pin: cannot open %s: %s", path, exc)
        return None
    try:
        info = os.fstat(fd)
        size = info.st_size
        if not stat.S_ISREG(info.st_mode) or size <= 0:
            log.warning("audio.transcribe_pin: %s is not a file with data", path)
            return None
        try:
            c = libc or _c_library()
        except (OSError, AttributeError) as exc:  # no C library, or one without these calls
            log.warning("audio.transcribe_pin: cannot reach the C library: %s", exc)
            return None
        address = c.mmap(None, size, mmap.PROT_READ, mmap.MAP_SHARED, fd, 0)
        if address is None or address == _MAP_FAILED:
            log.warning(
                "audio.transcribe_pin: cannot map %s: %s", path, os.strerror(ctypes.get_errno())
            )
            return None
        if c.mlock(address, size) != 0:
            why = os.strerror(ctypes.get_errno())
            c.munmap(address, size)
            log.warning(
                "audio.transcribe_pin: cannot lock %s (%d MiB) in memory: %s; the service's "
                "LimitMEMLOCK must be at least its size",
                path,
                size >> 20,
                why,
            )
            return None
    finally:
        os.close(fd)
    log.info("holding the speech model in memory (%d MiB)", size >> 20)
    return PinnedFile(path, size, address, c)


class _Pin(Protocol):
    def release(self) -> None: ...


class PinOnThread:
    """Pins a file (`pin_into_memory`) on a thread of its own: a start never waits for the disk."""

    def __init__(self, path: Path, pin: Callable[[Path], _Pin | None] | None = None) -> None:
        """Pin `path` once `start` is called; `pin` replaces `pin_into_memory` in tests."""
        super().__init__()
        self._path = path
        self._pin = pin or pin_into_memory
        self._pinned: _Pin | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """Start pinning the file."""
        self._thread = threading.Thread(target=self._run, name="jarvis-speech-pin", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        self._pinned = self._pin(self._path)

    def release(self) -> None:
        """Wait for the pin to be taken, then let the file go."""
        if self._thread is not None:
            self._thread.join()
        if self._pinned is not None:
            self._pinned.release()
            self._pinned = None


def model_file(engine: str, model: str) -> Path | None:
    """Return the file Voxtype reads `engine`'s `model` from, or None when Jarvis cannot tell.

    A Parakeet, Cohere or GGUF model is the file the config names. A Whisper model is that too, or
    the file Voxtype downloaded for its name into its data folder, which Jarvis reads and never
    writes. Other engines keep their models in their own forms.
    """
    whisper = engine in WHISPER
    if not model or not (whisper or engine in FILE_ENGINES):
        return None
    if model.startswith("/"):
        return Path(model)
    return paths.xdg_data_home() / "voxtype" / "models" / f"ggml-{model}.bin" if whisper else None


class FileWarmer:
    """Reads one file into memory on a thread of its own, one read at a time.

    Voxtype loads the speech model anew for every request. With the file out of the file cache
    that load waits for the disk; started at the wake word, the read is over, or nearly, by the
    time the request has been said.
    """

    def __init__(
        self,
        path: Path | None,
        read: Callable[[Path], float | None] = read_into_memory,
        *,
        clock: Callable[[], float] = boot_clock,
    ) -> None:
        """Keep the file to read; without one, `start` does nothing.

        `clock` counts time asleep too: a suspend may have pushed the file out of memory.
        """
        super().__init__()
        self._path = path
        self._read = read
        self._clock = clock
        self._reading = threading.Lock()
        self._read_at = float("-inf")  # when the last whole read ended

    def start(self) -> threading.Thread | None:
        """Start a read unless one is under way or ended within `WARM_COOL_S`.

        Return its thread, None when none started. The rest after a whole read matters where the
        cache cannot be asked without waiting: there every read reads all of the file again.
        """
        path = self._path
        if path is None or not self._reading.acquire(blocking=False):
            return None
        if self._clock() - self._read_at < WARM_COOL_S:
            self._reading.release()
            return None
        thread = threading.Thread(
            target=self._run, args=(path,), name="jarvis-speech-warm", daemon=True
        )
        try:
            thread.start()
        except RuntimeError:  # no more threads: the request loads the model itself
            self._reading.release()
            return None
        return thread

    def _run(self, path: Path) -> None:
        try:
            seconds = self._read(path)
            if seconds is not None:
                self._read_at = self._clock()
        finally:
            self._reading.release()
        if seconds is not None:
            log.info("read the speech model into memory in %.1f s", seconds)
