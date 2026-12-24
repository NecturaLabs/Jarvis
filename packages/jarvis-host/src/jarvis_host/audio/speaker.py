"""Speech output: the cue sounds, the voices, the `pw-play` speaker with its queue, audio programs.

Playback goes through PipeWire's own `pw-play`. What else `jarvis_host.audio` offers (capture,
the wake
word, end of speech, transcription) is in the modules beside this one.
"""

import collections
import contextlib
import logging
import os
import select
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal, Protocol

import numpy as np

from jarvis import contract
from jarvis.logfiles import carrying
from jarvis_host.audioerror import AudioError, AudioProgramStoppedError
from jarvis_host.espeak import letter_a
from jarvis_host.pcm import joined, nothing, to_int16

log = logging.getLogger(__name__)

type Cue = Literal["listening", "heard", "dropped", "failed", "thinking"]
# The notes of each cue: frequency (Hz), seconds and level at `audio.cue_level` 5. "listening"
# rises after the wake word; "heard" falls, softer, once a request is taken; "dropped" is one low
# note when a wake word ends with no request (the owner, 2026-12-01: silence after a request made
# it seem unheard); "failed" is a lower falling pair when a request failed (the model or agent
# errored, or the words could not be made out); "thinking" is one soft, short note, repeated while a
# request works and nothing was said yet (`audio.thinking_sound`).
CUES: dict[Cue, tuple[tuple[float, float, float], ...]] = {
    "listening": ((880.0, 0.10, 0.25), (1320.0, 0.15, 0.25)),
    "heard": ((1320.0, 0.06, 0.16), (990.0, 0.10, 0.16)),
    "dropped": ((392.0, 0.20, 0.18),),
    "failed": ((311.0, 0.12, 0.2), (233.0, 0.22, 0.2)),
    "thinking": ((660.0, 0.12, 0.06),),
}
CUE_RATE = 24000
DEFAULT_CUE_LEVEL = 5  # `audio.cue_level` that plays each cue at its own level in `CUES`
MAX_CUE_PEAK = 0.9  # a louder level stops here, short of clipping


def render_cue(kind: Cue, level: int = DEFAULT_CUE_LEVEL) -> bytes:
    """Return a cue as 16-bit mono PCM at `CUE_RATE`, scaled by `level` (1 to 10, 5 as made)."""
    scale = level / DEFAULT_CUE_LEVEL
    notes: list[NDArray[np.float64]] = []
    for freq, seconds, base in CUES[kind]:
        t = np.arange(int(CUE_RATE * seconds)) / CUE_RATE
        fade = np.minimum(1.0, np.minimum(t, t[::-1]) / 0.01)
        notes.append(min(base * scale, MAX_CUE_PEAK) * np.sin(2 * np.pi * freq * t) * fade)
    return to_int16(np.concatenate(notes)).tobytes()


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence
    from typing import BinaryIO

    from numpy.typing import NDArray

    from jarvis.config import BlueTtsConfig, PocketTtsConfig


KOKORO_PREFIX = "kokoro:"
BLUETTS_PREFIX = "bluetts:"
POCKETTTS_PREFIX = "pockettts:"
_VOICE_FILES: Final[dict[str, list[str]]] = contract.models()["voices"]
BLUETTS_FILES: Final[tuple[str, ...]] = tuple(_VOICE_FILES["bluetts"])
POCKETTTS_FILES: Final[tuple[str, ...]] = tuple(_VOICE_FILES["pockettts"])
BOOST_FRESH_S = 2.0  # how long one reading of whether other audio plays is used
SPEECH_BOOST_DB = 3.0  # how much louder speech is while another program plays audio


def voice_files(
    data_dir: Path,
    voice: str,
    *,
    bluetts: BlueTtsConfig | None = None,
    pockettts: PocketTtsConfig | None = None,
) -> list[Path]:
    """Return the files a voice setting needs (`kokoro:`, `bluetts:`, `pockettts:`, or Piper)."""
    if voice.startswith(KOKORO_PREFIX):
        base = data_dir / "voices" / "kokoro"
        return [base / file for file in _VOICE_FILES["kokoro"]]
    if voice.startswith(BLUETTS_PREFIX):
        base = data_dir / "voices" / "bluetts"
        name = voice.removeprefix(BLUETTS_PREFIX)
        custom = bluetts.voices.get(name) if bluetts is not None else None
        voice_path = custom.file if custom is not None else base / "voices" / f"{name}.json"
        return [*(base / file for file in BLUETTS_FILES), voice_path]
    if voice.startswith(POCKETTTS_PREFIX):
        base = data_dir / "voices" / "pockettts"
        name = voice.removeprefix(POCKETTTS_PREFIX)
        custom = pockettts.voices.get(name) if pockettts is not None else None
        voice_path = custom.file if custom is not None else base / "voices" / f"{name}.npz"
        return [*(base / file for file in POCKETTTS_FILES), voice_path]
    return [data_dir / "voices" / f"{voice}.onnx", data_dir / "voices" / f"{voice}.onnx.json"]


PEAK_LIMIT = 0.97  # of full scale: a raised sentence stays this far under clipping


def louder(pcm: bytes, factor: float) -> bytes:
    """Return int16 `pcm` raised by `factor`, or by less where its loudest sample would clip.

    The whole sentence is raised by the one factor, so nothing in it is squashed or distorted.
    """
    if factor <= 1 or not pcm:
        return pcm
    samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
    peak = float(np.abs(samples).max())
    gain = min(factor, PEAK_LIMIT * 32767 / peak) if peak else factor
    if gain <= 1:
        return pcm
    return np.clip(np.rint(samples * gain), -32768, 32767).astype(np.int16).tobytes()


