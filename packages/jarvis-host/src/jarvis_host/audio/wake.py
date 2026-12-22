"""The wake word: LiveKit's model, Azure's keyword helper, and telling Jarvis's own voice."""

import collections
import contextlib
import logging
import math
import os
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

import numpy as np

from jarvis_host.audio.base import FRAME, RATE, quiet_session_options, to_16k
from jarvis_host.audioerror import AudioError

if TYPE_CHECKING:
    import re
    from collections.abc import Callable, Mapping, Sequence
    from typing import IO

    from numpy.typing import NDArray

log = logging.getLogger(__name__)


def wake_load_errors(paths: Sequence[Path]) -> dict[Path, str]:
    """Return, for each of `paths` that LiveKit cannot load as the runtime does, the reason.

    Loading reads the file into an ONNX Runtime session; it plays and records nothing.
    """
    from livekit.wakeword import WakeWordModel

    model = WakeWordModel(sess_options=quiet_session_options())
    errors: dict[Path, str] = {}
    for path in paths:
        try:
            model.load_model(path)
        except (OSError, ValueError) as exc:
            errors[path] = str(exc)
    return errors


# A wake score over Jarvis's speech that falls short but is logged: its own voice stays near 0.05.
NEAR_MISS = 0.2
# The frames kept before a detection with `audio.keep_wake_clips`: the last 3 s of what was scored.
CLIP_LEAD_FRAMES = math.ceil(3 * RATE / FRAME)


# The lowest idle score that counts as a try at the wake word (`audio.keep_wake_clips`, ADR 0038).
# Jarvis's own voice never scored above 0.06 (ADR 0012), so 0.15 is two and a half times that, and
# under the 0.2 that `NEAR_MISS` reports. A judgement, not a measurement on the owner's room: the
# audit's `wake_near_miss` counts show where real tries land, and the floor follows them.
IDLE_PEAK_FLOOR = 0.15
# The frames held for tries: 20 s, 250 frames of 2.5 KiB, so about 625 KiB however long Jarvis runs.
PEAK_WINDOW_FRAMES = math.ceil(20 * RATE / FRAME)
NEAR_MISS_BEFORE_FRAMES = math.ceil(1.5 * RATE / FRAME)  # a near miss's audio before its peak
NEAR_MISS_AFTER_FRAMES = math.ceil(0.5 * RATE / FRAME)  # and after it
# A try is a near miss of the wake only from a second before it (nearer is the wake's own rise, and
# already in its clip) and up to 15 s before it (past that it is not the same try again).
NEAR_MISS_GAP_FRAMES = math.ceil(RATE / FRAME)
NEAR_MISS_OLDEST_FRAMES = 15 * RATE // FRAME
MAX_NEAR_MISSES = 3  # the tries kept with one wake: the three nearest its threshold


@dataclass(frozen=True, slots=True)
class NearMiss:
    """A try at the wake word that fell short: its model, peak score, threshold and audio."""

    model: str
    score: float
    threshold: float
    seconds_before: float
    frames: list[NDArray[np.int16]]


@dataclass(frozen=True, slots=True)
class Detection:
    """A detected wake word: its model, the score it got and needed, and the audio scored."""

    model: str
    score: float
    threshold: float
    frames: list[NDArray[np.int16]]
    near_misses: tuple[NearMiss, ...] = ()


@dataclass(frozen=True, slots=True)
class _Peak:
    """The highest idle score of one try at a wake word, and the frame it came on."""

    model: str
    score: float
    threshold: float
    position: int  # the frame's number in all that this detector scored


@runtime_checkable
class KeepsDetections(Protocol):
    """A wake word that can keep the audio of a detection (wake clips, the voice library)."""

    def keep_audio(self, on_peak: Callable[[str, float], None] | None = None) -> None:
        """Keep the last seconds scored from now on, to hand them over with a detection.

        `on_peak` is told the model and score of each try that fell short while idle.
        """
        ...

    def take_detection(self) -> Detection | None:
        """Return, once, the last detection; None when its audio was not kept."""
        ...

    def forget_audio(self) -> None:
        """Drop the audio kept so far, and a detection not taken: it leads to no later wake."""
        ...


