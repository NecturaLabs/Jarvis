"""Spoken requests and spoken replies for web profiles, each kept with its chat's transcript.

A spoken request arrives as a 16 kHz mono WAV the page records. It is checked, written again
from its samples, and transcribed as the voice's requests are
(`jarvis_host.cli.run.transcribers`: the
owner's speech server when one is set, else Voxtype on Jarvis's own config file). Until its
request is sent it waits in the profile's `speech/pending/`, then moves to `speech/<session>/`, next
to the chat's transcript, which names it. A reply is spoken in the profile's own voice sentence by
sentence while its text streams, whether or not the page plays it then (`StreamSpeaker`), and kept
in the same folder, so playing it later reads the kept file. A reply played after the voice changed
is spoken again from the text saved in the chat (never from text the browser sends) and kept too.

Each kind runs one at a time: Voxtype's model and Kokoro are loaded per run and per voice, and
the PC runs the owner's own Jarvis and games beside them.
"""

import base64
import contextlib
import functools
import hashlib
import io
import logging
import operator
import os
import queue
import re
import shutil
import stat
import threading
import time
import wave
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

import numpy as np

from jarvis import config
from jarvis.transcript import SESSION_ID, Transcript
from jarvis_host import models, voices
from jarvis_host.webchat.chat import state_folder, transcript_folder
from jarvis_host.webchat.coldstore import opus_from_wav, restore_recording
from jarvis_host.webchat.dictation import Dictation
from jarvis_host.webchat.profile import settings_path

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator
    from pathlib import Path

    from numpy.typing import NDArray

    from jarvis_host.audio.wake import WakeWord
    from jarvis_host.bluetts import BlueTTS
    from jarvis_host.kokoro import Kokoro
    from jarvis_host.pockettts import PocketTTS
    from jarvis_host.voice.parts import VadModel

log = logging.getLogger(__name__)

RATE = 16_000  # what Voxtype reads and the page records
MAX_HEARD_S = 300
MAX_AUDIO_BYTES = 44 + MAX_HEARD_S * RATE * 2
MIN_HEARD_S = 0.3
MAX_SPOKEN_CHARS = 4000
PENDING = "pending"
PENDING_AGE_S = 86_400
MAX_PENDING_CLIPS = 16
MAX_DICTATIONS = 8  # at once, over all profiles
MAX_WAKE_SESSIONS = 16  # active server-side wake-listen sockets over all profiles
MAX_REPLY_BYTES = 64 * 1024 * 1024  # a kept spoken reply larger than this is not ours
VAD_SETTINGS: dict[str, float] = {
    "thresh": 0.25,
    "neg_thresh": 0.125,
    "pre_roll_s": 0.8,
    "hangover_s": 1.0,
}
MAX_CACHED_VOICES = 8  # style wrappers per engine; ONNX sessions are already shared process-wide
# How long playing a reply waits for the same chat's reply still being spoken as it streamed: a
# reply of `MAX_SPOKEN_CHARS` takes well under this on the CPU; past it, the reply is spoken anew.
STREAM_WAIT_S = 180.0
_CLIP = re.compile(r"[0-9a-f]{32}")
WAV = "audio/wav"
OPUS = "audio/ogg; codecs=opus"
AUDIO_FORMATS = ("wav", "opus")  # what a page may ask its reply speech in, WAV when it names none


class SpeechError(Exception):
    """A recording could not be read or turned into words, or a reply could not be spoken."""


class SpeechBusyError(Exception):
    """This profile already has a transcription or speech request in flight."""


def audio_format(value: object) -> str | None:
    """Return the speech format a request's `audio` field asks for, or None for one not known."""
    return value if isinstance(value, str) and value in AUDIO_FORMATS else None


def audio_event(seq: int, wav: bytes, *, opus: bool, whole: bool = False) -> dict[str, object]:
    """Return a page's `audio` event for spoken audio, as Ogg Opus when the page plays that.

    Opus is about a twentieth of the WAV. Without FFmpeg, or when it fails, the WAV goes as it is.
    `whole` marks a kept recording sent as one piece.
    """
    encoded = opus_from_wav(wav) if opus else None
    data = base64.b64encode(wav if encoded is None else encoded).decode("ascii")
    return {"seq": seq, "mime": WAV if encoded is None else OPUS, "data": data} | (
        {"whole": True} if whole else {}
    )


def speech_folder(root: Path) -> Path:
    """Return where a web profile's recordings are kept, one folder per transcript session."""
    return state_folder(root) / "speech"


def read_wav(data: bytes) -> NDArray[np.int16]:
    """Return the samples of a page recording: 16 kHz, mono, 16-bit, 0.3 seconds to 5 minutes.

    Raises:
        ValueError: the data is not such a recording.
    """
    if len(data) > MAX_AUDIO_BYTES:
        raise ValueError
    try:
        with wave.open(io.BytesIO(data), "rb") as wav:
            shape = (wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getcomptype())
            frames = wav.readframes(MAX_HEARD_S * RATE + 1)
    except (EOFError, wave.Error) as exc:
        raise ValueError from exc
    samples = np.frombuffer(frames, dtype="<i2").astype(np.int16)
    if (
        shape != (1, 2, RATE, "NONE")
        or not MIN_HEARD_S * RATE <= len(samples) <= MAX_HEARD_S * RATE
    ):
        raise ValueError
    return samples


def wav_bytes(samples: NDArray[np.int16], rate: int) -> bytes:
    """Return mono 16-bit samples as a WAV file."""
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(samples.astype("<i2").tobytes())
    return out.getvalue()


def _voxtype(cfg: config.Config) -> Callable[[NDArray[np.int16]], str]:
    from jarvis_host.cli.run import transcribers  # ruff: ignore[import-outside-top-level] - loads the audio stack only when speech is used

    _, plain = transcribers(cfg, lambda: "", "voxtype-web.toml")
    return plain


