"""The speech models at work: words to speech, speech to words, and the web's wake word.

The speech process answers with one of these for each kind of client (`server`).
"""

import contextlib
import functools
import logging
import shutil
import threading
from typing import TYPE_CHECKING, Final

import numpy as np

from jarvis import contract
from jarvis.sentences import sentence_end
from jarvis_host import espeak
from jarvis_host.audio import AudioError, Vad, foreign_language
from jarvis_host.audio.base import FRAME
from jarvis_host.audio.clean import for_hearing
from jarvis_host.audio.speechserver import SpeechServer, SpeechServerError
from jarvis_host.audio.wake import WakeWord
from jarvis_host.audioerror import HearingError
from jarvis_host.cli.common import VAD_MODEL, wake_files
from jarvis_host.media import watch
from jarvis_host.speakable import speakable
from jarvis_host.speechproc import wire
from jarvis_host.speechproc.bank import VoiceBank
from jarvis_host.speechproc.base import NothingSpokenError
from jarvis_host.speechproc.dictation import Dictation, LiveListening
from jarvis_host.speechproc.turns import POLL_S, StoppedError, Turns
from jarvis_host.voicefallback import resolve_voice

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator, Sequence
    from pathlib import Path

    from numpy.typing import NDArray

    from jarvis.config import Config
    from jarvis_host.kokoro import Kokoro, Timed
    from jarvis_host.speechproc.base import Lane, State
    from jarvis_host.voice.parts import VadModel

log = logging.getLogger(__name__)

VOXTYPE_SETTINGS = "voxtype-web.toml"
MOST_READ: Final[int] = contract.LIMITS["speech"]["request_characters"]  # spoken of one text
NOTHING: Final = "nothing was spoken"
UNLOADABLE = (OSError, ValueError, RuntimeError)  # what a voice or model that is not there raises


def _never() -> bool:
    return False


def _sayable(text: str) -> Iterator[str]:
    """Yield what is to be said of each sentence of `text`, `MOST_READ` characters in all."""
    room, start = MOST_READ, 0
    while room > 0 and start < len(text):
        end = sentence_end(text, start) or len(text)
        words = speakable(text[start:end].strip())[:room].strip()
        start = end
        if words:
            room -= len(words)
            yield words


_loading_cleaner = threading.Lock()


def cleaner(data_dir: Path) -> Callable[[NDArray[np.int16]], NDArray[np.int16]] | None:
    """Return what turns the noise in a recording down, loaded once per process."""
    with _loading_cleaner:
        return _cleaner(data_dir)


@functools.cache
def _cleaner(data_dir: Path) -> Callable[[NDArray[np.int16]], NDArray[np.int16]] | None:
    return for_hearing(data_dir)


def samples_of(pcm: bytes) -> NDArray[np.int16]:
    """Return 16-bit PCM as samples of their own."""
    return np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype="<i2").astype(np.int16)