@runtime_checkable
class NotesDetections(Protocol):
    """A wake word that can say what each detection scored, without audio (the voice library)."""

    def note_detections(self) -> None:
        """Keep each detection's model, score and threshold from now on, and no audio."""
        ...

    def take_detection(self) -> Detection | None:
        """Return, once, the last detection; None when none was kept."""
        ...


class WakeWord:
    """LiveKit streaming wake word models, one per phrase, heard side by side."""

    def __init__(
        self,
        model_paths: Sequence[Path],
        threshold: float,
        thresholds: Mapping[str, float] | None = None,
        over_speech: float | None = None,
    ) -> None:
        """Load the model files, leaving out with a warning any that is missing or unusable.

        Each model is held to its own score in `thresholds`, by the name of its file, or else to
        `threshold`. While Jarvis speaks (`heard_over_speech`) a model needs at most
        `over_speech`: Jarvis's own voice in the microphone lowers the owner's score.

        One bad file (missing, half copied, not a streaming model) must not leave Jarvis deaf to
        the others; only when none loads is the last error (an `OSError` or `ValueError`) raised,
        as it would be for a single model.
        """
        super().__init__()
        from livekit.wakeword import WakeWordModel

        self._model = WakeWordModel(sess_options=quiet_session_options())
        error: OSError | ValueError | None = None
        loaded = 0
        for number, path in enumerate(model_paths, 1):
            try:
                self._model.load_model(path)
            except (OSError, ValueError) as exc:
                log.warning(
                    "wake word model %d cannot be used (%s); not listening for it", number, exc
                )
                error = exc
            else:
                loaded += 1
        if not loaded and error is not None:
            raise error
        self._threshold = threshold
        self._thresholds = dict(thresholds or {})
        self._over_speech = over_speech
        self._closest: tuple[str, float] | None = None  # the best miss while Jarvis spoke
        self._scored: collections.deque[NDArray[np.int16]] | None = None  # kept only on request
        self._detection: Detection | None = None
        self._scored_count = 0  # frames scored while keeping audio: the next frame's number
        self._peaks: collections.deque[_Peak] = collections.deque(maxlen=PEAK_WINDOW_FRAMES)
        self._rising: dict[str, _Peak] = {}  # each model's try in progress
        self._on_peak: Callable[[str, float], None] | None = None
        self._noting = False  # keep each detection, with or without audio (`note_detections`)

    def heard(self, frame: NDArray[np.int16]) -> bool:
        """Feed one frame; return True when any of the wake phrases was detected."""
        return self._heard(frame, speaking=False)

    def heard_over_speech(self, frame: NDArray[np.int16]) -> bool:
        """Feed one frame heard while Jarvis speaks; True when a wake phrase was detected.

        A score that falls short is kept for `closest_miss`.
        """
        return self._heard(frame, speaking=True)

    def closest_miss(self) -> str | None:
        """Return, once, the highest score over Jarvis's speech that fell short, from NEAR_MISS."""
        closest, self._closest = self._closest, None
        if closest is None:
            return None
        name, score = closest
        return f"{name} score {score:.2f} (threshold {self._needed(name, speaking=True):.2f})"

    def keep_audio(self, on_peak: Callable[[str, float], None] | None = None) -> None:
        """Keep the last seconds scored from now on, to hand them over with a detection.

        While idle, each try at a wake phrase that peaks between `IDLE_PEAK_FLOOR` and its
        threshold is logged at debug level and told to `on_peak` (the model and score), and the
        tries of the last 15 s go with the next detection as `near_misses`.
        """
        self._scored = collections.deque(maxlen=PEAK_WINDOW_FRAMES)
        self._on_peak = on_peak
        self._noting = True

    def note_detections(self) -> None:
        """Keep each detection's model, score and threshold, holding no audio for it.

        With `keep_audio` too, a detection also carries its audio and tries.
        """
        self._noting = True

    @property
    def kept_frames(self) -> int:
        """How many frames are held for clips: none unless `keep_audio` was asked, 20 s at most."""
        return 0 if self._scored is None else len(self._scored)

    def take_detection(self) -> Detection | None:
        """Return, once, the last detection; None when its audio was not kept."""
        detection, self._detection = self._detection, None
        return detection

    def forget_audio(self) -> None:
        """Drop the audio kept so far, and a detection not taken; the model's state stays."""
        self._detection = None
        if self._scored is not None:
            self._scored.clear()
        self._peaks.clear()
        self._rising.clear()

    def _heard(self, frame: NDArray[np.int16], *, speaking: bool) -> bool:
        if self._scored is not None:
            self._scored.append(frame)
            self._scored_count += 1
        scores = self._model.predict(frame)
        over = {
            name: score
            for name, score in scores.items()
            if score >= self._needed(name, speaking=speaking)
        }
        if not over:
            if self._scored is not None:
                self._track(scores, speaking=speaking)
            if speaking and scores:
                name = max(scores, key=scores.__getitem__)
                best = self._closest[1] if self._closest is not None else NEAR_MISS
                if scores[name] >= best:
                    self._closest = (name, scores[name])
            return False
        heard = ", ".join(
            f"{name} score {over[name]:.2f} (threshold {self._needed(name, speaking=speaking):.2f})"
            for name in sorted(over, key=over.__getitem__, reverse=True)
        )
        log.info("wake word %s", heard)
        if self._noting:
            best = max(over, key=over.__getitem__)
            needed = self._needed(best, speaking=speaking)
            held = [] if self._scored is None else list(self._scored)
            misses = self._near_misses(held) if held else ()
            self._detection = Detection(best, over[best], needed, held[-CLIP_LEAD_FRAMES:], misses)
        if self._scored is not None:
            self._scored.clear()
            self._peaks.clear()
            self._rising.clear()
        self._closest = None
        self._model.reset()
        return True

    def _track(self, scores: Mapping[str, float], *, speaking: bool) -> None:
        """Follow each model's idle score; a try ends when its score falls under the floor.

        A wake phrase heard over Jarvis's own voice is judged by a lower score, so nothing is
        followed then, and the tries in progress end.
        """
        if speaking:
            for name in list(self._rising):
                self._found(self._rising.pop(name))
            return
        position = self._scored_count - 1
        for name, score in scores.items():
            run = self._rising.get(name)
            if score >= IDLE_PEAK_FLOOR:
                if run is None or score > run.score:
                    self._rising[name] = _Peak(name, score, self._needed(name), position)
            elif run is not None:
                self._found(self._rising.pop(name))

    def _found(self, peak: _Peak) -> None:
        self._peaks.append(peak)
        log.debug("wake near miss: %s %.2f", peak.model, peak.score)
        if self._on_peak is not None:
            self._on_peak(peak.model, peak.score)

    def _near_misses(self, held: list[NDArray[np.int16]]) -> tuple[NearMiss, ...]:
        """Return the strongest tries before the wake `held` ends with, apart, in time order."""
        wake = self._scored_count - 1
        first = self._scored_count - len(held)
        reach = NEAR_MISS_BEFORE_FRAMES + NEAR_MISS_AFTER_FRAMES
        chosen: list[_Peak] = []
        for peak in sorted(self._peaks, key=lambda p: (p.score, p.position), reverse=True):
            if not NEAR_MISS_GAP_FRAMES <= wake - peak.position <= NEAR_MISS_OLDEST_FRAMES:
                continue
            if all(abs(peak.position - other.position) > reach for other in chosen):
                chosen.append(peak)
            if len(chosen) == MAX_NEAR_MISSES:
                break
        return tuple(
            NearMiss(
                peak.model,
                peak.score,
                peak.threshold,
                round((wake - peak.position) * FRAME / RATE, 2),
                held[
                    max(peak.position - NEAR_MISS_BEFORE_FRAMES, first) - first : min(
                        peak.position + NEAR_MISS_AFTER_FRAMES, wake
                    )
                    - first
                    + 1
                ],
            )
            for peak in sorted(chosen, key=lambda p: p.position)
        )

    def _needed(self, name: str, *, speaking: bool = False) -> float:
        needed = self._thresholds.get(name, self._threshold)
        if speaking and self._over_speech is not None:
            return min(needed, self._over_speech)
        return needed

    def reset(self) -> None:
        """Forget audio heard so far."""
        self._model.reset()
        self.forget_audio()


