"""Capturing an utterance: speech until trailing silence, with the early transcript."""

import itertools
import logging
import os
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

import numpy as np

from jarvis.audio import AudioError, keyword_tail, write_wav
from jarvis.voice.constants import (
    EARLY_AFTER_S,
    END_OF_SPEECH,
    FRAME_S,
    NO_SPEECH,
    PRE_ROLL_FRAMES,
    TAIL_GAP_FRAMES,
    WAKE_DEDUPE_S,
)
from jarvis.voice.parts import Utterance, VadModel

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from numpy.typing import NDArray

    from jarvis.config import AudioConfig

log = logging.getLogger(__name__)


@runtime_checkable
class _Leads(Protocol):
    """A wake word heard late (the Azure helper), which keeps the audio up to its detection.

    That audio starts `audio.AZURE_LEAD_BACK` before the keyword ended.
    """

    def after_wake(self) -> list[NDArray[np.int16]]: ...


def with_lead(
    wake: object, frames: Iterator[NDArray[np.int16]]
) -> tuple[Iterator[NDArray[np.int16]], int]:
    """Return `frames` after those a late wake word kept, and how many of those are its keyword."""
    lead = wake.after_wake() if isinstance(wake, _Leads) else []
    return itertools.chain(lead, frames), keyword_tail(lead)


class EarlyTranscript:
    """Transcribes a request at its last pause, while the end of speech is still waited for.

    `pause` is `capture_utterance`'s `on_pause`: it starts a transcription unless one is still
    running (at most one at a time) or the speech so far is too short for a request (`begin`).
    `settle` keeps the result for the capture only when the request ended on the silence of the
    pause it was made at; `take` hands it over once. Whatever is not taken is never used, so a
    request gets one transcript: this one or its own.
    """

    def __init__(self, transcribe: Callable[[NDArray[np.int16]], str]) -> None:
        """Transcribe with `transcribe`, which may raise `AudioError`."""
        super().__init__()
        self._transcribe = transcribe
        self._min_speech_s = 0.0
        self._may_start: Callable[[], bool] = lambda: True
        self._lock = threading.Lock()
        self._last: object | None = None  # the capture's last pause, told apart by identity
        self._run: tuple[object, threading.Thread, list[str | AudioError]] | None = None
        self._ready: NDArray[np.int16] | None = None  # the capture the result belongs to
        self._known: tuple[NDArray[np.int16], str] | None = None  # a transcript made already

    def begin(self, min_speech_s: float, may_start: Callable[[], bool] = lambda: True) -> None:
        """Start a capture whose request needs at least `min_speech_s` of speech.

        `may_start` is asked at a pause before a transcription starts; False holds it back.
        What an earlier capture left (a result never taken, a run that ended) goes now.
        """
        with self._lock:
            self._min_speech_s, self._last, self._may_start = min_speech_s, None, may_start
            self._ready = None
            if self._run is not None and not self._run[1].is_alive():
                self._run = None

    def pause(self, samples: NDArray[np.int16], speech_s: float) -> None:
        """Start transcribing `samples`, the speech so far, unless one runs or it is too short.

        Nor when the capture's `may_start` (`begin`) says the speech may not be a request yet.
        """
        with self._lock:
            self._last = pause = object()
            running = self._run is not None and self._run[1].is_alive()
            if running or speech_s < self._min_speech_s:
                return
            may_start = self._may_start
        if not may_start():  # asked outside the lock: it may take a moment
            return
        with self._lock:
            if self._last is not pause or (self._run is not None and self._run[1].is_alive()):
                return
            out: list[str | AudioError] = []
            thread = threading.Thread(
                target=self._work, args=(samples, out), name="jarvis-stt-early", daemon=True
            )
            self._run = (pause, thread, out)
            thread.start()

    def _work(self, samples: NDArray[np.int16], out: list[str | AudioError]) -> None:
        try:
            out.append(self._transcribe(samples))
        except AudioError as exc:
            out.append(exc)

    def settle(self, heard: Utterance) -> None:
        """Keep the early result for `heard` when nothing was said after the pause it is from."""
        with self._lock:
            run = self._run
            ended = heard.reason == END_OF_SPEECH and heard.samples is not None
            self._ready = (
                heard.samples if ended and run is not None and run[0] is self._last else None
            )
            self._last = None

    def wait_out(self) -> None:
        """Wait for a transcription still running, so another one does not start beside it."""
        with self._lock:
            run = self._run
        if run is not None:
            run[1].join()

    def keep(self, samples: NDArray[np.int16], text: str) -> None:
        """Keep `text`, made already, as the transcript `take` gives for `samples`, once.

        Words said over Jarvis are made out to steer the request in flight; when it cannot take
        them they are answered on their own, and are not transcribed twice (`VoiceSteer`).
        """
        with self._lock:
            self._known = (samples, text)

    def take(self, samples: NDArray[np.int16]) -> str | None:
        """Return the early transcript of `samples`, waiting for it; None when there is none.

        A transcription made for other speech is waited out and dropped, so two never run at
        once. One kept for `samples` (`keep`) is given first.
        """
        with self._lock:
            run, ready, known = self._run, self._ready, self._known
            self._run = self._ready = self._known = None
        if run is not None:
            run[1].join()
        if known is not None and known[0] is samples:
            return known[1]
        if run is None:
            return None
        if ready is not samples or not run[2] or isinstance(run[2][0], AudioError):
            return None  # a failed early run: the request is transcribed again on its own
        return run[2][0]