def _live_words(cfg: config.Config) -> Callable[[NDArray[np.int16]], str | None]:
    """Return what hears speech while it is said: the speech server alone, None without it."""
    from jarvis_host.audio import foreign_language  # ruff: ignore[import-outside-top-level] - the audio stack, loaded only when speech is used
    from jarvis_host.audio.speechserver import SpeechServerError  # ruff: ignore[import-outside-top-level] - as above
    from jarvis_host.cli.run import on_server  # ruff: ignore[import-outside-top-level] - as above

    hear = on_server(cfg.audio)
    if hear is None:
        return lambda _samples: None

    def words(samples: NDArray[np.int16]) -> str | None:
        try:
            text = hear(samples, "")
        except SpeechServerError:
            return None
        return None if foreign_language(text, cfg.audio.transcribe_languages) else text

    return words


@functools.cache
def _cleaner(data_dir: Path) -> Callable[[NDArray[np.int16]], NDArray[np.int16]] | None:
    from jarvis_host.audio.clean import for_hearing  # ruff: ignore[import-outside-top-level] - the audio stack, loaded only when speech is used

    return for_hearing(data_dir)


@dataclass(slots=True)  # ruff: ignore[too-many-public-methods] - shared HTTP and socket speech interface
class Speech:
    """Turn recordings into words and replies into speech, keeping both per profile."""

    cfg: config.Config
    transcribe: Callable[[NDArray[np.int16]], str] | None = None
    speaker: Callable[[str, str], bytes] | None = None  # (voice setting, text) to WAV; tests
    live_words: Callable[[NDArray[np.int16]], str | None] | None = None
    vad: Callable[[], VadModel] | None = None  # tests
    wake_factory: Callable[[], WakeWord] | None = None  # tests
    _hearing: threading.Lock = field(default_factory=threading.Lock)
    _speaking: threading.Lock = field(default_factory=threading.Lock)
    _guard: threading.Lock = field(default_factory=threading.Lock)
    _hearing_profiles: set[str] = field(default_factory=set[str])
    _speaking_profiles: set[str] = field(default_factory=set[str])
    _listening_profiles: set[str] = field(default_factory=set[str])
    _wake_profiles: set[str] = field(default_factory=set[str])
    _vad_bytes: tuple[bytes, str] | None = field(default=None, init=False)
    _voices: dict[str, Kokoro] = field(default_factory=dict[str, "Kokoro"])
    _blue_voices: dict[str, BlueTTS] = field(default_factory=dict[str, "BlueTTS"])
    _pocket_voices: dict[str, PocketTTS] = field(default_factory=dict[str, "PocketTTS"])
    _previews: dict[str, bytes] = field(default_factory=dict[str, bytes])
    _streams: dict[tuple[str, str], int] = field(default_factory=dict[tuple[str, str], int])
    _streams_done: threading.Condition = field(default_factory=threading.Condition)
    _live: dict[tuple[str, str], StreamSpeaker] = field(
        default_factory=dict[tuple[str, str], "StreamSpeaker"]
    )

    def wake_model_paths(self) -> list[Path]:
        """Return existing private wake `.onnx` paths on the host (never served to clients)."""
        folder = self.cfg.data_dir / "wake"
        found: list[Path] = []
        for word in self.cfg.audio.wake_words:
            candidate = folder / f"{word}.onnx"
            if candidate.is_file():
                found.append(candidate)
        return found

    def wake_available(self) -> bool:
        """Whether server-side wake detection can run here (private wake models + Silero VAD)."""
        return self.wake_factory is not None or bool(self.wake_model_paths())

    def wake_info(self) -> dict[str, object]:
        """Return public wake availability metadata (never weights, paths, or hashes)."""
        phrases = [path.stem.replace("_", " ") for path in self.wake_model_paths()]
        if not phrases and self.wake_factory is not None:
            phrases = ["hey jarvis"]
        return {
            "available": self.wake_available(),
            "phrases": phrases,
            "vad": dict(VAD_SETTINGS),
        }

    def vad_model_bytes(self) -> tuple[bytes, str] | None:
        """Return the public MIT Silero VAD ONNX bytes and pinned sha256, or None if missing."""
        if self._vad_bytes is not None:
            return self._vad_bytes
        known = next((m for m in models.KNOWN_MODELS if m.role == "vad"), None)
        if known is None or not known.file:
            return None
        path = self.cfg.data_dir / known.file
        if not path.is_file():
            return None
        try:
            raw = path.read_bytes()
        except OSError:
            return None
        digest = hashlib.sha256(raw).hexdigest()
        if digest != known.sha256:
            log.warning(
                "Silero VAD model at %s failed sha256 verification; refusing to serve", path
            )
            return None
        self._vad_bytes = (raw, digest)
        return self._vad_bytes

    def open_wake_detector(self) -> WakeWord:
        """Instantiate one per-connection server-side wake detector over the private wake models.

        Raises:
            SpeechError: no wake models are available or none could be loaded.
        """
        if self.wake_factory is not None:
            return self.wake_factory()
        model_paths = self.wake_model_paths()
        if not model_paths:
            msg = "no wake word models installed on the host"
            raise SpeechError(msg)
        from jarvis_host.audio.wake import WakeWord  # ruff: ignore[import-outside-top-level] - loads ONNX Runtime

        try:
            detector = WakeWord(
                model_paths,
                self.cfg.audio.wake_threshold,
                self.cfg.audio.wake_thresholds,
            )
            detector.note_detections()
        except (OSError, ValueError, RuntimeError) as exc:
            log.warning("server-side wake word models could not be loaded: %s", type(exc).__name__)
            raise SpeechError from exc
        return detector

    @contextlib.contextmanager
    def wake_session(self, root: Path) -> Generator[WakeWord]:
        """Claim a profile's single active server-side wake-listen session.

        Raises:
            SpeechBusyError: The server has reached its wake session limit.
        """
        with self._claim(self._wake_profiles, root.name):
            if len(self._wake_profiles) > MAX_WAKE_SESSIONS:
                raise SpeechBusyError
            yield self.open_wake_detector()

    def stream_began(self, root: Path, session: str, speaker: StreamSpeaker | None = None) -> None:
        """Note a reply of this chat being spoken as it streams, until `stream_ended`."""
        key = (str(root), session)
        with self._streams_done:
            self._streams[key] = self._streams.get(key, 0) + 1
            if speaker is not None:
                self._live[key] = speaker

    def stream_ended(self, root: Path, session: str, speaker: StreamSpeaker | None = None) -> None:
        """Note that a reply `stream_began` for is kept, failed or was stopped."""
        key = (str(root), session)
        with self._streams_done:
            left = self._streams.get(key, 0) - 1
            if left > 0:
                self._streams[key] = left
            else:
                self._streams.pop(key, None)
            if speaker is not None and self._live.get(key) is speaker:
                del self._live[key]
            self._streams_done.notify_all()

    def _live_speaker(self, root: Path, session: str, text: str) -> StreamSpeaker | None:
        """Return the chat's reply still being spoken as it streamed, when it is this one."""
        with self._streams_done:
            speaker = self._live.get((str(root), session))
        return speaker if speaker is not None and speaker.text == text else None

    def _await_streams(self, root: Path, session: str) -> None:
        key = (str(root), session)
        with self._streams_done:
            self._streams_done.wait_for(lambda: key not in self._streams, timeout=STREAM_WAIT_S)

    @contextlib.contextmanager
    def _claim(self, active: set[str], profile: str) -> Generator[None]:
        with self._guard:
            if profile in active:
                raise SpeechBusyError
            active.add(profile)
        try:
            yield
        finally:
            with self._guard:
                active.discard(profile)

    def hear(self, root: Path, data: bytes) -> tuple[str, str]:
        """Transcribe a recording and keep it until its request is sent; return words and clip.

        A recording that is not a short 16 kHz mono WAV raises `read_wav`'s ValueError, one that
        can't be transcribed `hear_all`'s SpeechError, and a second one of the same profile
        `SpeechBusyError`.
        """
        samples = read_wav(data)
        with self._claim(self._hearing_profiles, root.name):
            words = self.hear_all(samples)
            return words, self.keep_pending(root, samples, words)

    def hear_all(self, samples: NDArray[np.int16]) -> str:
        """Transcribe a recording, after the one before it.

        Raises:
            SpeechError: it could not be transcribed.
        """
        from jarvis_host.audio import AudioError  # ruff: ignore[import-outside-top-level] - the audio stack, loaded only when speech is used

        with self._hearing:
            if self.transcribe is None:
                self.transcribe = _voxtype(self.cfg)
            try:
                return self.transcribe(samples).strip()
            except AudioError as exc:
                log.warning("a web recording could not be transcribed: %s", exc)
                raise SpeechError from exc

    def live(self, samples: NDArray[np.int16]) -> str | None:
        """Transcribe speech still being said on the speech server, or None when it can't be now.

        It never waits: whole recordings go first, and the next pass hears this sound again.
        """
        if not self._hearing.acquire(blocking=False):
            return None
        try:
            if self.live_words is None:
                self.live_words = _live_words(self.cfg)
            return self.live_words(samples)
        finally:
            self._hearing.release()

    @contextlib.contextmanager
    def dictation(self, root: Path) -> Generator[Dictation]:
        """Give a profile its one dictation, for as long as the block lasts.

        Raises:
            SpeechBusyError: the profile has one already, or `MAX_DICTATIONS` others do.
            SpeechError: the speech detection model can't be loaded.
        """
        with self._claim(self._listening_profiles, root.name):
            if len(self._listening_profiles) > MAX_DICTATIONS:
                raise SpeechBusyError
            try:
                vad = self.vad() if self.vad is not None else _vad(self.cfg)
            except (OSError, RuntimeError, ValueError) as exc:
                log.warning("speech detection can't be loaded: %s", type(exc).__name__)
                raise SpeechError from exc
            clean = _cleaner(self.cfg.data_dir) if self.cfg.audio.clean_speech else None
            yield Dictation(self, vad, self.cfg.audio.vad_threshold, clean)

    @staticmethod
    def keep_pending(root: Path, samples: NDArray[np.int16], words: str) -> str:
        """Keep a recording and its words until its request is sent; return its clip."""
        clip = uuid4().hex
        pending = _speech_dir(root, PENDING)
        try:
            _expire(pending)
            _write_new(pending, f"{clip}.wav", wav_bytes(samples, RATE))
            _write_new(pending, f"{clip}.txt", words.encode())
            _trim_pending(pending)
        finally:
            os.close(pending)
        return clip

    @staticmethod
    def keep_heard(root: Path, session: str, clip: str) -> None:
        """Move a sent request's recording beside its transcript and name it there."""
        if not _CLIP.fullmatch(clip) or not SESSION_ID.fullmatch(session):
            return
        name = f"{_stamp()}-request.wav"
        try:
            words = _move_heard(root, session, clip, name)
        except OSError, UnicodeDecodeError:
            return
        _record(root, session, speech_folder(root) / session / name, "request", words)

    def _reply_cache_name(self, root: Path, text: str) -> tuple[str, str, str]:
        setting, fallback = _profile_voices(root, self.cfg)
        digest = hashlib.sha256(f"{setting}\0{fallback}\0{text}".encode()).hexdigest()[:16]
        return setting, fallback, f"reply-{digest}.wav"

    def say(self, root: Path, session: str, text: str) -> bytes:
        """Return a saved reply spoken in the profile's voice, keeping it in the chat's folder.

        A reply is spoken once per voice: playing it again sends the kept recording, named by
        its voice and text, so a reply played after the voice changed is spoken anew. One not kept
        yet while a reply of this chat is still being spoken as it streamed waits for that first.

        Raises:
            SpeechError: the voice could not be loaded or said nothing.
        """
        setting, fallback, name = self._reply_cache_name(root, text)
        keep = SESSION_ID.fullmatch(session) is not None
        if keep:
            with contextlib.suppress(OSError):
                return _read_kept(root, session, name)
            self._await_streams(root, session)
            with contextlib.suppress(OSError):
                return _read_kept(root, session, name)
        with self._claim(self._speaking_profiles, root.name):
            if keep:
                with contextlib.suppress(OSError):
                    return _read_kept(root, session, name)
            with self._speaking:
                try:
                    data = self._synthesize(setting, text, fallback=fallback)
                except (OSError, ValueError, RuntimeError) as exc:
                    log.warning("a web reply could not be spoken: %s", exc)
                    raise SpeechError from exc
            if keep:
                self._store_kept(root, session, name, data)
            return data

    def kept_reply(self, root: Path, session: str, text: str) -> bytes | None:
        """Return a saved reply's kept recording in the profile's voice, or None."""
        if SESSION_ID.fullmatch(session) is None:
            return None
        try:
            return _read_kept(root, session, self._reply_cache_name(root, text)[2])
        except OSError:
            return None

    def reply_audio(
        self, root: Path, session: str, text: str, *, opus: bool
    ) -> Iterator[dict[str, object]]:
        """Yield a saved reply's speech as the page's `audio` events, Ogg Opus with `opus`.

        The page starts playing at the first, so a reply still being spoken plays at once. A kept
        recording is one `whole` event, which the page plays in a media element (a phone keeps that
        playing with its screen locked); any other reply comes piece by piece (`say_pieces`).
        """
        if (kept := self.kept_reply(root, session, text)) is not None:
            yield audio_event(0, kept, opus=opus, whole=True)
            return
        for seq, piece in enumerate(self.say_pieces(root, session, text)):
            yield audio_event(seq, piece, opus=opus)

    def say_pieces(self, root: Path, session: str, text: str) -> Iterator[bytes]:
        """Yield a saved reply spoken in the profile's voice, piece by piece, as soon as each is.

        A kept recording is one piece. A reply still being spoken as it streamed gives the
        pieces spoken so far at once, then each one as it is spoken: speaking runs many times
        faster than playing, so playback never waits after the first. Any other reply is spoken
        sentence by sentence, each sent as it is ready, and kept once whole; that raises
        `SpeechBusyError` while the profile already speaks one, and `SpeechError` when the
        voice could not be loaded or said nothing.
        """
        name = self._reply_cache_name(root, text)[2]
        keep = SESSION_ID.fullmatch(session) is not None
        if keep:
            with contextlib.suppress(OSError):
                yield _read_kept(root, session, name)
                return
            if (live := self._live_speaker(root, session, text)) is not None:
                given = 0
                for piece in live.pieces():
                    given += 1
                    yield piece
                if given:
                    return
        yield from self._speak_anew(root, session, text, name if keep else "")

    def _speak_anew(self, root: Path, session: str, text: str, name: str) -> Iterator[bytes]:
        """Speak `text` sentence by sentence, yielding each, and keep it as `name` when given."""
        with self._claim(self._speaking_profiles, root.name):
            if name:
                with contextlib.suppress(OSError):
                    yield _read_kept(root, session, name)
                    return
            from jarvis.sentences import split_sentences  # ruff: ignore[import-outside-top-level]
            from jarvis_host.voice.speakable import speakable  # ruff: ignore[import-outside-top-level]

            parts: list[NDArray[np.int16]] = []
            rates: set[int] = set()
            room = MAX_SPOKEN_CHARS
            for sentence in split_sentences(text):
                piece = speakable(sentence)[:room].strip()
                if not piece:
                    continue
                room -= len(piece)
                wav, pcm, rate = self.say_piece(root, piece)
                if pcm is not None and rate > 0:
                    parts.append(pcm)
                rates.add(rate if pcm is not None else 0)
                yield wav
                if room <= 0:
                    break
            if name and parts and len(rates) == 1 and (rate := rates.pop()) > 0:
                self._store_kept(root, session, name, wav_bytes(_joined(parts, rate), rate))

    def say_piece(self, root: Path, text: str) -> tuple[bytes, NDArray[np.int16] | None, int]:
        """Speak one streaming sentence or clause in the profile's voice.

        Returns `(wav_bytes, pcm_samples_or_none, sample_rate)`. Acquires the synthesis lock per
        piece so concurrent profiles do not block each other for an entire reply.

        Raises:
            SpeechError: the voice could not be loaded or said nothing.
        """
        setting, fallback = _profile_voices(root, self.cfg)
        with self._speaking:
            try:
                return self._speak_piece(setting, text, fallback)
            except (OSError, ValueError, RuntimeError) as exc:
                log.warning("a streamed web reply piece could not be spoken: %s", exc)
                raise SpeechError from exc

    def _speak_piece(
        self, setting: str, text: str, fallback: str
    ) -> tuple[bytes, NDArray[np.int16] | None, int]:
        if self.speaker is not None:
            data = self.speaker(setting, text)
            if not data:
                msg = "nothing was spoken"
                raise ValueError(msg)
            return data, None, 0
        pcm, rate = self._synthesize_pcm(setting, text, fallback=fallback)
        return wav_bytes(pcm, rate), pcm, rate

    def keep_reply(self, root: Path, session: str, text: str, data: bytes) -> None:
        """Keep a streamed reply's combined WAV under the same key `say` checks."""
        if not data or SESSION_ID.fullmatch(session) is None:
            return
        _setting, _fallback, name = self._reply_cache_name(root, text)
        self._store_kept(root, session, name, data)

    @staticmethod
    def _store_kept(root: Path, session: str, name: str, data: bytes) -> None:
        try:
            _write_kept(root, session, name, data)
        except OSError:
            log.warning("a spoken web reply could not be kept")
        else:
            _record(root, session, speech_folder(root) / session / name, "reply")

    def warm(self) -> threading.Thread | None:
        """Preload installed TTS ONNX sessions in the background so the first reply has no delay."""
        if self.speaker is not None or not _voice_files(self.cfg):
            return None
        thread = threading.Thread(
            target=self._warm_models, name="jarvis-webchat-tts-warm", daemon=True
        )
        thread.start()
        return thread

    def _warm_models(self) -> None:
        candidates: list[str] = []
        for setting in (self.cfg.audio.synth_voice, self.cfg.audio.fallback_voice):
            chosen = (
                voices.find(
                    setting, bluetts=self.cfg.audio.bluetts, pockettts=self.cfg.audio.pockettts
                )
                if setting
                else None
            )
            if chosen is not None and chosen.prefix in _WEB_PREFIXES:
                candidates.append(chosen.setting)
        if not any(c.startswith(voices.KOKORO) for c in candidates):
            candidates.append("kokoro:af_heart")
        if not any(c.startswith(voices.BLUETTS) for c in candidates) and voices.BLUETTS_VOICES:
            candidates.append(voices.BLUETTS_VOICES[0].setting)
        for setting in candidates:
            with self._speaking:
                try:
                    self._warm_one(setting)
                except (OSError, ValueError, RuntimeError) as exc:
                    log.debug("could not pre-warm %s: %s", setting, exc)

    def _warm_one(self, setting: str) -> None:
        if setting.startswith(voices.KOKORO) and (self.cfg.data_dir / "voices" / "kokoro").is_dir():
            self._kokoro(setting)
        elif (
            setting.startswith(voices.BLUETTS)
            and (self.cfg.data_dir / "voices" / "bluetts").is_dir()
        ):
            self._bluetts(setting)
        elif (
            setting.startswith(voices.POCKETTTS)
            and (self.cfg.data_dir / "voices" / "pockettts").is_dir()
        ):
            self._pockettts(setting)

    def preview_voice(self, setting: str) -> bytes:
        """Synthesize a short WAV preview for an owner-configured custom voice, cached in memory.

        Raises:
            SpeechError: The voice is not a custom voice or could not be synthesized.
        """
        chosen = voices.find(
            setting, bluetts=self.cfg.audio.bluetts, pockettts=self.cfg.audio.pockettts
        )
        if (
            chosen is None
            or chosen.prefix not in {voices.BLUETTS, voices.POCKETTTS}
            or chosen.grade != "custom"
        ):
            msg = "voice could not be previewed"
            raise SpeechError(msg)
        sample = "Good morning. All systems are operational and ready for your command."
        with self._speaking:
            if (cached := self._previews.get(chosen.setting)) is not None:
                return cached
            try:
                wav = self._synthesize(chosen.setting, sample)
            except (OSError, ValueError, RuntimeError) as exc:
                msg = "voice preview failed"
                raise SpeechError(msg) from exc
            if len(self._previews) >= MAX_CACHED_VOICES:
                self._previews.clear()
            self._previews[chosen.setting] = wav
            return wav

    def _synthesize(self, setting: str, text: str, *, fallback: str = "") -> bytes:
        if self.speaker is not None:
            return self.speaker(setting, text)
        pcm, rate = self._synthesize_pcm(setting, text, fallback=fallback)
        return wav_bytes(pcm, rate)

    def _synthesize_pcm(
        self, setting: str, text: str, *, fallback: str = ""
    ) -> tuple[NDArray[np.int16], int]:
        from jarvis_host.voice.speakable import speakable  # ruff: ignore[import-outside-top-level] - the speech stack, loaded only when speech is used
        from jarvis_host.voicefallback import resolve_voice  # ruff: ignore[import-outside-top-level] - only when speech is used

        target, words = resolve_voice(
            setting,
            speakable(text)[:MAX_SPOKEN_CHARS],
            "",
            self.cfg.data_dir,
            fallback=fallback,
            bluetts=self.cfg.audio.bluetts,
            pockettts=self.cfg.audio.pockettts,
        )
        if target.startswith(voices.BLUETTS):
            from jarvis_host.bluetts import SAMPLE_RATE as BLUETTS_RATE

            pcm = self._bluetts(target).synthesize(words)
            if not len(pcm):
                msg = "nothing was spoken"
                raise ValueError(msg)
            return pcm, BLUETTS_RATE
        if target.startswith(voices.POCKETTTS):
            from jarvis_host.pockettts import SAMPLE_RATE as POCKETTTS_RATE

            pcm = self._pockettts(target).synthesize(words)
            if not len(pcm):
                msg = "nothing was spoken"
                raise ValueError(msg)
            return pcm, POCKETTTS_RATE
        from jarvis_host.kokoro import SAMPLE_RATE as KOKORO_RATE

        pcm = self._kokoro(target).synthesize(words)
        if not len(pcm):
            msg = "nothing was spoken"
            raise ValueError(msg)
        return pcm, KOKORO_RATE

    def _pockettts(self, setting: str) -> PocketTTS:
        if (loaded := self._pocket_voices.get(setting)) is not None:
            return loaded
        from jarvis_host.pockettts import PocketTTS

        chosen = voices.find(setting, pockettts=self.cfg.audio.pockettts)
        if chosen is None or chosen.prefix != voices.POCKETTTS:
            msg = "not a Pocket TTS voice"
            raise ValueError(msg)
        custom = self.cfg.audio.pockettts.voices.get(chosen.id)
        if custom is None:
            msg = "unknown Pocket TTS voice"
            raise ValueError(msg)
        pocket = PocketTTS(
            self.cfg.data_dir / "voices" / "pockettts",
            custom.file,
            speed=self.cfg.audio.speech_speed,
            gain_db=custom.gain_db,
            temperature=custom.temperature,
            lsd_steps=custom.lsd_steps,
            precision=custom.precision or None,
        )
        if len(self._pocket_voices) >= MAX_CACHED_VOICES:
            self._pocket_voices.clear()
        self._pocket_voices[setting] = pocket
        return pocket

    def _bluetts(self, setting: str) -> BlueTTS:
        if (loaded := self._blue_voices.get(setting)) is not None:
            return loaded
        from jarvis_host.bluetts import BlueTTS

        chosen = voices.find(setting, bluetts=self.cfg.audio.bluetts)
        if chosen is None or chosen.prefix != voices.BLUETTS:
            msg = "not a BlueTTS voice"
            raise ValueError(msg)
        custom = self.cfg.audio.bluetts.voices.get(chosen.id)
        blue = BlueTTS(
            self.cfg.data_dir / "voices" / "bluetts",
            custom.file if custom is not None else chosen.id,
            speed=self.cfg.audio.speech_speed,
            espeak_voice=custom.espeak_voice if custom is not None else "",
            gain_db=custom.gain_db if custom is not None else None,
        )
        if len(self._blue_voices) >= MAX_CACHED_VOICES:
            self._blue_voices.clear()
        self._blue_voices[setting] = blue
        return blue

    def _kokoro(self, setting: str) -> Kokoro:
        if (loaded := self._voices.get(setting)) is not None:
            return loaded
        from jarvis_host.audio.speaker import KOKORO_PREFIX, voice_files  # ruff: ignore[import-outside-top-level] - loads ONNX Runtime
        from jarvis_host.kokoro import Kokoro

        chosen = voices.find(setting)
        if chosen is None or chosen.prefix != voices.KOKORO:
            msg = "not a Kokoro voice"
            raise ValueError(msg)
        model, pack = voice_files(self.cfg.data_dir, KOKORO_PREFIX + chosen.id)
        kokoro = Kokoro(
            model,
            pack,
            chosen.id,
            speed=self.cfg.audio.speech_speed,
            phoneme_map=self.cfg.audio.kokoro_phoneme_map,
        )
        if len(self._voices) >= MAX_CACHED_VOICES:
            self._voices.clear()
        self._voices[setting] = kokoro
        return kokoro

    def can_speak(self) -> bool:
        """Whether a voice is there to speak replies, without loading one."""
        return (
            self.speaker is not None
            or bool(self._voices)
            or bool(self._blue_voices)
            or bool(self._pocket_voices)
            or _voice_files(self.cfg)
        )

    def ready(self) -> dict[str, object]:
        """Say whether each half can run here, without loading or running either."""
        models = _transcribe_labels(self.cfg)
        return {
            "transcribe": self.transcribe is not None
            or bool(self.cfg.audio.speech_server)
            or shutil.which("voxtype") is not None,
            "transcribe_model": models[0],
            "transcribe_fallback": models[1],
            "speak": self.can_speak(),
        }