AZURE_HELPER = Path(__file__).parent.with_name("azure_wake_helper.py")
AZURE_READY_S = 30.0  # how long the helper may take to load and try its model
AZURE_CLOSE_S = 1.0  # how long the helper may take to end once its input closes
AZURE_HISTORY = 40  # frames kept (3.2 s), so the words right after the keyword are not lost
AZURE_LEAD_BACK = RATE // 4  # start a request 0.25 s before the keyword's reported end
AZURE_ERR_LINES = 20


def keyword_tail(lead: list[NDArray[np.int16]]) -> int:
    """Count the frames of a late wake word's `lead` that start before the keyword ended.

    The lead begins `AZURE_LEAD_BACK` before the keyword's reported end and runs to the
    detection, which comes 0.3 to 0.6 s later: everything after that first quarter second may
    already be the request.
    """
    tail = 0
    start = 0
    for pcm in lead:
        if start >= AZURE_LEAD_BACK:
            break
        tail += 1
        start += pcm.size
    return tail


def azure_wake_command(python: Path, model: Path, *, check: bool = False) -> list[str]:
    """Return the command that runs the Azure keyword helper with no network.

    `unshare --net` gives the helper a network namespace with only a loopback that is down, so the
    closed-source Speech SDK it loads cannot reach anything over the network (AGENTS.md: voice
    activation stays local). It still runs as the owner, so local files and sockets are not
    walled off; ADR 0010 says what that leaves. `-I` stops the helper's Python reading environment
    variables, the user site folder or the current folder. With `check` it only tries the model.
    """
    cmd = ["unshare", "--map-current-user", "--net", "--", str(python), "-I", str(AZURE_HELPER)]
    return [*cmd, str(model), *(["--check"] if check else [])]


