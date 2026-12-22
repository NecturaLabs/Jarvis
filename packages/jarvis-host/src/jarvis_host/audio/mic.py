"""The microphone through `pw-record`, letting go of it for `jarvisctl pause`, and its mute."""

import contextlib
import logging
import queue
import subprocess
import threading
import time
from typing import TYPE_CHECKING, Protocol

import numpy as np

from jarvis_host.audio.base import FRAME, RATE, STOP_WAIT_S
from jarvis_host.audio.graph import pw_record_command
from jarvis_host.audioerror import AudioError

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from typing import IO

    from numpy.typing import NDArray

log = logging.getLogger(__name__)


READER_JOIN_S = 0.5  # how long the reader gets to see the pipe end once the process is gone
MIC_STALL_S = 5.0  # a microphone capture that sends nothing this long has lost its source
REOPEN_FIRST_S = 1.0  # the wait before reopening a microphone whose capture ended on its own
REOPEN_MAX_S = 30.0  # each failed reopen doubles the wait, up to this
SILENT_FRAME_S = FRAME / RATE  # a muted microphone gives one silent frame this often


def push_frame(buffer: queue.Queue[NDArray[np.int16]], frame: NDArray[np.int16]) -> None:
    """Add `frame` to `buffer`, dropping the oldest frame when it is full."""
    while True:
        try:
            buffer.put_nowait(frame)
        except queue.Full:
            # A reader may empty the buffer between the two calls; then there is room again.
            with contextlib.suppress(queue.Empty):
                buffer.get_nowait()
        else:
            return


class Microphone:
    """Streams 16 kHz mono int16 frames of 80 ms from a PipeWire source."""

    def __init__(
        self, source: str = "", command: list[str] | None = None, *, stall_s: float | None = None
    ) -> None:
        """Capture from `source` (a node name or serial), or PipeWire's default when empty.

        `command` replaces `pw-record` (tests feed raw PCM from a file this way). With `stall_s`,
        a capture that sends no frame for that long counts as ended: `pw-record` keeps running,
        silent, when its source goes away and there is none to move to.
        """
        super().__init__()
        self._source = source
        self._command = command
        self._stall_s = stall_s
        self._proc: subprocess.Popen[bytes] | None = None
        self._frames: queue.Queue[NDArray[np.int16]] = queue.Queue(maxsize=400)
        self._ended = threading.Event()
        self._stop_lock = threading.Lock()
        self._thread: threading.Thread | None = None

    @property
    def pid(self) -> int | None:
        """The capture process's ID while it runs."""
        proc = self._proc
        return proc.pid if proc is not None else None

    def start(self) -> None:
        """Start `pw-record` in raw mode.

        Raises:
            AudioError: the capture tool could not be started.
        """
        cmd = self._command or pw_record_command(self._source)
        # Each capture has its own end: a capture stopped earlier (`jarvisctl pause`) that finishes
        # reading after a new one started must not end the new one.
        ended = threading.Event()
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError as exc:
            ended.set()
            self._ended = ended
            msg = f"could not start {cmd[0]}: {exc}"
            raise AudioError(msg) from exc
        thread = threading.Thread(
            target=self._read, args=(proc.stdout, ended), name="jarvis-capture-read", daemon=True
        )
        # A stop() sees the process with its own reader thread or neither.
        with self._stop_lock:
            self._ended = ended
            self._proc = proc
            self._thread = thread
            thread.start()

    def _read(self, stream: IO[bytes] | None, ended: threading.Event) -> None:
        need = FRAME * 2
        while stream is not None and not ended.is_set():
            data = stream.read(need)
            if len(data) < need:
                break
            push_frame(self._frames, np.frombuffer(data, dtype=np.int16).copy())
        ended.set()

    def frames(self) -> Iterator[NDArray[np.int16]]:
        """Yield frames until the capture ends.

        Raises:
            AudioError: the capture process stopped, or sent nothing for `stall_s`.
        """
        # The monotonic clock stands still while the PC sleeps, so a suspend is no stall.
        last = time.monotonic()
        while True:
            try:
                frame = self._frames.get(timeout=0.2)
            except queue.Empty:
                if self._ended.is_set():
                    msg = "the microphone stream ended"
                    raise AudioError(msg) from None
                if self._stall_s is not None and time.monotonic() - last > self._stall_s:
                    msg = f"no audio from the microphone for {self._stall_s:g} s"
                    raise AudioError(msg) from None
                continue
            yield frame
            last = time.monotonic()  # the time the reader spent elsewhere is no stall

    def wait_ended(self, timeout: float) -> None:
        """Wait until the capture process's output has been read to its end."""
        if self._thread is not None:
            self._thread.join(timeout)

    def drain(self) -> None:
        """Drop frames captured so far (e.g. Jarvis's own voice)."""
        while True:
            try:
                self._frames.get_nowait()
            except queue.Empty:
                return

    def stop(self) -> None:
        """Stop the capture process."""
        self._ended.set()
        with self._stop_lock:
            proc, self._proc = self._proc, None
            thread = self._thread
        if proc is None:
            return
        proc.terminate()
        try:
            proc.wait(STOP_WAIT_S)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        # The reader sees the pipe end at once when the process is gone. One that does not is held
        # by a child the capture command left behind, which will not let go soon: do not wait on
        # it (`PausableMic` stops under its lock). Closing the pipe while it still reads would
        # wait for it, so that reader keeps the pipe.
        if thread is not None:
            thread.join(READER_JOIN_S)
        if proc.stdout is not None and (thread is None or not thread.is_alive()):
            proc.stdout.close()