class SpeechBoost:
    """How much louder to speak: `boost_db` (SPEECH_BOOST_DB) while another program plays audio.

    Whether one plays is read from PipeWire (`playing`, None when it cannot tell, then nothing
    is raised) at most once per `fresh_s`, only when a sentence is spoken, so an idle Jarvis
    reads nothing.
    """

    def __init__(
        self,
        boost_db: float,
        playing: Callable[[], bool | None],
        *,
        fresh_s: float = BOOST_FRESH_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Raise by `boost_db` while `playing` says another program plays, read on `clock`."""
        super().__init__()
        self._factor = 10 ** (boost_db / 20)
        self._playing = playing
        self._fresh_s = fresh_s
        self._clock = clock
        self._lock = threading.Lock()
        self._read_at: float | None = None
        self._others = False

    def __call__(self) -> float:
        """Return the factor to raise the next sentence by (1: as it is)."""
        if self._factor <= 1:
            return 1.0
        with self._lock:
            now = self._clock()
            if self._read_at is None or now - self._read_at >= self._fresh_s:
                self._others = self._playing() is True
                self._read_at = now
            return self._factor if self._others else 1.0


class Voice(Protocol):
    """One loaded voice: `Kokoro`, `BlueTTS`, `PocketTTS` or a Piper voice."""

    def pieces(
        self, text: str, between: Callable[[], object] = ..., /
    ) -> Iterator[NDArray[np.int16]]:
        """Yield `text` spoken, piece by piece, calling `between` before each is made."""
        ...

    def synthesize(self, text: str, /) -> NDArray[np.int16]:
        """Return `text` spoken."""
        ...


class PiperSpeech:
    """A Piper voice at a speed."""

    def __init__(self, model: Path, speed: float) -> None:
        """Load the model file."""
        super().__init__()
        from piper_tts import PiperVoice, SynthesisConfig

        self._piper = PiperVoice.load(model)
        # Piper's length scale is the time per sound, so a faster speed is a shorter one.
        self._settings = SynthesisConfig(length_scale=self._piper.config.length_scale / speed)
        self._english = self._piper.config.espeak_voice.startswith("en")
        self.rate = 22050  # until it has spoken

    def pieces(
        self, text: str, between: Callable[[], object] = nothing
    ) -> Iterator[NDArray[np.int16]]:
        """Yield `text` spoken, sentence by sentence, calling `between` before each is made."""
        between()
        said = letter_a(text) if self._english else text
        for chunk in self._piper.synthesize(said, self._settings):
            self.rate = chunk.sample_rate
            yield np.frombuffer(chunk.audio_int16_bytes, dtype=np.int16)
            between()

    def synthesize(self, text: str) -> NDArray[np.int16]:
        """Return `text` spoken."""
        return joined(self.pieces(text))


def load_voice(  # ruff: ignore[too-many-parameters] - voice, speed and custom voice configs
    data_dir: Path,
    voice: str,
    speed: float,
    *,
    phoneme_map: bool = False,
    language: Callable[[], str] = str,
    bluetts: BlueTtsConfig | None = None,
    pockettts: PocketTtsConfig | None = None,
) -> tuple[Voice, Callable[[], int]]:
    """Load the voice a setting names; return it with what tells the rate it speaks at."""
    files = voice_files(data_dir, voice, bluetts=bluetts, pockettts=pockettts)
    if voice.startswith(KOKORO_PREFIX):
        from jarvis_host.kokoro import SAMPLE_RATE, Kokoro

        kokoro = Kokoro(
            files[0],
            files[1],
            voice.removeprefix(KOKORO_PREFIX),
            speed=speed,
            phoneme_map=phoneme_map,
            language=language,
        )
        return kokoro, lambda: SAMPLE_RATE
    if voice.startswith(BLUETTS_PREFIX):
        from jarvis_host.bluetts import SAMPLE_RATE as BLUETTS_RATE
        from jarvis_host.bluetts import BlueTTS

        name = voice.removeprefix(BLUETTS_PREFIX)
        custom = bluetts.voices.get(name) if bluetts is not None else None
        blue = BlueTTS(
            data_dir / "voices" / "bluetts",
            custom.file if custom is not None else name,
            speed=speed,
            language=language,
            espeak_voice=custom.espeak_voice if custom is not None else "",
            gain_db=custom.gain_db if custom is not None else None,
        )
        return blue, lambda: BLUETTS_RATE
    if voice.startswith(POCKETTTS_PREFIX):
        from jarvis_host.pockettts import SAMPLE_RATE as POCKETTTS_RATE
        from jarvis_host.pockettts import PocketTTS

        name = voice.removeprefix(POCKETTTS_PREFIX)
        custom = pockettts.voices.get(name) if pockettts is not None else None
        voice_path = (
            custom.file
            if custom is not None
            else data_dir / "voices" / "pockettts" / "voices" / f"{name}.npz"
        )
        pocket = PocketTTS(
            data_dir / "voices" / "pockettts",
            voice_path,
            speed=speed,
            gain_db=custom.gain_db if custom is not None else None,
            temperature=custom.temperature if custom is not None else None,
            lsd_steps=custom.lsd_steps if custom is not None else None,
            precision=(custom.precision or None) if custom is not None else None,
        )
        return pocket, lambda: POCKETTTS_RATE
    piper = PiperSpeech(files[0], speed)
    return piper, lambda: piper.rate


def _build_synthesizer(  # ruff: ignore[too-many-parameters] - voice, speed and custom voice configs
    data_dir: Path,
    voice: str,
    speed: float,
    *,
    phoneme_map: bool = False,
    language: Callable[[], str] = str,
    bluetts: BlueTtsConfig | None = None,
    pockettts: PocketTtsConfig | None = None,
) -> Callable[[str], tuple[bytes, int]]:
    loaded, rate = load_voice(
        data_dir,
        voice,
        speed,
        phoneme_map=phoneme_map,
        language=language,
        bluetts=bluetts,
        pockettts=pockettts,
    )

    def run(text: str) -> tuple[bytes, int]:
        pcm = loaded.synthesize(text).tobytes()
        return pcm, rate()

    return run


def make_synthesizer(  # ruff: ignore[too-many-parameters] - the voice, its fallback and how it speaks
    data_dir: Path,
    voice: str,
    speed: float,
    *,
    phoneme_map: bool = False,
    language: Callable[[], str] = str,
    fallback_voice: str = "",
    bluetts: BlueTtsConfig | None = None,
    pockettts: PocketTtsConfig | None = None,
) -> Callable[[str], tuple[bytes, int]]:
    """Return text -> (int16 PCM bytes, sample rate) for the configured voice.

    Falls back lazily to `fallback_voice` (or the best installed gender-matched voice model) when
    `voice` cannot speak the language of an utterance, or speaks an English notice if no model can.
    """
    from jarvis_host.voicefallback import resolve_voice  # ruff: ignore[import-outside-top-level] - only when building a speaker

    primary = _build_synthesizer(
        data_dir,
        voice,
        speed,
        phoneme_map=phoneme_map,
        language=language,
        bluetts=bluetts,
        pockettts=pockettts,
    )
    fallbacks: dict[str, Callable[[str], tuple[bytes, int]]] = {}

    def speak(text: str) -> tuple[bytes, int]:
        target, spoken = resolve_voice(
            voice,
            text,
            language(),
            data_dir,
            fallback=fallback_voice,
            bluetts=bluetts,
            pockettts=pockettts,
        )
        if target == voice:
            return primary(spoken)
        runner = fallbacks.get(target)
        if runner is None:
            runner = _build_synthesizer(
                data_dir,
                target,
                speed,
                phoneme_map=phoneme_map,
                language=language,
                bluetts=bluetts,
                pockettts=pockettts,
            )
            fallbacks[target] = runner
        return runner(spoken)

    return speak


AUDIO_PROGRAM_STDERR_BYTES = 4096  # the end of an audio program's error output kept for the log
AUDIO_PROGRAM_POLL_S = 0.05  # how often to check for cancellation
AUDIO_PROGRAM_END_S = 1.0  # how long the end of an audio program and of its stderr is waited for


def _keep_end(fd: int, kept: bytearray) -> bool:
    """Keep the tail of the available stderr; return False at end of stream."""
    try:
        chunk = os.read(fd, 65536)
    except BlockingIOError:
        return True
    kept += chunk
    del kept[:-AUDIO_PROGRAM_STDERR_BYTES]
    return bool(chunk)


def _end_group(proc: subprocess.Popen[bytes], fd: int, kept: bytearray, *, open_: bool) -> None:
    """Kill an audio program's process group, reap it and read the rest of its stderr.

    Each wait is bounded: a child that left the group and holds the pipe open, or a program
    stuck in the kernel, is given AUDIO_PROGRAM_END_S and then left, never waited for.
    """
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)  # the program and everything it started
    try:
        proc.wait(timeout=AUDIO_PROGRAM_END_S)
    except subprocess.TimeoutExpired:
        log.warning("an audio program (pid %d) did not end after it was killed", proc.pid)
    ends = time.monotonic() + AUDIO_PROGRAM_END_S
    while open_ and (left := ends - time.monotonic()) > 0:
        if select.select([fd], [], [], left)[0]:
            open_ = _keep_end(fd, kept)


def run_audio_program(
    cmd: list[str], timeout_s: float, cancelled: Callable[[], bool], *, cwd: Path | None = None
) -> tuple[int, str]:
    """Run an audio program to its end; return its exit code and stderr.

    It has no standard input and writes its audio to a file for the speaker. It runs
    in a process group of its own, which is killed when `cancelled()` turns true, after
    `timeout_s`, and once it has exited, so nothing it started outlives it. Only the last
    `AUDIO_PROGRAM_STDERR_BYTES` of its stderr are kept, read without blocking.

    Raises:
        AudioProgramStoppedError: `cancelled()` turned true and the program was killed.
        AudioError: it could not start, or ran past `timeout_s` and was killed.
    """
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            start_new_session=True,
            cwd=cwd,
        )
    except OSError as exc:
        msg = f"could not start {cmd[0]}: {exc}"
        raise AudioError(msg) from exc
    assert proc.stderr is not None  # ruff: ignore[assert] - started with a pipe
    fd = proc.stderr.fileno()
    kept = bytearray()
    open_ = True
    pidfd = -1
    ends = time.monotonic() + timeout_s
    try:
        os.set_blocking(fd, False)
        pidfd = os.pidfd_open(proc.pid)  # readable once it exits; it stays unreaped till then
        while True:
            if cancelled():
                msg = f"{Path(cmd[0]).name} was stopped: the request was cancelled"
                raise AudioProgramStoppedError(msg)
            left = ends - time.monotonic()
            if left <= 0:
                msg = f"{Path(cmd[0]).name} ran past {timeout_s:g} s and was stopped"
                raise AudioError(msg)
            watched = [pidfd, fd] if open_ else [pidfd]
            ready = select.select(watched, [], [], min(AUDIO_PROGRAM_POLL_S, left))[0]
            if fd in ready:
                open_ = _keep_end(fd, kept)
            if pidfd in ready:
                break
    finally:
        _end_group(proc, fd, kept, open_=open_)
        if pidfd >= 0:
            os.close(pidfd)
        proc.stderr.close()
    return proc.returncode, kept.decode("utf-8", errors="replace")


type AudioWorker = subprocess.Popen[bytes]


def start_audio_worker(
    command: list[str], *, cwd: Path, env: dict[str, str], errors: BinaryIO
) -> AudioWorker:
    """Start a converter with a byte stream in each direction."""
    return subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=errors,
        bufsize=0,
        cwd=cwd,
        env=env,
        start_new_session=True,
    )


def stop_audio_worker(worker: AudioWorker) -> None:
    """Close the request pipe, then reap the worker and close its reply pipe."""
    with contextlib.suppress(OSError):
        if worker.stdin is not None:
            worker.stdin.close()
    try:
        worker.wait(timeout=AUDIO_PROGRAM_END_S)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(worker.pid, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            worker.wait(timeout=AUDIO_PROGRAM_END_S)
    if worker.stdout is not None:
        worker.stdout.close()


def pw_play_command(rate: int) -> list[str]:
    """Return the `pw-play` command for raw mono 16-bit PCM on standard input."""
    return ["pw-play", "--raw", "--rate", str(rate), "--channels", "1", "--format", "s16", "-"]


PLAY_GRACE_S = 10.0  # how long playback may run past the sound's own length before it is ended
LINGER_S = 0.3  # how long an open player waits for the next sentence before it is closed
WRITE_STEP = 4096  # bytes handed to the player at a time (one pipe page; about 0.085 s at 24 kHz)
QUIET = 300  # samples at or below this level count as silence at the ends of a sentence
LEAD_KEEP_S = 0.03  # silence kept before the first word Jarvis says
TAIL_KEEP_S = 0.2  # silence kept after each sentence (the voice pads about 0.35 s)
# How long after a wake-like sentence ends the wake word stays ignored: the player's buffer and
# the wake model's own lag, so the end of the sentence heard late does not wake Jarvis.
GUARD_TAIL_S = 1.0
# A song is checked for its own wake word in chunks, so a hit guards only its own stretch; each
# chunk is checked together with the second before it, so a phrase across two is still heard whole.
SONG_CHUNK_S = 2.5
SONG_OVERLAP_S = 1.0
LYRIC_SLACK_S = (
    0.1  # a word is read with a chunk it is sung this close to (its timing is the score's)
)


@dataclass(frozen=True, slots=True)
class _Sound:
    """A sound made elsewhere, queued to be played: int16 mono samples, and its timed words."""

    pcm: bytes
    rate: int
    lyrics: tuple[tuple[float, float, str], ...]
    times: int = 1

    def rest(self, heard_s: float) -> list[_Sound]:
        """Return what is left to play of this sound once its first `heard_s` seconds played.

        The pass that was cut goes on from where it was cut, its words timed from there; the
        passes after it follow whole. A sound not begun yet (`heard_s` below 0) is left whole.
        """
        seconds = len(self.pcm) / (2 * self.rate)
        if seconds <= 0:
            return []
        heard_s = max(0.0, heard_s)
        passes = min(self.times, int(heard_s // seconds))
        left = self.times - passes
        into = heard_s - passes * seconds
        cut = 2 * int(into * self.rate)
        rest: list[_Sound] = []
        if left and 0 < cut < len(self.pcm):
            lyrics = tuple(
                (max(0.0, start - into), end - into, text)
                for start, end, text in self.lyrics
                if end > into
            )
            rest.append(_Sound(self.pcm[cut:], self.rate, lyrics))
            left -= 1
        if left:
            rest.append(_Sound(self.pcm, self.rate, self.lyrics, left))
        return rest


def _call(run: Callable[[], None]) -> None:
    run()


@dataclass(slots=True)
class _Playback:
    text: str = ""
    sound: _Sound | None = None
    track_reply: bool = False
    heard: bool = False  # stays counted if the same sentence is replayed after a hold
    after: Callable[[], object] | None = None  # waited for once made, before it plays
    # Runs something with the log labels of the request that queued it.
    within: Callable[[Callable[[], None]], None] = field(default_factory=lambda: carrying(_call))


@dataclass(slots=True)
class _Played:
    """A sentence or sound and when it plays on the speaker's clock."""

    start: float
    end: float
    item: _Playback
    sent: bool = False


type _Item = tuple[int, _Playback]  # the run it was queued in and what to play


def trim_silence(pcm: bytes, rate: int, *, lead_s: float | None, tail_s: float) -> bytes:
    """Return int16 `pcm` with its leading and trailing silence cut to `lead_s` and `tail_s`.

    `lead_s` None keeps the leading silence (the pause between two sentences). A clip with no
    sound at all comes back empty.
    """
    samples = np.frombuffer(pcm, dtype=np.int16)
    loud = np.flatnonzero(np.abs(samples.astype(np.int32)) > QUIET)
    if loud.size == 0:
        return b""
    start = 0 if lead_s is None else max(0, int(loud[0]) - int(lead_s * rate))
    end = min(samples.size, int(loud[-1]) + 1 + int(tail_s * rate))
    return samples[start:end].tobytes()


class Converter(Protocol):
    """Turns synthesized speech into another voice (`jarvis_host.rvc.RvcSpeech`)."""

    def convert(self, pcm: bytes, rate: int, stopped: Callable[[], bool]) -> tuple[bytes, int]:
        """Return the sentence converted, or as it was when `stopped()` or on failure."""
        ...

    def close(self) -> None:
        """Release what the converter holds; it converts nothing after this."""
        ...


class Speaker:
    """Speaks through `pw-play` with a synthesizer from `make_synthesizer`.

    Sentences are queued and spoken in order by one worker thread, each synthesized while the
    one before it plays, through one player for as long as sentences keep coming. Once the
    voice's rate is known, a new player is started as the sentence it is for begins to be made,
    so its start-up does not wait for the synthesis. A sentence may follow a sound played apart
    (`queue`'s `after`): it is made meanwhile and handed to the player once that has ended. A
    sound made elsewhere (a song) takes its place in the same queue (`queue_sound`) and plays the
    same way.
    `hush` drops what has not been heard yet, so the owner can speak over Jarvis. `hold` stops
    the playing at once but keeps what was not heard, from the start of the sentence it cut;
    `resume` plays that on, or a `hush` drops it. `take_heard` says which sentences began to
    play, so what the owner heard of a reply spoken over is known.
    """

    def __init__(  # ruff: ignore[too-many-parameters] - the player's settings, keyword-only
        self,
        synthesize: Callable[[str], tuple[bytes, int]],
        *,
        player: Callable[[int], list[str]] = pw_play_command,
        converter: Converter | None = None,
        grace_s: float = PLAY_GRACE_S,
        own_wake: Callable[[bytes, int, str], bool] | None = None,
        linger_s: float = LINGER_S,
        clock: Callable[[], float] = time.monotonic,
        record_output: Callable[[bytes | memoryview, int], None] | None = None,
        cue_level: int = DEFAULT_CUE_LEVEL,
        boost: Callable[[], float] | None = None,
    ) -> None:
        """Use `synthesize` for text to speech; `player` builds the playback command for a rate.

        `converter` turns each synthesized sentence into another voice (an RVC voice).
        `own_wake` tells whether a synthesized sentence (its sound, its rate and its text) would
        trigger the wake word itself. `clock` times when each sentence plays (tests). The cues
        are made once, here, at `cue_level` (`audio.cue_level`). `boost` gives the factor to
        raise a sentence by, read as each is handed to the player (`speech_boost`).
        """
        super().__init__()
        self._synthesize = synthesize
        self._converter = converter
        self._player = player
        self._grace_s = grace_s
        self._own_wake = own_wake
        self._linger_s = linger_s
        self._clock = clock
        self._record_output = record_output
        self._boost = boost
        self._lock = threading.Condition()
        self._items: collections.deque[_Item] = collections.deque()  # waiting for the worker
        self._doing: _Item | None = None  # taken by the worker, not yet handed to the player
        self._taken_run: int | None = None  # the run of the sentence the worker is at
        self._played: list[_Played] = []  # handed to the open player in this run
        self._held = False  # `hold` stopped the playing: nothing plays until `resume` or `hush`
        self._kept: list[_Playback] = []  # what `hold` cut, played on by `resume`
        self._heard: list[str] = []  # sentences that began to play, for `take_heard`
        self._pending = 0  # sentences queued, being synthesized or being handed to the player
        self._run = 0  # raised by `hush`: sentences queued before it are dropped
        self._error: AudioError | None = None
        # When each wake-like sentence plays (start, end plus GUARD_TAIL_S), on `_clock`.
        self._guards: list[tuple[float, float]] = []
        self._ends = 0.0  # when the sound handed to the open player will have played
        self._worker: threading.Thread | None = None
        self._proc: subprocess.Popen[bytes] | None = None  # the open player
        self._rate = 0
        self._player_run = 0  # the run the open player was started for
        self._last_rate = 0  # the rate the voice made its last sound at; 0 before any
        self._opened = 0.0
        self._written_s = 0.0
        # Every cue player running: cues can overlap, and `stop` ends each of them.
        self._chimes: set[subprocess.Popen[bytes]] = set()
        self._clips: set[subprocess.Popen[bytes]] = set()  # those of them that say a line
        self._chimes_lock = threading.Lock()
        self._cues = {kind: render_cue(kind, cue_level) for kind in CUES}
        self._voice = 0  # raised by `set_synthesizer`
        self._first_audio: float | None = (
            None  # when the first sound since `take_first_audio` plays
        )
        self._stopped = threading.Event()

    @property
    def busy(self) -> bool:
        """True while sentences are waiting, being synthesized, playing or held (not hushed)."""
        with self._lock:
            return self._busy()

    def _busy(self) -> bool:
        playing = self._proc is not None and self._player_run == self._run
        dropped = self._taken_run not in {None, self._run}  # hushed while the worker is at it
        return self._pending > dropped or playing or self._held

    @property
    def sounding(self) -> bool:
        """Whether Jarvis's own voice is playing now: a reply, a song or a line.

        A cue is none, nor is a reply that was hushed or held: what is said over those is another's.
        """
        return (self._proc is not None and self._player_run == self._run) or bool(self._clips)

    @property
    def interruptible(self) -> bool:
        """False while a sentence that would trigger the wake word by itself is playing."""
        with self._lock:
            now = self._clock()
            self._guards = [guard for guard in self._guards if guard[1] > now]
            return not any(start <= now for start, _ in self._guards)

    def say(self, text: str) -> None:
        """Speak `text` after anything already queued; return once it has all played.

        A player that cannot be started or does not finish is an `AudioError`.
        """
        self.queue(text)
        self.wait()

    def set_synthesizer(
        self,
        synthesize: Callable[[str], tuple[bytes, int]],
        converter: Converter | None = None,
        *,
        keep_converter: bool = False,
    ) -> None:
        """Use the new synthesizer for sentences that have yet to start synthesis.

        A speed change keeps the converter. A new voice takes its own and closes the old one.
        """
        old = None
        with self._lock:
            if self._stopped.is_set():
                old = converter
            else:
                self._synthesize = synthesize
                if not keep_converter:
                    old, self._converter = self._converter, converter
                    if old is converter:
                        old = None
                self._voice += 1
        if old is not None:
            old.close()

    @property
    def voice(self) -> int:
        """A number that changes each time the voice does (`set_synthesizer`)."""
        with self._lock:
            return self._voice

    def render(self, text: str) -> tuple[bytes, int]:
        """Return `text` as the voice in use says it, trimmed as a first sentence, to play later.

        It is made now, apart from the queue, and a hush does not cut it short: a line kept for
        later (`play_clip`) costs no synthesis when it plays. A failure of the synthesizer is
        raised; one of the converter leaves the line in the voice it converts from, as it does a
        sentence.
        """
        with self._lock:
            synthesize, converter = self._synthesize, self._converter
        pcm, rate = synthesize(text)
        if pcm and converter is not None:
            pcm, rate = converter.convert(pcm, rate, self._stopped.is_set)
        self._last_rate = rate
        return trim_silence(pcm, rate, lead_s=LEAD_KEEP_S, tail_s=TAIL_KEEP_S), rate

    def queue(
        self, text: str, *, track_reply: bool = False, after: Callable[[], object] | None = None
    ) -> None:
        """Have `text` spoken after what is already queued, and return at once.

        `after` is called once the sentence is made and before it is handed to the player, and
        waits for a sound playing apart (a cue, a line) to end, so the sentence follows it
        without waiting for its own synthesis.
        """
        if not text.strip():
            return
        self._put(_Playback(text, track_reply=track_reply, after=after))

    def queue_sound(
        self,
        pcm: bytes,
        rate: int,
        lyrics: Sequence[tuple[float, float, str]] = (),
        times: int = 1,
    ) -> None:
        """Have int16 mono `pcm` at `rate` played after what is already queued; return at once.

        It plays as it is, its silences included (a song's rests are part of it). `lyrics` are
        the words it says, each with the seconds it is heard in, for the check that it would
        not trigger the wake word itself: each chunk is checked with the words heard in it.
        It plays `times` times back to back; one pass is checked, and the seam between two.
        """
        if pcm:
            self._put(_Playback(sound=_Sound(pcm, rate, tuple(lyrics), max(1, times))))

    def _put(self, speech: _Playback) -> None:
        if self._stopped.is_set():
            return
        with self._lock:
            self._pending += 1
            if self._worker is None:
                self._worker = threading.Thread(
                    target=self._work, name="jarvis-speech", daemon=True
                )
                self._worker.start()
            self._items.append((self._run, speech))
            self._lock.notify_all()

    def wait(self) -> None:
        """Return once everything queued has played or was hushed.

        A failure of synthesis or of the player since the last wait is raised here, as the
        `AudioError` the worker kept.
        """
        with self._lock:
            while self._busy():
                self._lock.wait()
            error, self._error = self._error, None
        if error is not None:
            raise error

    def take_heard(self) -> list[str]:
        """Return reply sentences that began playing, once each even if replayed."""
        with self._lock:
            self._note_heard(self._clock())
            heard, self._heard = self._heard, []
            return heard

    def take_first_audio(self) -> float | None:
        """Return when the first sound handed to the player since the last call starts, once.

        The time is on the speaker's clock; None when nothing was played meanwhile.
        """
        with self._lock:
            first, self._first_audio = self._first_audio, None
            return first

    def _note_first_audio(self, start: float) -> None:
        """Keep when the first sound since `take_first_audio` plays, under the lock."""
        if self._first_audio is None:
            self._first_audio = start

    def _note_heard(self, now: float) -> None:
        """Count the reply sentences that have started, under the lock."""
        for played in self._played:
            item = played.item
            if played.sent and played.start <= now and item.track_reply and not item.heard:
                self._heard.append(item.text)
                item.heard = True

    def hush(self) -> None:
        """Drop every sentence not yet heard and end the one playing, at once; ends a hold."""
        with self._lock:
            self._held = False
            self._kept.clear()
            self._pending -= len(self._items)
            self._items.clear()
            proc = self._end_run(self._clock())
        if proc is not None:
            with contextlib.suppress(OSError):
                proc.terminate()

    def hold(self) -> None:
        """Stop playing at once, keeping what was not heard yet for `resume`.

        The sentence that was playing is kept whole, to be said again from its start; a sound
        (a song) goes on from where it stopped. Sentences queued meanwhile wait behind them.
        Until `resume` or `hush` the speaker is busy, so `wait` waits.
        """
        with self._lock:
            if self._held or self._stopped.is_set():
                return
            now = self._clock()
            kept: list[_Playback] = []
            for played in self._played:
                if played.end <= now:
                    continue
                sound = played.item.sound
                if sound is None:
                    kept.append(played.item)
                else:
                    rests = sound.rest(now - played.start)
                    kept.extend(_Playback(sound=rest, within=played.item.within) for rest in rests)
            if self._doing is not None:  # synthesized meanwhile; dropped by the run's end
                kept.append(self._doing[1])
            self._held = True
            self._kept = kept
            proc = self._end_run(now)
            self._items = collections.deque((self._run, speech) for _, speech in self._items)
        if proc is not None:
            with contextlib.suppress(OSError):
                proc.terminate()

    def resume(self) -> None:
        """Play on what `hold` kept, then what was queued meanwhile; nothing without a hold."""
        with self._lock:
            if not self._held:
                return
            self._held = False
            kept, self._kept = self._kept, []
            if self._stopped.is_set():
                return
            self._items.extendleft((self._run, speech) for speech in reversed(kept))
            self._pending += len(kept)
            self._lock.notify_all()

    def _end_run(self, now: float) -> subprocess.Popen[bytes] | None:
        """End the run that is playing (under the lock); return the player to end."""
        self._run += 1
        self._guards.clear()  # what held the wake phrase is no longer playing
        self._note_heard(now)
        self._played.clear()
        self._doing = None
        self._lock.notify_all()
        return self._proc

    def _work(self) -> None:
        while True:
            item = self._next()
            if item is None:
                self._close()
                continue
            try:
                item[1].within(partial(self._try, item))
            finally:
                with self._lock:  # taken off the queue, so a hush did not count it
                    self._pending -= 1
                    self._taken_run = None
                    if self._doing is item:
                        self._doing = None
                    self._lock.notify_all()

    def _try(self, item: _Item) -> None:
        try:
            self._speak(*item)
        except AudioError as exc:
            self._failed(exc)
        except Exception as exc:
            log.exception("speech synthesis failed")
            self._failed(AudioError(f"speech synthesis failed: {exc}"))

    def _next(self) -> _Item | None:
        """Take the next item to play; None once the open player has lingered with nothing.

        Nothing is taken while the speaker is held.
        """
        with self._lock:
            deadline: float | None = None
            while self._held or not self._items:
                if self._proc is None:
                    self._lock.wait()
                    continue
                if deadline is None:
                    deadline = time.monotonic() + self._linger_s
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                self._lock.wait(left)
            item = self._items.popleft()
            self._doing = item
            self._taken_run = item[0]
            return item

    def _failed(self, error: AudioError) -> None:
        self._end_player()
        with self._lock:
            self._error = self._error or error

    def _current(self, run: int) -> bool:
        return run == self._run and not self._stopped.is_set()

    def _speech_pcm(self, run: int, text: str) -> tuple[bytes, int]:
        with self._lock:
            synthesize, converter = self._synthesize, self._converter
        pcm, rate = synthesize(text)
        if pcm and converter is not None and self._current(run):
            return converter.convert(pcm, rate, lambda: not self._current(run))
        return pcm, rate

    def _made(self, run: int, text: str) -> tuple[bytes, int]:
        """Return `text` synthesized; once the rate is known, a new player starts meanwhile."""
        if self._proc is None and self._last_rate:
            self._open(self._last_rate, run)
        pcm, rate = self._speech_pcm(run, text)
        self._last_rate = rate
        return pcm, rate

    def _sentence_sound(self, pcm: bytes, rate: int) -> bytes:
        """Return a sentence's sound trimmed of the voice's padding, raised by the boost."""
        first = self._proc is None or not self._written_s  # nothing given to the player yet
        lead_s = LEAD_KEEP_S if first else None
        pcm = trim_silence(pcm, rate, lead_s=lead_s, tail_s=TAIL_KEEP_S)
        return pcm if self._boost is None else louder(pcm, self._boost())

    @staticmethod
    def _follow(speech: _Playback) -> None:
        """Wait for what `speech` follows (`queue`'s `after`), once: said again, it waits not."""
        if speech.after is not None:
            speech.after()
            speech.after = None

    def _speak(self, run: int, speech: _Playback) -> None:
        text, sound = speech.text, speech.sound
        if not self._current(run):
            return
        pcm, rate = (sound.pcm, sound.rate) if sound is not None else self._made(run, text)
        if not self._current(run):
            return
        if self._proc is not None and (rate != self._rate or self._player_run != run):
            self._close()  # another rate, or a player a hush has ended
        if sound is None:  # a sentence's padding is the voice's; a sound's silence is its own
            pcm = self._sentence_sound(pcm, rate)
        if not pcm:
            return
        times = sound.times if sound is not None else 1
        spans = (
            self._repeated_spans(pcm, rate, sound, run)
            if sound is not None
            else self._sentence_spans(pcm, rate, text)
        )
        self._follow(speech)
        with self._lock:
            if run != self._run:  # hushed during the check: it will not be played
                return
            # It plays once what the open player already holds has played; a new player, or one
            # started ahead and given nothing yet, starts it now. Kept before the player opens,
            # so the guard is never late.
            now = self._clock()
            start = max(now, self._ends if self._proc is not None and self._written_s else 0.0)
            self._ends = start + times * len(pcm) / (2 * rate)
            self._guards.extend((start + a, start + b + GUARD_TAIL_S) for a, b in spans)
            # From here a hold finds it among what was handed to the player, not as being made.
            self._note_heard(now)
            self._played = [p for p in self._played if p.end > now]
            played = _Played(start, self._ends, speech)
            self._played.append(played)
            self._doing = None
        if spans:
            log.info("a sentence sounds like the wake word; it cannot be spoken over")
        proc = self._proc or self._open(rate, run)
        for _ in range(times):
            with self._lock:
                if proc is None or not self._current(run):
                    return
                played.sent = True
                self._note_first_audio(played.start)
            self._write(proc, pcm, run)

    def _repeated_spans(
        self, pcm: bytes, rate: int, sound: _Sound, run: int
    ) -> list[tuple[float, float]]:
        """Return the guarded seconds of a sound played `sound.times` times back to back.

        Every pass sounds the same, so one is checked and its spans repeat in each; the seam,
        where a pass's last second runs into the next one's start, is checked once on its own.
        """
        spans = self._song_spans(pcm, rate, sound.lyrics, run)
        if sound.times == 1:
            return spans
        seconds = len(pcm) / (2 * rate)
        tail_s = min(SONG_OVERLAP_S, seconds)
        head_s = min(SONG_CHUNK_S, seconds)
        seam = pcm[len(pcm) - 2 * int(tail_s * rate) :] + pcm[: 2 * int(head_s * rate)]
        words = " ".join(
            [t for _start, b, t in sound.lyrics if b > seconds - tail_s - LYRIC_SLACK_S]
            + [t for a, _end, t in sound.lyrics if a < head_s + LYRIC_SLACK_S]
        )
        seams = (
            [(seconds - tail_s, seconds + head_s)]
            if self._current(run) and self._sounds_like_wake(seam, rate, words)
            else []
        )
        return [
            (a + n * seconds, b + n * seconds)
            for n in range(sound.times)
            for a, b in [*spans, *(seams if n < sound.times - 1 else [])]
        ]

    def _sentence_spans(self, pcm: bytes, rate: int, text: str) -> list[tuple[float, float]]:
        """Return the seconds of a sentence (start, end) that would trigger the wake word.

        It is checked whole, so that is all of it or none.
        """
        return [(0.0, len(pcm) / (2 * rate))] if self._sounds_like_wake(pcm, rate, text) else []

    def _song_spans(
        self, pcm: bytes, rate: int, lyrics: Sequence[tuple[float, float, str]], run: int
    ) -> list[tuple[float, float]]:
        """Return the seconds of a song (start, end) that would trigger the wake word.

        It is checked in chunks of `SONG_CHUNK_S`, each with the second before it, against the
        sound of the chunk and only the words sung in it, so one word that sounds like the wake
        word guards its own stretch and not the whole song.
        """
        total = len(pcm) // 2
        step = int(SONG_CHUNK_S * rate)
        spans: list[tuple[float, float]] = []
        for first in range(0, total, step):
            if not self._current(run):
                break
            end = min(total, first + step)
            back = max(0, first - int(SONG_OVERLAP_S * rate))
            a, b = back / rate, end / rate
            words = " ".join(
                text
                for start, stop, text in lyrics
                if start < b + LYRIC_SLACK_S and stop > a - LYRIC_SLACK_S
            )
            if self._sounds_like_wake(pcm[2 * back : 2 * end], rate, words):
                spans.append((a, b))
        return spans

    def _sounds_like_wake(self, pcm: bytes, rate: int, text: str) -> bool:
        """Return whether `pcm` would trigger the wake word; a check that fails counts as yes."""
        if self._own_wake is None:
            return False
        try:
            return self._own_wake(pcm, rate, text)
        except Exception:
            log.exception("the own-voice wake check failed")
            return True  # the safe answer: this sentence cannot be spoken over

    def _open(self, rate: int, run: int) -> subprocess.Popen[bytes] | None:
        cmd = self._player(rate)
        if not self._current(run):
            return None
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError as exc:
            msg = f"could not start {cmd[0]}: {exc}"
            raise AudioError(msg) from exc
        if proc.stdin is not None:
            os.set_blocking(proc.stdin.fileno(), False)  # a stuck player cannot block a write
        with self._lock:
            self._proc = proc
            self._rate = rate
            self._player_run = run
            self._opened = time.monotonic()
            self._written_s = 0.0
        if not self._current(run):  # a hush or stop that came while the player was starting
            with contextlib.suppress(OSError):
                proc.terminate()
        return proc

    def _write(self, proc: subprocess.Popen[bytes], pcm: bytes, run: int) -> None:
        """Hand `pcm` to the player as fast as it takes it.

        Raises:
            AudioError: the player stopped taking sound without a hush or stop.
        """
        stdin = proc.stdin
        assert stdin is not None  # ruff: ignore[assert] - started with a pipe
        fd = stdin.fileno()
        view = memoryview(pcm)
        progress = time.monotonic()
        while view:
            if not self._current(run):
                return
            if time.monotonic() - progress > self._grace_s:
                msg = "the player stopped taking sound"
                raise AudioError(msg)
            _, ready, _ = select.select([], [fd], [], self._grace_s)
            if not ready:
                msg = "the player stopped taking sound"
                raise AudioError(msg)
            try:
                written = os.write(fd, view[:WRITE_STEP])
            except BlockingIOError:
                continue  # the pipe filled between select and write
            except OSError as exc:
                if not self._current(run):
                    return
                msg = f"the player stopped: {exc}"
                raise AudioError(msg) from exc
            if self._record_output is not None:
                self._record_output(view[:written], self._rate)
            view = view[written:]
            progress = time.monotonic()
        with self._lock:
            self._written_s += len(pcm) / (2 * self._rate)

    def _close(self) -> None:
        """Let the open player finish what it was given, then end it.

        A player that does not finish in time is killed and reported at the next `wait`.
        """
        proc = self._proc
        if proc is None:
            return
        with contextlib.suppress(OSError):
            if proc.stdin is not None:
                proc.stdin.close()
        left_s = max(0.0, self._written_s - (time.monotonic() - self._opened))
        try:
            proc.wait(timeout=left_s + self._grace_s)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            with self._lock:
                self._error = self._error or AudioError(
                    f"{self._player(self._rate)[0]} did not finish playing"
                )
        self._release()

    def _end_player(self) -> None:
        proc = self._proc
        if proc is not None:
            with contextlib.suppress(OSError):
                proc.kill()
            with contextlib.suppress(OSError):
                if proc.stdin is not None:
                    proc.stdin.close()
            proc.wait()
            self._release()

    def _release(self) -> None:
        with self._lock:
            self._proc = None  # a guard still running out keeps its end: the tail may be heard
            self._lock.notify_all()

    def _play(
        self, pcm: bytes, rate: int, started: Callable[[], None] | None, *, speaks: bool
    ) -> None:
        cmd = self._player(rate)
        if self._stopped.is_set():
            return
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError as exc:
            msg = f"could not start {cmd[0]}: {exc}"
            raise AudioError(msg) from exc
        with self._chimes_lock:
            self._chimes.add(proc)
            if speaks:
                self._clips.add(proc)
        if started is not None:
            started()
        if self._stopped.is_set():  # a stop that came while the player was starting
            with contextlib.suppress(OSError):
                proc.terminate()
        try:
            proc.communicate(pcm, timeout=len(pcm) / (2 * rate) + self._grace_s)
            if proc.returncode == 0 and self._record_output is not None:
                self._record_output(pcm, rate)
        except subprocess.TimeoutExpired as exc:
            proc.kill()
            proc.communicate()
            msg = f"{cmd[0]} did not finish playing"
            raise AudioError(msg) from exc
        finally:
            with self._chimes_lock:
                self._chimes.discard(proc)
                self._clips.discard(proc)

    def chime(self, kind: Cue = "listening", started: Callable[[], None] | None = None) -> None:
        """Play a short cue (`CUES`) and return once it has played.

        "listening" rises after the wake word (about 0.25 s); "heard", softer and falling, says a
        request was taken while the answer is worked out; "dropped", one low note, says a wake
        word ended with no request; "failed", a low falling pair, a request failed; "thinking", one
        soft note, Jarvis is still working. `started` is called as the player starts.
        """
        self._play(self._cues[kind], CUE_RATE, started, speaks=False)

    def play_clip(self, pcm: bytes, rate: int, started: Callable[[], None] | None = None) -> None:
        """Play int16 mono `pcm` at `rate` on a player of its own, as a cue is; return once played.

        It is not queued: what is queued plays beside it, and `hush` does not end it (`stop`
        does). `started` is called as the player starts.
        """
        self._play(pcm, rate, started, speaks=True)

    def stop(self) -> None:
        """Stop speaking now and for good (Jarvis is shutting down); safe from any thread.

        Nothing is spoken after it, and the player running now is ended.
        """
        self._stopped.set()
        self.hush()
        with self._lock:
            converter, self._converter = self._converter, None
        if converter is not None:
            converter.close()
        with self._chimes_lock:
            chimes = list(self._chimes)
        for chime in chimes:
            with contextlib.suppress(OSError):
                chime.terminate()