def azure_env() -> dict[str, str]:
    """Return the helper's environment: only what it needs, none of Jarvis's own."""
    return {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}


class AzureWake:
    """An Azure custom keyword model (a `.table` file), heard by a helper process.

    The helper (`jarvis_host.azure_wake_helper`) runs in its own Python, with no network; frames are
    written to it as they come, and each `wake <sample>` line it prints is one detection that
    ended at that sample. The model's own threshold decides, so `audio.wake_threshold` does not
    apply. A detection arrives a few frames after the keyword, so the frames since its end are
    kept and handed to the request (`after_wake`).
    """

    def __init__(self, command: list[str], ready_s: float = AZURE_READY_S) -> None:
        """Start the helper with `command` and wait until it has tried its model.

        Raises:
            AudioError: the helper could not start, rejected the model, or was not ready in time.
        """
        super().__init__()
        self._lock = threading.Lock()
        self._wakes: list[int | None] = []
        self._dropped = False
        self._written = 0  # samples handed to the helper
        self._history: collections.deque[tuple[int, NDArray[np.int16]]] = collections.deque(
            maxlen=AZURE_HISTORY
        )
        self._lead: list[NDArray[np.int16]] = []
        self._errors: collections.deque[str] = collections.deque(maxlen=AZURE_ERR_LINES)
        self._ready = False
        try:
            self._proc = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=azure_env(),
            )
        except OSError as exc:
            msg = f"could not start the Azure wake helper: {exc}"
            raise AudioError(msg) from exc
        stdout, stdin, stderr = self._proc.stdout, self._proc.stdin, self._proc.stderr
        if stdout is None or stdin is None or stderr is None:  # pragma: no cover - Popen gave pipes
            msg = "the Azure wake helper has no pipes"
            raise AudioError(msg)
        self._stdin = stdin.fileno()
        self._stdin_file = stdin
        answered = threading.Event()  # "ready", or the helper's output ended first
        threading.Thread(
            target=self._read, args=(stdout, answered), name="jarvis-azure-wake", daemon=True
        ).start()
        self._err_reader = threading.Thread(
            target=self._read_errors, args=(stderr,), name="jarvis-azure-wake-err", daemon=True
        )
        self._err_reader.start()
        if not answered.wait(ready_s) or not self._ready:
            self.close()
            msg = f"the Azure wake helper did not start: {self._why()}"
            raise AudioError(msg)
        os.set_blocking(self._stdin, False)  # a stalled helper drops frames, never Jarvis

    def _read(self, stdout: IO[bytes], answered: threading.Event) -> None:
        try:
            for line in stdout:
                word, _, value = line.strip().partition(b" ")
                if word == b"ready":
                    self._ready = True
                    answered.set()
                elif word == b"wake":
                    with self._lock:
                        self._wakes.append(int(value) if value.isdigit() else None)
        finally:
            answered.set()

    def _read_errors(self, stderr: IO[bytes]) -> None:
        for line in stderr:  # drained, so a chatty helper never blocks on a full pipe
            text = line.decode(errors="replace").rstrip()
            if text:
                self._errors.append(text[:300])
                log.debug("the Azure wake helper wrote %d characters", len(text))

    def _why(self) -> str:
        self._err_reader.join(timeout=AZURE_CLOSE_S)
        found = [line for line in self._errors if not line.startswith(("/", "["))]
        if found:
            return found[-1]
        code = self._proc.poll()
        return "no answer in time" if code is None else f"exit code {code}"

    def heard(self, frame: NDArray[np.int16]) -> bool:
        """Feed one frame; return True when the helper heard the keyword since the last call.

        Raises:
            AudioError: the helper has stopped.
        """
        if self._proc.poll() is not None:
            msg = f"the Azure wake helper stopped: {self._why()}"
            raise AudioError(msg)
        pcm = frame.astype(np.int16)
        try:
            os.write(self._stdin, pcm.tobytes())  # one frame is below PIPE_BUF: all or nothing
        except BlockingIOError:
            if not self._dropped:
                log.warning("the Azure wake helper is behind; dropping audio until it catches up")
            self._dropped = True
        except OSError as exc:
            msg = f"the Azure wake helper stopped: {exc.strerror or exc}"
            raise AudioError(msg) from exc
        else:
            self._dropped = False
            self._history.append((self._written, pcm))
            self._written += pcm.size
        with self._lock:
            wakes, self._wakes = self._wakes, []
        if not wakes:
            return False
        self._lead = self._since(wakes[-1])
        return True

    def _since(self, end: int | None) -> list[NDArray[np.int16]]:
        if end is None:
            return []
        start = max(0, end - AZURE_LEAD_BACK)
        lead: list[NDArray[np.int16]] = []
        for first, pcm in self._history:
            if first + pcm.size > start:
                lead.append(pcm[max(0, start - first) :])
        return lead

    def after_wake(self) -> list[NDArray[np.int16]]:
        """Return, once, the frames heard since the last detected keyword ended."""
        lead, self._lead = self._lead, []
        return lead

    def reset(self) -> None:
        """Forget a detection not yet reported and the audio kept for it."""
        with self._lock:
            self._wakes = []
        self._lead = []
        self._history.clear()

    def close(self) -> None:
        """End the helper (its input closes; it is killed if it does not end at once)."""
        with contextlib.suppress(OSError, ValueError):
            self._stdin_file.close()
        try:
            self._proc.wait(timeout=AZURE_CLOSE_S)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            self._proc.wait()
        for stream in (self._proc.stdout, self._proc.stderr):
            if stream is not None:
                with contextlib.suppress(OSError, ValueError):
                    stream.close()


