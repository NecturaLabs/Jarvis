"""Speak in an RVC voice: convert each synthesized sentence with a model kept loaded.

An RVC voice (`audio.voice = "rvc:<name>"`, `[audio.rvc.voices.<name>]`) is a Kokoro or Piper
voice whose speech an RVC model turns into another voice. The model runs in the RVC WebUI's own
Python, in one long-lived worker (`jarvis_host.rvc_worker`) that loads it once: started for each
sentence, upstream's command line spends seconds loading PyTorch and the model before it converts
anything. The worker waits on its pipe between sentences and uses no CPU then.

The worker loads PyTorch files with `TORCH_FORCE_WEIGHTS_ONLY_LOAD`, so a model file holds only
weights and cannot run code. When it fails, Jarvis speaks the sentence in the base voice.
"""

import collections
import contextlib
import logging
import os
import select
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Final

from jarvis import contract, paths
from jarvis_host.audio import start_audio_worker, stop_audio_worker
from jarvis_host.rvc_worker import FAILED, HEADER, MAGIC, MAX_PCM_BYTES, OK, READY, REPLY

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.config import AudioConfig, RvcConfig, RvcVoiceConfig
    from jarvis_host.audio import AudioWorker

log = logging.getLogger(__name__)

PCM_WIDTH = 2
MIN_RATE = 8000
MAX_RATE = 192000
OUTPUT_SLACK_S = 1.0  # converted speech may run this much longer than its source
MAX_ERROR_BYTES = 4096
MAX_REPLY_BYTES = 256 * 1024 * 1024
START_TIMEOUT_S = 120.0  # loading PyTorch, HuBERT, the pitch model and the voice, then a warm-up
RETRY_S = 60.0  # after a worker failed, sentences use the base voice this long before a restart
POLL_S = 0.05  # how often a wait checks whether the sentence was cancelled
WORKER = Path(__file__).with_name("rvc_worker.py")
SAID: Final[dict[str, str]] = contract.doctor()["said"]
FIX: Final = SAID["rvc_fix"]


class RvcError(Exception):
    """The RVC worker could not start, failed or broke the protocol."""


class RvcStoppedError(RvcError):
    """The wait for the worker ended because the sentence was cancelled."""


def _never() -> bool:
    return False


def python(cfg: RvcConfig) -> Path:
    """Return the RVC Python: `python`, else the checkout's `.venv/bin/python`."""
    # Keep the venv interpreter's symlink path so Python finds its pyvenv.cfg.
    return cfg.directory / ".venv/bin/python" if cfg.python == Path() else cfg.python


def doctor_checks(audio: AudioConfig) -> list[tuple[bool, str, str]]:
    """Check the RVC runtime and the speaking RVC voice's files, loading nothing."""
    voice = audio.rvc_voice
    if voice is None:
        return []
    cfg = audio.rvc
    exe = python(cfg)
    hubert = cfg.directory / "assets" / "hubert_base"
    files = [
        cfg.directory / "infer/cli.py",
        hubert / "config.json",
        hubert / "preprocessor_config.json",
        voice.model,
    ]
    if cfg.f0_method == "rmvpe":
        files.append(cfg.directory / "assets/rmvpe/rmvpe.pt")
    if voice.index != Path() and voice.index_rate > 0:
        files.append(voice.index)
    return [
        (exe.is_file() and os.access(exe, os.X_OK), SAID["rvc_python"].format(path=exe), FIX),
        (shutil.which("ffmpeg") is not None, SAID["rvc_ffmpeg"], FIX),
        *((path.is_file(), SAID["rvc_file"].format(path=path), FIX) for path in files),
        (
            any((hubert / name).is_file() for name in ("model.safetensors", "pytorch_model.bin")),
            SAID["rvc_weights"].format(folder=hubert),
            FIX,
        ),
    ]


def worker_command(cfg: RvcConfig, voice: RvcVoiceConfig, work: Path) -> list[str]:
    """Return the command that starts the worker for `voice`."""
    index = voice.index != Path() and voice.index_rate > 0
    cmd = [
        str(python(cfg)),
        "-I",  # nothing from Jarvis's package, the environment or the user's site directory
        str(WORKER),
        str(cfg.directory),
        str(voice.model),
        "--pitch",
        str(voice.pitch),
        "--f0-method",
        cfg.f0_method,
        "--index-rate",
        str(voice.index_rate if index else 0),
        "--work",
        str(work),
    ]
    if index:
        cmd += ["--index", str(voice.index)]
    if voice.speaker_id is not None:
        cmd += ["--speaker-id", str(voice.speaker_id)]
    return cmd