class MicPausedError(AudioError):
    """The microphone was let go by `jarvisctl pause`; frames come again after `resume`."""


class _Capture(Protocol):
    @property
    def pid(self) -> int | None: ...
    def start(self) -> None: ...
    def stop(self) -> None: ...
    def drain(self) -> None: ...
    def frames(self) -> Iterator[NDArray[np.int16]]: ...


def _wait(event: threading.Event, seconds: float) -> bool:
    return event.wait(seconds)


class PausableMic:
    """A `Microphone` that `jarvisctl pause` can let go of (its capture ends) and `resume` reopen.

    A frames reader open at a pause raises `MicPausedError` at its next frame, and one opened while
    paused raises it at once, so a request that was listening or about to ends; the loop then
    waits in `wait_resumed`, using no CPU. A capture that ends on its own (PipeWire restarted,
    the microphone unplugged) is started again by `recover`.

    A mute (`mute`, the owner's switch) ends the capture too, but is no pause: a reader goes on
    with silent frames at the capture's pace, so the voice loop still serves reminders, PC audio
    and songs, and reads the capture again once `unmute` reopens it.
    """

    def __init__(
        self, mic: _Capture, *, wait: Callable[[threading.Event, float], bool] = _wait
    ) -> None:
        """Wrap `mic` (a `Microphone`), which this object starts and stops from now on.

        `wait` waits on an event for some seconds and says whether it was set (a test seam).
        """
        super().__init__()
        self._mic = mic
        self._lock = threading.Lock()
        self._running = threading.Event()  # clear while paused
        self._running.set()
        self._pauses = 0  # pauses so far; a reader opened before one ends
        self._stopped = False
        self._interrupt = threading.Event()  # a pause or stop ends a reopen wait
        self._wait = wait
        self._failures = 0  # reopens since the last frame
        self._muted = False
        self._switches = 0  # mutes and unmutes so far; a reader turns to silence or the capture
        self._hearing = threading.Event()  # set while not muted: wakes a reader giving silence
        self._hearing.set()

    @property
    def pid(self) -> int | None:
        """The capture process's ID while it runs."""
        return self._mic.pid

    @property
    def paused(self) -> bool:
        """Whether the microphone is let go."""
        return not self._running.is_set()

    @property
    def muted(self) -> bool:
        """Whether the owner muted the microphone: no capture, and silence for every reader."""
        return self._muted

    def start(self) -> None:
        """Start capturing, unless muted (`unmute` starts it then)."""
        with self._lock:
            if not self._muted:
                self._mic.start()

    def mute(self) -> bool:
        """End the capture and give silence from now on; return False when muted or stopped.

        A reader open at a mute reads silence from its next frame, so a request being said ends
        as if the owner stopped talking.
        """
        with self._lock:
            if self._stopped or self._muted:
                return False
            self._muted = True
            self._switches += 1
            self._hearing.clear()
            self._mic.stop()
        return True

    def unmute(self) -> bool:
        """Open the capture again; return False when not muted, or stopped.

        While paused, `resume` opens it. A capture tool that cannot be started raises
        `Microphone.start`'s `AudioError`, and the microphone stays muted.
        """
        with self._lock:
            if self._stopped or not self._muted:
                return False
            if not self.paused:
                self._mic.drain()
                self._mic.start()
            self._muted = False
            self._switches += 1
            self._hearing.set()
        return True

    def pause(self) -> bool:
        """Let go of the microphone; return False when already paused or stopped."""
        with self._lock:
            if self._stopped or self.paused:
                return False
            self._pauses += 1
            self._running.clear()
            self._interrupt.set()
            self._mic.stop()
        return True

    def resume(self) -> bool:
        """Open the microphone again; return False when not paused or stopped.

        A capture tool that cannot be started raises `Microphone.start`'s `AudioError`, and the
        microphone stays paused.
        """
        with self._lock:
            if self._stopped or not self.paused:
                return False
            if not self._muted:  # a muted microphone stays closed until `unmute`
                self._mic.drain()
                self._mic.start()
            self._running.set()
        return True

    def stop(self) -> None:
        """Stop for good: every reader, a waiting one too, ends with `AudioError`."""
        with self._lock:
            self._stopped = True
            self._running.set()
            self._interrupt.set()
            self._mic.stop()

    def drain(self) -> None:
        """Drop frames captured so far."""
        self._mic.drain()

    def recover(self) -> bool:
        """Start a new capture after the last one ended on its own; False once stopped.

        Waits first: a second, doubled after each reopen that brought no frame, up to 30 s. A
        pause during the wait ends it and leaves the microphone closed for `resume`. A capture
        tool that cannot be started is logged, and its reader ends at once for the next try.
        """
        delay = min(REOPEN_MAX_S, REOPEN_FIRST_S * 2.0**self._failures)
        self._failures += 1
        with self._lock:
            if self._stopped:
                return False
            if self.paused or self._muted:  # `resume` or `unmute` starts the next capture
                return True
            pauses, switches = self._pauses, self._switches
            self._interrupt.clear()
            self._mic.stop()  # the ended capture's process is reaped
        if self._wait(self._interrupt, delay) and self._stopped:  # ty: ignore[redundant-condition-strict] - stop can run during the wait
            return False
        with self._lock:
            if self._stopped:  # ty: ignore[redundant-condition-strict] - stop can run before the lock is reacquired
                return False
            # A pause or a mute can come during the wait; a resume or an unmute starts its own.
            if self._pauses != pauses or self._switches != switches:
                return True
            self._mic.drain()
            try:
                self._mic.start()
            except AudioError as exc:
                log.warning("the microphone could not be reopened: %s", exc)
        return True

    def wait_resumed(self) -> None:
        """Return once the microphone is open again, or stopped; waits using no CPU."""
        self._running.wait()

    def frames(self) -> Iterator[NDArray[np.int16]]:
        """Yield frames until the capture ends: the capture's, or silence while muted.

        Raises:
            MicPausedError: the microphone is paused, or a pause came while this reader was open.
            AudioError: the capture ended, or the microphone was stopped.
        """
        if self._stopped:
            msg = "the microphone was stopped"
            raise AudioError(msg)
        if self.paused:  # a request or watcher that would start now ends instead
            raise MicPausedError
        pauses = self._pauses
        while True:
            switches = self._switches
            if self._muted:
                yield from self._silence(pauses, switches)
                continue
            yield from self._captured(pauses, switches)
            if self._switches == switches:
                return  # the capture's frames ran out with no mute (a test's capture)

    def _captured(self, pauses: int, switches: int) -> Iterator[NDArray[np.int16]]:
        """Yield the capture's frames until it ends or a mute or unmute comes.

        The `AudioError` of a capture that ended on its own, or of a stop, passes on.

        Raises:
            MicPausedError: a pause came.
        """
        for frame in self._frames_until_ended(switches):
            if self._pauses != pauses:
                raise MicPausedError
            if self._switches != switches:
                return  # muted: what was captured before it is dropped
            self._failures = 0
            yield frame

    def _silence(self, pauses: int, switches: int) -> Iterator[NDArray[np.int16]]:
        """Yield a silent frame each `SILENT_FRAME_S` until an unmute, a pause or a stop.

        Raises:
            MicPausedError: a pause came.
            AudioError: the microphone was stopped.
        """
        while True:
            self._wait(self._hearing, SILENT_FRAME_S)  # an unmute ends the wait early
            if self._stopped:
                msg = "the microphone was stopped"
                raise AudioError(msg)
            if self._pauses != pauses:
                raise MicPausedError
            if self._switches != switches:
                return
            yield np.zeros(FRAME, dtype=np.int16)

    def _frames_until_ended(self, switches: int) -> Iterator[NDArray[np.int16]]:
        pauses = self._pauses
        try:
            yield from self._mic.frames()
        except AudioError:
            if self._stopped:
                raise
            if self._pauses != pauses:
                raise MicPausedError from None
            if self._switches != switches:
                return  # the mute ended the capture
            raise