def same_wake(first: float | None, second: float) -> bool:
    """Whether two wake words heard at these times are one, heard twice."""
    return first is not None and abs(first - second) <= WAKE_DEDUPE_S


@dataclass(slots=True)
class _Pause:
    """Tells `capture_utterance`'s `on_pause` once in each run of trailing silence."""

    call: Callable[[NDArray[np.int16], float], None] | None
    end_s: float  # the silence that ends the request: no pause is told then
    told: bool = False

    def after(self, silent_s: float, kept: list[NDArray[np.int16]], speech_s: float) -> None:
        if not silent_s:
            self.told = False
        elif self.call is not None and not self.told and EARLY_AFTER_S <= silent_s < self.end_s:
            self.told = True
            self.call(np.concatenate(kept), speech_s)


def capture_utterance(  # ruff: ignore[too-many-arguments] - the capture's settings and its pause hook
    frames: Iterator[NDArray[np.int16]],
    vad: VadModel,
    cfg: AudioConfig,
    *,
    lead_frames: int = 0,
    wake_window_s: float = 0.0,
    on_pause: Callable[[NDArray[np.int16], float], None] | None = None,
) -> Utterance:
    """Collect speech until trailing silence, a no-speech timeout or the length cap.

    Speech starts at a probability of `vad_threshold` and goes on while it stays above
    `vad_exit_threshold`, so a breath or a soft syllable inside a sentence is not silence. Only
    frames at the entry threshold count toward `speech_s`. The first `lead_frames` frames are the
    wake word's own tail: they neither start the request nor count as its speech, and are kept
    only when the request starts within `TAIL_GAP_FRAMES` after them, so a pause after the wake
    word is waited out like the silence before any other request. Otherwise up to
    `PRE_ROLL_FRAMES` from before speech are kept, none of them the tail's. When speech
    starts immediately, keep listening through `wake_window_s` before ending on silence,
    since that first speech may still be the wake phrase.

    `on_pause` is told the speech so far, and its `speech_s`, each time trailing silence first
    reaches `EARLY_AFTER_S` (and before it ends the request), so the request can be transcribed
    while the end is still being waited for. When the request then ends on that silence, nothing
    was said after the last pause it was told of.
    """
    vad.reset()
    kept: list[NDArray[np.int16]] = []
    recent: list[tuple[int, NDArray[np.int16]]] = []
    started = False
    silent_s = 0.0
    waited_s = 0.0
    speech_s = 0.0
    earliest_end_s = 0.0
    pause = _Pause(on_pause, cfg.end_silence_s)
    exit_threshold = cfg.vad_exit_threshold
    for number, frame in enumerate(frames):
        probability = vad.speech_probability(frame)
        speech = probability >= cfg.vad_threshold and number >= lead_frames
        if speech:
            speech_s += FRAME_S
        if not started:
            recent.append((number, frame))
            if number >= lead_frames + TAIL_GAP_FRAMES:  # too late for the tail to be kept
                del recent[:-PRE_ROLL_FRAMES]
            if number >= lead_frames:  # the wait starts once the wake word has ended
                waited_s += FRAME_S
            if speech:
                started = True
                tail_kept = number < lead_frames + TAIL_GAP_FRAMES
                earliest_end_s = wake_window_s if tail_kept else 0.0
                first = 0 if tail_kept else max(lead_frames, number + 1 - PRE_ROLL_FRAMES)
                kept.extend(f for n, f in recent if n >= first)
            elif waited_s >= cfg.no_speech_timeout_s:
                return Utterance(None, NO_SPEECH)
            continue
        kept.append(frame)
        silent_s = 0.0 if probability >= exit_threshold else silent_s + FRAME_S
        pause.after(silent_s, kept, speech_s)
        if silent_s >= cfg.end_silence_s and (number + 1) * FRAME_S >= earliest_end_s:
            return Utterance(np.concatenate(kept), END_OF_SPEECH, speech_s)
        if len(kept) * FRAME_S >= cfg.max_utterance_s:
            return Utterance(np.concatenate(kept), "length cap", speech_s)
    return Utterance(np.concatenate(kept) if kept else None, "stream ended", speech_s)


def why_no_request(heard: Utterance) -> str:
    """Say why a capture after the wake word holds no request."""
    if heard.samples is None:
        return heard.reason
    return f"{heard.speech_s:.2f} s of speech is too little"


def keep_for_debugging(samples: NDArray[np.int16]) -> Path | None:
    """Save the owner's utterance when `JARVIS_DEBUG_AUDIO_DIR` is set, readable by the owner only.

    Debugging never gets in the way of a request: a folder that cannot be written is logged.
    """
    folder = os.environ.get("JARVIS_DEBUG_AUDIO_DIR", "")
    if not folder:
        return None
    path = Path(folder) / f"utterance-{time.time_ns()}.wav"
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".utterance-") as handle:
            write_wav(handle, samples)
            handle.flush()
            os.link(handle.name, path, follow_symlinks=False)
    except OSError as exc:
        log.warning("could not keep the utterance for debugging: %s", exc)
        return None
    log.info("saved the utterance to %s", path)
    return path