class RvcSpeech:
    """One RVC voice, converting synthesized sentences one at a time in a kept worker.

    A reply the worker still owes (for a sentence that was cancelled while it converted, or the
    READY of a worker still loading) is read before the next request, so replies never mix.
    """

    def __init__(
        self,
        cfg: RvcConfig,
        voice: RvcVoiceConfig,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Convert with `voice`, run by the RVC installation `cfg` names."""
        super().__init__()
        self._cfg = cfg
        self._voice = voice
        self._clock = clock
        self._lock = threading.Lock()
        self._proc: AudioWorker | None = None
        self._work: tempfile.TemporaryDirectory[str] | None = None
        self._owed: collections.deque[float] = collections.deque()  # each owed reply's deadline
        self._failed_at: float | None = None
        self._closed = False

    @classmethod
    def for_audio(cls, audio: AudioConfig) -> RvcSpeech | None:
        """Return the converter for the speaking voice, or None when it is not an RVC voice."""
        voice = audio.rvc_voice
        return None if voice is None else cls(audio.rvc, voice)

    @property
    def worker_pid(self) -> int | None:
        """The running worker's process id, or None."""
        proc = self._proc
        return None if proc is None else proc.pid

    def warm(self) -> None:
        """Start the worker now, without waiting for it, so the first sentence is quick."""
        with self._lock:
            if self._proc is None and not self._closed:
                try:
                    self._spawn()
                except RvcError as exc:
                    self._fail(exc)

    def start(self, stopped: Callable[[], bool] = _never) -> None:
        """Start the worker and wait until the model is loaded.

        Raises:
            RvcStoppedError: `stopped()` turned true first; the worker keeps loading.
            RvcError: it could not start or load the model.
        """
        with self._lock:
            if self._proc is None:
                self._spawn()
            try:
                self._settle(stopped)
            except RvcStoppedError:
                raise
            except RvcError:
                self._end()
                raise

    def convert(self, pcm: bytes, rate: int, stopped: Callable[[], bool]) -> tuple[bytes, int]:
        """Return the sentence in the RVC voice, or unchanged when cancelled or on failure."""
        if not pcm or len(pcm) > MAX_PCM_BYTES or not MIN_RATE <= rate <= MAX_RATE or stopped():
            return pcm, rate
        with self._lock:
            if self._closed or self._resting():
                return pcm, rate
            try:
                if self._proc is None:
                    self._spawn()
                self._settle(stopped)
                return self._ask(pcm, rate, stopped)
            except RvcStoppedError:
                return pcm, rate
            except RvcError as exc:
                self._fail(exc)
                return pcm, rate

    def close(self) -> None:
        """End the worker for good; later sentences are not converted."""
        with self._lock:
            self._closed = True
            self._end()

    def _resting(self) -> bool:
        if self._failed_at is None:
            return False
        if self._clock() - self._failed_at < RETRY_S:
            return True
        self._failed_at = None
        return False

    def _fail(self, exc: RvcError) -> None:
        log.warning("RVC voice failed, speaking with %s: %s", self._voice.base, exc)
        self._failed_at = self._clock()
        self._end()

    def _spawn(self) -> None:
        work = paths.runtime_dir()
        try:
            work.mkdir(mode=0o700, parents=True, exist_ok=True)
            self._work = tempfile.TemporaryDirectory(prefix="rvc-", dir=work)
            folder = Path(self._work.name)
            errors = (folder / "worker.log").open("wb")
        except OSError as exc:
            msg = f"could not prepare {work}: {exc}"
            self._cleanup()
            raise RvcError(msg) from exc
        env = {**os.environ, "TORCH_FORCE_WEIGHTS_ONLY_LOAD": "1"}
        try:
            self._proc = start_audio_worker(
                worker_command(self._cfg, self._voice, folder),
                cwd=self._cfg.directory,
                env=env,
                errors=errors,
            )
        except OSError as exc:
            msg = f"could not start the RVC worker: {exc}"
            self._cleanup()
            raise RvcError(msg) from exc
        finally:
            errors.close()
        self._owed.append(self._clock() + START_TIMEOUT_S)

    def _end(self) -> None:
        proc, self._proc = self._proc, None
        self._owed.clear()
        if proc is not None:
            stop_audio_worker(proc)
        self._cleanup()

    def _cleanup(self) -> None:
        work, self._work = self._work, None
        if work is not None:
            with contextlib.suppress(OSError):
                work.cleanup()

    def _settle(self, stopped: Callable[[], bool]) -> None:
        """Read the startup reply or the result of an abandoned sentence.

        Raises:
            RvcError: the worker reported a failure.
        """
        while self._owed:
            status, _rate, payload = self._reply(self._owed[0], stopped)
            self._owed.popleft()
            if status == FAILED:
                raise RvcError(payload.decode("utf-8", errors="replace") or "conversion failed")

    def _ask(self, pcm: bytes, rate: int, stopped: Callable[[], bool]) -> tuple[bytes, int]:
        proc = self._proc
        if proc is None or proc.stdin is None:
            msg = "the RVC worker is not running"
            raise RvcError(msg)
        deadline = self._clock() + self._cfg.timeout_s
        self._write(
            proc.stdin.fileno(), HEADER.pack(MAGIC, rate, len(pcm)) + pcm, deadline, stopped
        )
        self._owed.append(deadline)
        status, out_rate, payload = self._reply(self._owed[0], stopped)
        self._owed.popleft()
        if status != OK:
            raise RvcError(payload.decode("utf-8", errors="replace") or "conversion failed")
        source_s = len(pcm) / (rate * PCM_WIDTH)
        frames = len(payload) // PCM_WIDTH
        if (
            not MIN_RATE <= out_rate <= MAX_RATE
            or len(payload) % PCM_WIDTH
            or not 0 < frames <= (source_s + OUTPUT_SLACK_S) * out_rate
        ):
            msg = "the RVC worker returned audio that does not fit the sentence"
            raise RvcError(msg)
        return payload, out_rate

    def _write(self, fd: int, frame: bytes, deadline: float, stopped: Callable[[], bool]) -> None:
        pending = memoryview(frame)
        os.set_blocking(fd, False)
        while pending:
            if len(pending) == len(frame) and stopped():
                raise RvcStoppedError
            if not select.select([], [fd], [], self._poll_time(deadline))[1]:
                continue
            try:
                sent = os.write(fd, pending)
            except BlockingIOError:
                continue
            except OSError as exc:
                msg = f"the RVC worker stopped taking speech: {exc}"
                raise RvcError(msg) from exc
            pending = pending[sent:]

    def _poll_time(self, deadline: float) -> float:
        left = deadline - self._clock()
        if left <= 0:
            msg = f"the RVC worker took longer than {self._cfg.timeout_s:g} s"
            raise RvcError(msg)
        return min(POLL_S, left)

    def _reply(self, deadline: float, stopped: Callable[[], bool]) -> tuple[int, int, bytes]:
        head = self._read(REPLY.size, deadline, stopped)
        magic, status, rate, size = REPLY.unpack(head)
        if magic != MAGIC or status not in {OK, FAILED, READY}:
            msg = "the RVC worker broke the protocol"
            raise RvcError(msg)
        if status != OK and size > MAX_ERROR_BYTES:
            msg = "the RVC worker sent an oversized error"
            raise RvcError(msg)
        if size > MAX_REPLY_BYTES:
            msg = "the RVC worker sent an oversized reply"
            raise RvcError(msg)
        # Once a reply has begun, its rest follows at once, so it is read without cancelling and
        # with a deadline of its own: a late reply's deadline may have passed while it waited,
        # and a reply larger than the pipe arrives in pieces as it is read.
        return status, rate, self._read(size, self._clock() + self._cfg.timeout_s, _never)

    def _read(self, size: int, deadline: float, stopped: Callable[[], bool]) -> bytes:
        proc = self._proc
        if proc is None or proc.stdout is None:
            msg = "the RVC worker is not running"
            raise RvcError(msg)
        fd = proc.stdout.fileno()
        data = bytearray()
        while len(data) < size:
            if not data and stopped():  # never midway through a frame: replies would mix
                raise RvcStoppedError
            # An earlier reply may already be waiting after an idle or cancelled turn.
            if (
                not select.select([fd], [], [], 0)[0]
                and not select.select([fd], [], [], self._poll_time(deadline))[0]
            ):
                continue
            chunk = os.read(fd, size - len(data))
            if not chunk:
                msg = f"the RVC worker exited ({self._last_error()})"
                raise RvcError(msg)
            data += chunk
        return bytes(data)

    def _last_error(self) -> str:
        """Return the last line the worker wrote, for the warning."""
        if self._work is None:
            return "no log"
        try:
            with (Path(self._work.name) / "worker.log").open("rb") as errors:
                pos = errors.seek(0, os.SEEK_END)
                errors.seek(max(0, pos - MAX_ERROR_BYTES))
                text = errors.read(MAX_ERROR_BYTES)
        except OSError:
            return "no log"
        lines = text.decode("utf-8", errors="replace").strip().splitlines()
        return lines[-1][:300] if lines else "no output"