def _model_name(raw: str) -> str:
    """Return a model's file or name without its folders or file ending."""
    raw = raw.strip()
    if "/" not in raw and "\\" not in raw:
        return raw
    name = raw.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    for suffix in (".gguf", ".bin", ".onnx"):
        if name.lower().endswith(suffix):
            return name[: -len(suffix)]
    return name


def _transcribe_labels(cfg: config.Config) -> tuple[str, str]:
    """Return the speech-to-text model and its fallback, as labels that never expose host paths.

    With a speech server set the model is its own and this PC's is the fallback; otherwise this
    PC's is the model and there is no fallback ("").
    """
    name = _model_name(cfg.audio.transcribe_model or "")
    engine = (cfg.audio.transcribe_engine or "").strip()
    local = f"{name} ({engine})" if engine and name else name
    if not cfg.audio.speech_server:
        return local, ""
    return _model_name(cfg.audio.speech_server_model) or "Speech server", local


def _vad(cfg: config.Config) -> VadModel:
    from jarvis_host.audio import Vad  # ruff: ignore[import-outside-top-level] - the audio stack, loaded only when speech is used
    from jarvis_host.cli.common import VAD_MODEL  # ruff: ignore[import-outside-top-level] - as above

    path = cfg.data_dir / VAD_MODEL
    if not path.is_file():
        raise FileNotFoundError
    return Vad(path)