class FallbackWake:
    """Listens with an Azure model until its helper fails, then with LiveKit's for good.

    A helper that dies mid-run (a model the SDK rejects later, a crash) is said in the log once,
    and Jarvis keeps listening instead of stopping.
    """

    def __init__(self, primary: AzureWake, fallback: Callable[[], _WakeModel]) -> None:
        """Use `primary`; on its failure, the wake word `fallback` makes."""
        super().__init__()
        self._primary: AzureWake | None = primary
        self._make = fallback
        self._backup: _WakeModel | None = None
        self._keep = False  # keep the audio of LiveKit's detections
        self._on_peak: Callable[[str, float], None] | None = None
        self._noting = False  # keep LiveKit's detections without audio (`note_detections`)

    def heard(self, frame: NDArray[np.int16]) -> bool:
        """Feed one frame to whichever model listens; True when it heard the wake word."""
        if self._primary is not None:
            try:
                return self._primary.heard(frame)
            except AudioError as exc:
                log.warning("%s; listening with LiveKit's wake word from now on", exc)
                self._primary.close()
                self._primary = None
        if self._backup is None:
            self._backup = self._make()
            if self._keep and isinstance(self._backup, KeepsDetections):
                self._backup.keep_audio(self._on_peak)
            elif self._noting and isinstance(self._backup, NotesDetections):
                self._backup.note_detections()
        return self._backup.heard(frame)

    def keep_audio(self, on_peak: Callable[[str, float], None] | None = None) -> None:
        """Keep the audio of LiveKit's detections; the Azure model reports no score to keep."""
        self._keep = True
        self._on_peak = on_peak
        if isinstance(self._backup, KeepsDetections):
            self._backup.keep_audio(on_peak)

    def note_detections(self) -> None:
        """Keep what LiveKit's detections scored, without audio; Azure's report no score."""
        self._noting = True
        if isinstance(self._backup, NotesDetections):
            self._backup.note_detections()

    def take_detection(self) -> Detection | None:
        """Return, once, LiveKit's last detection (None while Azure listens)."""
        if self._primary is None and isinstance(self._backup, KeepsDetections):
            return self._backup.take_detection()
        return None

    def forget_audio(self) -> None:
        """Drop the audio LiveKit's detector kept so far."""
        if isinstance(self._backup, KeepsDetections):
            self._backup.forget_audio()

    def heard_over_speech(self, frame: NDArray[np.int16]) -> bool:
        """Like `heard`, for a frame heard while Jarvis speaks (LiveKit's model needs less)."""
        if self._primary is None and isinstance(self._backup, OverSpeech):
            return self._backup.heard_over_speech(frame)
        return self.heard(frame)

    def closest_miss(self) -> str | None:
        """Return the best score that fell short over Jarvis's speech, once (LiveKit's only)."""
        return self._backup.closest_miss() if isinstance(self._backup, OverSpeech) else None

    def after_wake(self) -> list[NDArray[np.int16]]:
        """Return the frames heard since the keyword ended (Azure only)."""
        return self._primary.after_wake() if self._primary is not None else []

    def reset(self) -> None:
        """Forget audio heard so far."""
        if self._primary is not None:
            self._primary.reset()
        if self._backup is not None:
            self._backup.reset()

    def close(self) -> None:
        """End the helper, if it still runs."""
        if self._primary is not None:
            self._primary.close()