class Ear:
    """A wake word detector fed with whole frames (`base.WakeEar`)."""

    def __init__(self, detector: WakeWord) -> None:
        """Listen with `detector`, which keeps what it heard from one burst to the next."""
        super().__init__()
        self._detector = detector

    def heard(self, frames: bytes) -> int | None:
        """Return the number of the first whole frame a wake word ended in, or None."""
        samples = samples_of(frames)
        for number in range(len(samples) // FRAME):
            if self._detector.heard(samples[number * FRAME : (number + 1) * FRAME]):
                return number
        return None

    def phrase(self) -> str:
        """Return the wake word that was heard last."""
        found = self._detector.take_detection()
        return found.model.replace("_", " ") if found is not None and found.model else "hey jarvis"


class _EarsOf:
    """What hears for one dictation (`dictation.Ears`), until it is stopped."""

    def __init__(self, engine: SpeechEngine, stopped: Callable[[], bool]) -> None:
        self._engine, self._stopped = engine, stopped

    def live(self, samples: NDArray[np.int16]) -> str | None:
        return self._engine.live(samples)

    def hear_all(self, samples: NDArray[np.int16]) -> str:
        return self._engine.hear_all(samples, self._stopped)


class SpeechEngine:
    """Speaks and hears with the models of one `[audio]` table (`base.Engine`, and more)."""

    def __init__(  # ruff: ignore[too-many-parameters] - what it shares, and each model's test seam
        self,
        cfg: Config,
        lane: Lane = "web",
        *,
        bank: VoiceBank | None = None,
        turns: Turns | None = None,
        transcribe: Callable[[NDArray[np.int16]], str] | None = None,
        live_words: Callable[[NDArray[np.int16]], str | None] | None = None,
        vad: Callable[[], VadModel] | None = None,
    ) -> None:
        """Use the models `cfg` names, each loaded when first needed.

        `bank` and `turns` are shared by the engines of one process. The rest are for tests.
        """
        super().__init__()
        self.cfg = cfg
        self.lane: Lane = lane
        self._bank = bank or VoiceBank()
        self._turns = turns or Turns()
        self._hearing = threading.Lock()  # one recording at a time, over everyone who asks
        self._transcribe = transcribe
        self._live_words = live_words
        self._vad = vad
        self._video: Callable[[bytes, float], str] | None = None

    # --- speaking -------------------------------------------------------------------------------

    def load(self, voice: str, *, speed: float | None = None, language: str = "") -> None:
        """Have a voice ready; one that cannot be loaded raises what `VoiceBank.get` does."""
        self._bank.get(self.cfg, voice, self._speed(speed), language, self.lane)

    def keep(self, voices: Sequence[str]) -> threading.Thread:
        """Load `voices` on a thread of its own, so the first reply has no delay."""

        def load() -> None:
            for voice in voices:
                try:
                    self.load(voice)
                except UNLOADABLE as exc:
                    log.debug("could not pre-warm %s: %s", voice, exc)

        thread = threading.Thread(target=load, name="jarvis-voices-warm", daemon=True)
        thread.start()
        return thread

    @staticmethod
    def ready() -> bool:
        """Whether it can be asked now: always, here."""
        return True

    def _speed(self, speed: float | None) -> float:
        return self.cfg.audio.speech_speed if speed is None else speed

    @contextlib.contextmanager
    def _speaking(
        self, stopped: Callable[[], bool]
    ) -> Generator[tuple[Callable[[], None], Callable[[], None]]]:
        """Give what is called before each piece of speech and after it, by whose speech it is."""
        if self.lane != "voice":
            with self._turns.one(stopped) as turn:
                yield turn.next_piece, turn.end
            return

        def between() -> None:
            if stopped():
                raise StoppedError

        with self._turns.first():
            yield between, lambda: None

    def stream(  # ruff: ignore[too-many-parameters] - what to say and how
        self,
        text: str,
        voice: str,
        *,
        fallback: str = "",
        language: str = "",
        speed: float | None = None,
        stopped: Callable[[], bool] = _never,
    ) -> Iterator[tuple[bytes, int]]:
        """Yield `text` spoken piece by piece, each with its sample rate, as it is made.

        A language `voice` cannot speak is spoken by `fallback`, else by the best voice that can
        (`voicefallback`). A voice that cannot be loaded raises what `VoiceBank.get` does, and
        `stopped()` turning true a `StoppedError` before the next piece.
        """
        audio = self.cfg.audio
        target, words = resolve_voice(
            voice,
            text,
            language,
            self.cfg.data_dir,
            fallback=fallback,
            bluetts=audio.bluetts,
            pockettts=audio.pockettts,
        )
        loaded, rate = self._bank.get(self.cfg, target, self._speed(speed), language, self.lane)
        with self._speaking(stopped) as (between, made):
            for piece in loaded.pieces(words, between):
                made()  # whoever takes it slowly keeps nobody else waiting
                yield piece.tobytes(), rate()

    def speak(
        self,
        text: str,
        voice: str,
        *,
        fallback: str = "",
        stopped: Callable[[], bool] | None = None,
    ) -> tuple[bytes, int]:
        """Return `text` spoken and its sample rate; `stream` says what it may raise.

        Raises:
            NothingSpokenError: the voice made no sound for it.
        """
        pieces = list(self.stream(text, voice, fallback=fallback, stopped=stopped or _never))
        pcm = b"".join(piece for piece, _rate in pieces)
        if not pcm:
            raise NothingSpokenError(NOTHING)
        return pcm, pieces[-1][1]

    def read(
        self,
        text: str,
        voice: str,
        *,
        fallback: str = "",
        whole: bool = False,
        stopped: Callable[[], bool] = _never,
    ) -> Iterator[tuple[bytes, int] | int]:
        """Yield `text`, which was written to be read, spoken as `stream` does.

        It is made sayable first (`speakable`), at most `MOST_READ` characters of it. Each sentence
        is spoken for itself, in the voice for its language, and after its sound comes how many
        characters it had; a `whole` text is one. A text of nothing to say gives nothing, unless
        it is `whole`.

        Raises:
            NothingSpokenError: the voice made no sound for one of them.
            StoppedError: `stopped()` turned true.
        """
        for words in [speakable(text)[:MOST_READ]] if whole else _sayable(text):
            if stopped():
                raise StoppedError
            size = 0
            for pcm, rate in self.stream(words, voice, fallback=fallback, stopped=stopped):
                size += len(pcm)
                yield pcm, rate
            if not size:
                raise NothingSpokenError(NOTHING)
            yield len(words)

    def _kokoro(self, voice: str) -> Kokoro:
        from jarvis_host.kokoro import Kokoro

        loaded, _rate = self._bank.get(self.cfg, voice, 1.0, lane=self.lane)
        if not isinstance(loaded, Kokoro):
            msg = f"{voice} is not a Kokoro voice"
            raise ValueError(msg)  # ruff: ignore[type-check-without-type-error] - a setting's value
        return loaded

    def timed(
        self, voice: str, text: str, speed: float, stopped: Callable[[], bool] = _never
    ) -> list[Timed]:
        """Return `text` in a Kokoro voice with how long each of its sounds lasts."""
        kokoro = self._kokoro(voice)
        with self._speaking(stopped) as (between, _made):
            return kokoro.timed(text, speed=speed, between=between)

    def symbols(self, voice: str, text: str) -> tuple[str, ...]:
        """Return the phoneme symbols a Kokoro voice says `text` with."""
        return self._kokoro(voice).symbols(text)

    @staticmethod
    def sounds(names: Sequence[str]) -> Iterator[str]:
        """Yield how each of `names` sounds, as phonemes, so that names are told apart by ear."""
        for name in names:
            yield espeak.sounds(name)[: wire.SOUND_CHARS]

    # --- hearing --------------------------------------------------------------------------------

    def clean(self, pcm: bytes) -> bytes:
        """Return a recording with its noise turned down, as it was without the model for it."""
        clean = cleaner(self.cfg.data_dir)
        return pcm if clean is None else clean(samples_of(pcm)).astype("<i2").tobytes()

    def hear(self, pcm: bytes) -> str:
        """Return the words of a recording, after the one before it (`hear_all`)."""
        return self.hear_all(samples_of(pcm))

    def hear_all(self, samples: NDArray[np.int16], stopped: Callable[[], bool] = _never) -> str:
        """Transcribe a recording, after the one before it, unless it is `stopped` first.

        Raises:
            HearingError: it could not be transcribed.
        """
        with self._heard_next(stopped):
            if self._transcribe is None:
                self._transcribe = _transcriber(self.cfg)
            try:
                return self._transcribe(samples).strip()
            except AudioError as exc:
                log.warning("a web recording could not be transcribed: %s", exc)
                raise HearingError from exc

    @contextlib.contextmanager
    def _heard_next(self, stopped: Callable[[], bool]) -> Generator[None]:
        """Hold the one place to transcribe.

        Raises:
            StoppedError: `stopped()` turned true first.
        """
        while not self._hearing.acquire(timeout=POLL_S):
            if stopped():
                raise StoppedError
        try:
            if stopped():
                raise StoppedError
            yield
        finally:
            self._hearing.release()

    def hear_video(self, pcm: bytes, timeout_s: float) -> str:
        """Return the words of a piece of a video's sound, in any language.

        Raises:
            HearingError: it could not be transcribed.
        """
        if self._video is None:
            self._video = watch.transcriber(self.cfg.audio)
        try:
            return self._video(pcm, timeout_s)
        except AudioError as exc:
            raise HearingError(str(exc)) from exc

    def live(self, samples: NDArray[np.int16]) -> str | None:
        """Transcribe speech still being said on the speech server, or None when it can't be now.

        It never waits: whole recordings go first, and the next pass hears this sound again.
        """
        if not self._hearing.acquire(blocking=False):
            return None
        try:
            if self._live_words is None:
                self._live_words = _live_words(self.cfg)
            return self._live_words(samples)
        finally:
            self._hearing.release()

    @contextlib.contextmanager
    def dictation(
        self, *, request: bool, stopped: Callable[[], bool] | None = None
    ) -> Generator[LiveListening]:
        """Listen while something is said; a `request` ends by itself after a pause.

        Once `stopped()` is true, nothing of it is transcribed that still waits for its turn: then
        `finish` raises a `StoppedError`.

        Raises:
            HearingError: the speech detection model can't be loaded.
        """
        audio = self.cfg.audio
        try:
            vad = self._vad() if self._vad is not None else _vad(self.cfg)
        except UNLOADABLE as exc:
            log.warning("speech detection can't be loaded: %s", type(exc).__name__)
            raise HearingError from exc
        clean = cleaner(self.cfg.data_dir) if audio.clean_speech else None
        dictation = Dictation(_EarsOf(self, stopped or _never), vad, audio.vad_threshold, clean)
        yield LiveListening(dictation, audio, request=request)

    @contextlib.contextmanager
    def wake(self) -> Generator[Ear]:
        """Listen for the wake words with a detector of this caller's own, as `detector` says."""
        yield Ear(self.detector())

    def detector(self) -> WakeWord:
        """Load a wake word detector.

        Raises:
            HearingError: no wake word model is there, or none could be loaded.
        """
        audio = self.cfg.audio
        files = [file for file in wake_files(self.cfg) if file.is_file()]
        if not files:
            msg = "no wake word models installed on the host"
            raise HearingError(msg)
        try:
            detector = WakeWord(files, audio.wake_threshold, audio.wake_thresholds)
        except UNLOADABLE as exc:
            log.warning("server-side wake word models could not be loaded: %s", type(exc).__name__)
            raise HearingError from exc
        detector.note_detections()
        return detector

    def hearing(self) -> State:
        """Whether speech becomes text now: by the speech server when one is set, else here."""
        if self.cfg.audio.speech_server:
            hears = SpeechServer(self.cfg.audio.speech_server).answers()
        else:
            hears = self._transcribe is not None or shutil.which("voxtype") is not None
        return "available" if hears else "unavailable"


def _transcriber(cfg: Config) -> Callable[[NDArray[np.int16]], str]:
    from jarvis_host.cli.run import transcribers  # ruff: ignore[import-outside-top-level] - `cli.run` uses this package

    _, plain = transcribers(
        cfg, lambda: "", VOXTYPE_SETTINGS, removal=lambda used: cleaner(used.data_dir)
    )
    return plain


def _live_words(cfg: Config) -> Callable[[NDArray[np.int16]], str | None]:
    """Return what hears speech while it is said: the speech server alone, None without it."""
    from jarvis_host.cli.run import on_server  # ruff: ignore[import-outside-top-level] - as above

    hear = on_server(cfg.audio, passing=True)
    if hear is None:
        return lambda _samples: None

    def words(samples: NDArray[np.int16]) -> str | None:
        try:
            text = hear(samples, "")
        except SpeechServerError:
            return None
        return None if foreign_language(text, cfg.audio.transcribe_languages) else text

    return words


def _vad(cfg: Config) -> VadModel:
    path = cfg.data_dir / VAD_MODEL
    if not path.is_file():
        raise FileNotFoundError
    return Vad(path)