def _voice_files(cfg: config.Config) -> bool:
    """Say whether a Kokoro, BlueTTS or Pocket TTS model is on disk, without loading it."""
    return (
        (cfg.data_dir / "voices" / "kokoro").is_dir()
        or (cfg.data_dir / "voices" / "bluetts").is_dir()
        or (cfg.data_dir / "voices" / "pockettts").is_dir()
    )


_WEB_PREFIXES = frozenset({voices.KOKORO, voices.BLUETTS, voices.POCKETTTS})


def _profile_voices(root: Path, cfg: config.Config) -> tuple[str, str]:
    try:
        audio = config.load(settings_path(root)).audio
        setting, fb = audio.synth_voice, audio.fallback_voice
    except config.ConfigError:
        setting, fb = "", ""
    bluetts = cfg.audio.bluetts
    pockettts = cfg.audio.pockettts
    chosen = voices.find(setting, bluetts=bluetts, pockettts=pockettts) if setting else None
    if chosen is None or chosen.prefix not in _WEB_PREFIXES:
        chosen = voices.find(cfg.audio.synth_voice, bluetts=bluetts, pockettts=pockettts)
    primary = (
        chosen.setting
        if chosen is not None and chosen.prefix in _WEB_PREFIXES
        else "kokoro:af_heart"
    )
    fb_chosen = (
        voices.find(fb, bluetts=bluetts, pockettts=pockettts)
        if fb
        else voices.find(cfg.audio.fallback_voice, bluetts=bluetts, pockettts=pockettts)
    )
    fallback = (
        fb_chosen.setting if fb_chosen is not None and fb_chosen.prefix in _WEB_PREFIXES else ""
    )
    return primary, fallback


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _speech_dir(root: Path, last: str) -> int:
    """Open (making it) `speech/<last>` below the profile without following any link.

    The profile's sandbox can write its folders, so a link there must not lead the server
    elsewhere. The caller closes the returned descriptor.
    """
    root.mkdir(
        mode=0o700, parents=True, exist_ok=True
    )  # the mount point: the sandbox can't swap it
    fd = os.open(root, _DIR_FLAGS)
    try:
        for part in (*state_folder(root).relative_to(root).parts, "speech", last):
            with contextlib.suppress(FileExistsError):
                os.mkdir(part, 0o700, dir_fd=fd)
            inner = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = inner
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read_regular(folder: int, name: str, *, limit: int = 1 << 20) -> bytes:
    """Read a regular file in `folder` without following a link; larger than `limit` raises.

    Raises:
        OSError: it is missing, a link, not a regular file, or too large.
    """
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=folder)
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise OSError(name)
        return file.read(limit + 1)