class _WakeModel(Protocol):
    def heard(self, frame: NDArray[np.int16]) -> bool: ...
    def reset(self) -> None: ...


@runtime_checkable
class OverSpeech(Protocol):
    """A wake word held to a lower score while Jarvis speaks (`audio.barge_in_threshold`)."""

    def heard_over_speech(self, frame: NDArray[np.int16]) -> bool:
        """Feed one frame heard while Jarvis speaks; True when a wake phrase was detected."""
        ...

    def closest_miss(self) -> str | None:
        """Return, once, the best score over Jarvis's speech that fell short, if one was kept."""
        ...


class OwnVoiceCheck:
    """Tells whether a sentence Jarvis is about to say would itself trigger the wake word.

    While such a sentence plays, the owner cannot speak over Jarvis (it would hear itself).
    It uses its own copy of the wake model, so the listening one keeps its state.
    """

    def __init__(self, wake: _WakeModel, names: re.Pattern[str] | None = None) -> None:
        """Check with `wake`, a wake model used for nothing else.

        `names` matches a sentence whose words alone would wake Jarvis: an Azure keyword model
        also wakes on "Jarvis" without "Hey", and only LiveKit's model checks the sound here.
        """
        super().__init__()
        self._wake = wake
        self._names = names

    def __call__(self, pcm: bytes, rate: int, text: str = "") -> bool:
        """Return True when `text` names the wake word or the wake model hears it in `pcm`."""
        if self._names is not None and self._names.search(text):
            return True
        samples = np.concatenate([to_16k(pcm, rate), np.zeros(RATE // 2, dtype=np.int16)])
        # The score a barge-in needs, since that is what the sentence could trigger.
        wake = self._wake
        heard = wake.heard_over_speech if isinstance(wake, OverSpeech) else wake.heard
        wake.reset()
        try:
            return any(
                heard(samples[i : i + FRAME]) for i in range(0, samples.size - FRAME + 1, FRAME)
            )
        finally:
            if isinstance(wake, OverSpeech):
                wake.closest_miss()  # its own sentences are no miss of the owner's
            wake.reset()
