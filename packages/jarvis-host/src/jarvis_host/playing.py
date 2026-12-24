"""What the PC plays while a request is heard, recorded only while `jarvis --pc-audio` runs.

The people in a call talk to that mode of the terminal client (ADR 0078). Speakers carry their
voices to the microphone too, and there they must not count as the owner. So while the mode runs on
this PC, `Playing` records the default output for as long as the microphone hears a request, and
`echo.echo_of` compares the two. The recording stays in memory and goes with the request.

The mode says that it runs by a lock on a file in the runtime folder, which the kernel lets go of
when the client ends. Nothing here runs while it is not held.
"""

from __future__ import annotations

import fcntl
import logging
import os
import threading
import time
from typing import TYPE_CHECKING, Final, Protocol

import numpy as np

from jarvis import contract, paths
from jarvis_host.audio import AudioError, Microphone, pw_record_command

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from numpy.typing import NDArray

log = logging.getLogger(__name__)

OWN_TAIL_S: Final = 0.3  # the output carries Jarvis's own sound a little after its player ended


class _Recorder(Protocol):
    def start(self) -> None: ...
    def stop(self) -> None: ...
    def frames(self) -> Iterator[NDArray[np.int16]]: ...


def callers_on() -> bool:
    """Whether `jarvis --pc-audio` runs for this user on this PC."""
    try:
        file = os.open(
            paths.runtime_dir().parent / contract.CALLERS["running"],
            os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
        )
    except OSError:
        return False
    try:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    finally:
        os.close(file)  # lets go of the lock when it was free
    return False


class Recording:
    """One recording of the default output, with silence where Jarvis itself was heard."""

    def __init__(
        self, recorder: _Recorder, own: Callable[[], bool], clock: Callable[[], float]
    ) -> None:
        """Keep what `recorder`, which runs, gives; `own` says whether Jarvis's voice plays."""
        super().__init__()
        self._recorder = recorder
        self._own = own
        self._clock = clock
        self._kept: list[NDArray[np.int16]] = []
        self._stopped = False
        threading.Thread(target=self._read, name="jarvis-playing", daemon=True).start()

    def _read(self) -> None:
        own_until = -np.inf
        try:
            for frame in self._recorder.frames():
                now = self._clock()
                if self._own():
                    own_until = now + OWN_TAIL_S
                self._kept.append(np.zeros_like(frame) if now < own_until else frame)
        except AudioError as exc:
            if not self._stopped:  # what it gave until then is compared all the same
                log.warning("the recording of what the PC plays ended early: %s", exc)

    def stop(self) -> NDArray[np.int16]:
        """End the recording and return it, oldest sound first."""
        self._stopped = True
        self._recorder.stop()
        kept = self._kept[:]
        return np.concatenate(kept) if kept else np.zeros(0, dtype=np.int16)


class Playing:
    """Records what the PC plays, while callers may be talking to Jarvis."""

    def __init__(
        self,
        own: Callable[[], bool],
        *,
        callers: Callable[[], bool] = callers_on,
        recorder: Callable[[], _Recorder] = lambda: Microphone(
            command=pw_record_command(capture_output=True)
        ),
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Take `own` for whether Jarvis's own voice plays now, which is kept as silence."""
        super().__init__()
        self._own = own
        self._callers = callers
        self._recorder = recorder
        self._clock = clock

    def record(self) -> Recording | None:
        """Start to record; None when no caller can be talking, or nothing can be recorded."""
        if not self._callers():
            return None
        recorder = self._recorder()
        try:
            recorder.start()
        except AudioError as exc:
            log.warning("what the PC plays is not known, so no request is compared: %s", exc)
            return None
        return Recording(recorder, self._own, self._clock)