def _move_heard(root: Path, session: str, clip: str, name: str) -> str:
    """Move a pending recording to its session's folder as `name`; return what was heard in it.

    A missing or linked file raises OSError, as `_read_regular` says.
    """
    pending = _speech_dir(root, PENDING)
    try:
        kept = _speech_dir(root, session)
        try:
            words = _read_regular(pending, f"{clip}.txt").decode("utf-8")
            _read_regular(pending, f"{clip}.wav", limit=MAX_AUDIO_BYTES)  # a regular file
            os.rename(f"{clip}.wav", name, src_dir_fd=pending, dst_dir_fd=kept)
            os.unlink(f"{clip}.txt", dir_fd=pending)
        finally:
            os.close(kept)
    finally:
        os.close(pending)
    return words


def _read_kept(root: Path, session: str, name: str) -> bytes:
    """Return a kept spoken reply; none there, or a link, raises OSError (`_read_regular`).

    One compressed since its chat went quiet is restored first (`restore_recording`).
    """
    restore_recording(speech_folder(root) / session / name)
    folder = _speech_dir(root, session)
    try:
        return _read_regular(folder, name, limit=MAX_REPLY_BYTES)
    finally:
        os.close(folder)


def _write_kept(root: Path, session: str, name: str, data: bytes) -> None:
    """Keep a spoken reply in its session's folder, written whole, through no link."""
    folder = _speech_dir(root, session)
    try:
        _write_new(folder, name, data)
    finally:
        os.close(folder)


def _write_new(folder: int, name: str, data: bytes) -> None:
    """Write `name` in `folder` whole (mode 0600), by a new temporary file and a rename."""
    temporary = f".{name}.{uuid4().hex}"
    fd = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
        dir_fd=folder,
    )
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.rename(temporary, name, src_dir_fd=folder, dst_dir_fd=folder)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary, dir_fd=folder)
        raise


def _record(root: Path, session: str, file: Path, kind: str, heard: str = "") -> None:
    """Name a kept recording in the chat's transcript, by its path below the state folder."""
    relative = str(file.relative_to(state_folder(root)))
    Transcript(transcript_folder(root), "web").speech(session, kind, relative, heard)


def _stamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S", time.gmtime())


def _expire(pending: int) -> None:
    """Delete recordings that were transcribed but never sent, a day after.

    `pending` is the open folder; links and other entries that are not files stay untouched.
    """
    cutoff = time.time() - PENDING_AGE_S
    os.lseek(pending, 0, os.SEEK_SET)
    with os.scandir(pending) as entries:
        for entry in entries:
            if not entry.name.endswith((".wav", ".txt")):
                continue
            with contextlib.suppress(OSError):
                if entry.is_file(follow_symlinks=False) and (
                    entry.stat(follow_symlinks=False).st_mtime < cutoff
                ):
                    os.unlink(entry.name, dir_fd=pending)


def _trim_pending(pending: int) -> None:
    """Keep at most `MAX_PENDING_CLIPS` unsent recordings per profile, dropping oldest first."""
    clips: list[tuple[float, str]] = []
    os.lseek(pending, 0, os.SEEK_SET)
    with os.scandir(pending) as entries:
        for entry in entries:
            if not entry.name.endswith(".wav"):
                continue
            with contextlib.suppress(OSError):
                if entry.is_file(follow_symlinks=False):
                    clips.append((entry.stat(follow_symlinks=False).st_mtime, entry.name))
    if len(clips) <= MAX_PENDING_CLIPS:
        return
    clips.sort(key=operator.itemgetter(0))
    for _, wav in clips[: len(clips) - MAX_PENDING_CLIPS]:
        stem = wav[:-4]
        with contextlib.suppress(OSError):
            os.unlink(wav, dir_fd=pending)
        with contextlib.suppress(OSError):
            os.unlink(f"{stem}.txt", dir_fd=pending)


def clip_id(value: object) -> str:
    """Accept only clip ids this service issued.

    Raises:
        TypeError: the clip is not text.
        ValueError: it is not a canonical identifier.
    """
    if not isinstance(value, str):
        raise TypeError
    if UUID(value).hex != value:
        raise ValueError
    return value


_FENCE_LINE = re.compile(r"^[ \t]*(?:```|~~~)", re.MULTILINE)


def _joined(parts: list[NDArray[np.int16]], rate: int) -> NDArray[np.int16]:
    """Join spoken pieces into one recording, with a short pause between them."""
    gap = np.zeros(int(rate * 0.12), dtype=np.int16)
    joined: list[NDArray[np.int16]] = []
    for idx, part in enumerate(parts):
        if idx:
            joined.append(gap)
        joined.append(part)
    return np.concatenate(joined)


def _unclosed_fence_start(text: str) -> int | None:
    """Return the index where an unclosed Markdown code fence begins, or None."""
    matches = list(_FENCE_LINE.finditer(text))
    if len(matches) % 2 == 1:
        return matches[-1].start()
    return None


class StreamSpeaker:
    """Synthesize reply sentences in parallel as text streams in, caching the combined WAV.

    Each sentence goes to `emit` as it is spoken, when the page plays the reply as it comes;
    with no `emit` the reply is only kept, for a later play to read. Playing the chat's reply
    meanwhile waits for it (`Speech.say`) until `finish` or `abort`.
    """

    def __init__(
        self,
        speech: Speech,
        root: Path,
        session: str,
        cancelled: Callable[[], bool],
        emit: Callable[[int, bytes], None] | None,
    ) -> None:
        """Prepare a per-reply streaming TTS worker."""
        super().__init__()
        speech.stream_began(root, session, self)
        self._open = True
        self.text: str | None = None  # the whole reply, once its text is final
        self._wavs: list[tuple[int, bytes]] = []
        self._produced = threading.Condition()
        self._done = False
        self._speech = speech
        self._root = root
        self._session = session
        self._cancelled = cancelled
        self._emit = emit
        self._queue: queue.Queue[tuple[int, str] | None] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._accumulated = ""
        self._cursor = 0
        self._first_sent = False
        self._spoken_chars = 0
        self._seq = 0
        self._answer = 0  # counts the answers the reply's text began again with
        self._pcm_parts: list[tuple[int, NDArray[np.int16]]] = []
        self._rate = 0
        self._uniform_rate = True
        self._failed = False

    def feed(self, full_text: str) -> None:
        """Scan `full_text` for completed clauses/sentences and enqueue them for synthesis.

        Text that does not go on from what was spoken is a new answer (a later step's, or one
        given again for words steered into the request): it is spoken from its start, and what
        of the old one still waits to be spoken is dropped.
        """
        if self._cancelled() or self._failed:
            return
        said = self._accumulated[: self._cursor]
        if said.startswith(full_text):
            return  # a draft cut back within what was spoken says nothing new
        if self._cursor > 0 and not full_text.startswith(said):
            self._answer += 1  # the reply keeps one budget of spoken characters for all its answers
            self._cursor = 0
            self._first_sent = False
            self._pcm_parts.clear()
        if self._spoken_chars >= MAX_SPOKEN_CHARS:
            return
        self._accumulated = full_text
        from jarvis.sentences import first_clause_end, sentence_end  # ruff: ignore[import-outside-top-level]

        fence_at = _unclosed_fence_start(full_text)
        searchable = full_text[:fence_at] if fence_at is not None else full_text
        while not self._cancelled() and self._spoken_chars < MAX_SPOKEN_CHARS:
            if not self._first_sent:
                s_end = sentence_end(searchable, self._cursor)
                c_end = first_clause_end(searchable, self._cursor)
                candidates = [idx for idx in (s_end, c_end) if idx is not None]
                end = min(candidates) if candidates else None
            else:
                end = sentence_end(searchable, self._cursor)
            if end is None:
                break
            piece = searchable[self._cursor : end].strip()
            self._cursor = end
            if piece:
                self._enqueue(piece)

    def finish(self, final_text: str) -> None:
        """Flush any trailing text, wait for synthesis to finish, and cache the full WAV."""
        self.text = final_text
        try:
            self._flush_remaining(final_text)
            if self._thread is not None:
                self._queue.put(None)
                self._thread.join()
            self._cache_combined(final_text)
        finally:
            self.close()

    def finish_later(self, final_text: str) -> threading.Thread:
        """Finish on a thread of its own, so the request and its model turn end at once.

        The page has the whole reply by then, so ending the request no longer stops this.
        """
        self._cancelled = lambda: False
        self.text = final_text
        thread = threading.Thread(
            target=self.finish, args=(final_text,), name="jarvis-webchat-keep-reply", daemon=True
        )
        thread.start()
        return thread

    def close(self) -> None:
        """Let a play of this chat's reply go on: this reply is kept, failed or was stopped."""
        with self._produced:
            self._done = True
            self._produced.notify_all()
        if self._open:
            self._open = False
            self._speech.stream_ended(self._root, self._session, self)

    def pieces(self) -> Iterator[bytes]:
        """Yield the final answer's spoken pieces in order, each as soon as it is spoken."""
        given = 0
        while True:
            with self._produced:
                self._produced.wait_for(
                    lambda given=given: self._done or len(self._spoken()) > given,
                    timeout=STREAM_WAIT_S,
                )
                ready = self._spoken()[given:]
                over = self._done or not ready
            for piece in ready:
                given += 1
                yield piece
            if over:
                return

    def _spoken(self) -> list[bytes]:
        return [wav for answer, wav in self._wavs if answer == self._answer]

    def _flush_remaining(self, final_text: str) -> None:
        if self._cancelled() or self._failed:
            return
        if self._cursor == 0:
            rest = final_text
        elif final_text.startswith(self._accumulated[: self._cursor]):
            rest = final_text[self._cursor :]
        else:
            return
        if not rest.strip():
            return
        from jarvis.sentences import split_sentences  # ruff: ignore[import-outside-top-level]

        for piece in split_sentences(rest):
            if self._cancelled() or self._spoken_chars >= MAX_SPOKEN_CHARS:
                break
            self._enqueue(piece)

    def _cache_combined(self, final_text: str) -> None:
        if self._cancelled() or self._failed or not self._uniform_rate or self._rate <= 0:
            return
        parts = [pcm for answer, pcm in self._pcm_parts if answer == self._answer]
        if not parts:
            return
        self._speech.keep_reply(
            self._root, self._session, final_text, wav_bytes(_joined(parts, self._rate), self._rate)
        )

    def abort(self) -> None:
        """Stop the background TTS thread promptly when a turn errors or is cancelled."""
        if self._thread is not None:
            self._queue.put(None)
            self._thread.join(timeout=2.0)
        self.close()

    def _enqueue(self, piece: str) -> None:
        from jarvis_host.voice.speakable import speakable  # ruff: ignore[import-outside-top-level]

        clean = speakable(piece)
        if not clean:
            return
        room = MAX_SPOKEN_CHARS - self._spoken_chars
        if room <= 0:
            return
        clean = clean[:room].strip()
        if not clean:
            return
        self._spoken_chars += len(clean)
        self._first_sent = True
        if self._thread is None:
            self._thread = threading.Thread(
                target=self._run, name="jarvis-webchat-stream-tts", daemon=True
            )
            self._thread.start()
        self._queue.put((self._answer, clean))

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is None or self._cancelled():
                return
            answer, piece = item
            # A piece of an answer given again since is not spoken.
            if answer == self._answer and not self._say(answer, piece):
                return

    def _say(self, answer: int, piece: str) -> bool:
        """Speak one piece of answer `answer`; False when speaking ends (it failed or stopped)."""
        try:
            wav, pcm, rate = self._speech.say_piece(self._root, piece)
        except SpeechError:
            self._failed = True
            return False
        if self._cancelled():
            return False
        if answer != self._answer:
            return True
        with self._produced:
            self._wavs.append((answer, wav))
            self._produced.notify_all()
        if self._emit is not None:
            try:
                self._emit(self._seq, wav)
            except OSError:  # the page is gone: the reply is still kept for a later play
                self._emit = None
        self._seq += 1
        if pcm is not None and rate > 0:
            if self._rate == 0:
                self._rate = rate
            elif self._rate != rate:
                self._uniform_rate = False
            self._pcm_parts.append((answer, pcm))
        else:
            self._uniform_rate = False
        return True
