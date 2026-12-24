"""Spoken requests and spoken replies for web profiles, each kept with its chat's transcript.

The models are not here: the speech process speaks (`speechproc.client`). A spoken request's
recording waits in the profile's `speech/pending/`, where `jarvis-web` put it, and moves to
`speech/<session>/` when the request is worked on, next to the chat's transcript, which names it. A
reply is spoken in the profile's own voice sentence by sentence while its text streams, whether or
not the page plays it then (`StreamSpeaker`), and kept in the same folder. `jarvis-web` plays it
later from there, and speaks every other reply (`host-rs/web/src/speech/`).
"""

import base64
import contextlib
import hashlib
import io
import logging
import os
import queue
import re
import shutil
import stat
import subprocess
import threading
import time
import wave
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from uuid import uuid4

from jarvis import config, contract, logfiles
from jarvis.transcript import SESSION_ID, Transcript
from jarvis_host import voices
from jarvis_host.speechproc import client
from jarvis_host.speechproc.turns import StoppedError
from jarvis_host.webchat.profile import settings
from jarvis_host.webchat.profilefiles import held, open_folder
from jarvis_host.webchat.runs import state_folder, transcript_folder
from jarvis_host.webchat.weblog import speech_timed

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator
    from pathlib import Path

    from jarvis_host.speechproc.base import Engine

log = logging.getLogger(__name__)

RATE: int = contract.LIMITS["audio"]["rate_hz"]  # what Voxtype reads and the page records
MAX_HEARD_S: int = contract.LIMITS["audio"]["recording_s"]
MAX_AUDIO_BYTES = 44 + MAX_HEARD_S * RATE * 2
MAX_SPOKEN_CHARS: int = contract.LIMITS["speech"]["request_characters"]
PENDING = "pending"
# How long playing a reply waits for the same chat's reply still being spoken as it streamed: a
# reply of `MAX_SPOKEN_CHARS` takes well under this on the CPU; past it, the reply is spoken anew.
STREAM_WAIT_S: float = contract.LIMITS["speech"]["streamed_s"]
_CLIP = re.compile(r"[0-9a-f]{32}")
WAV = "audio/wav"
OPUS = "audio/ogg; codecs=opus"
OPUS_BITRATE = "32k"  # mono speech: near the original to the ear, about 1/12 of 24 kHz WAV
FFMPEG_TIMEOUT_S = 120
_ENCODING = threading.BoundedSemaphore(2)  # a page's speech encoded at once, beside games
_BASE = ("-nostdin", "-hide_banner", "-loglevel", "error", "-threads", "1")
_TO_OPUS = (
    "-map_metadata", "-1", "-ac", "1", "-c:a", "libopus", "-b:a", OPUS_BITRATE,
    "-application", "voip", "-f", "ogg",
)  # fmt: skip
STOP_POLL_S = 0.25  # how often who waits for the voice looks whether it still has to


class SpeechError(Exception):
    """A recording could not be read or turned into words, or a reply could not be spoken."""


def _never() -> bool:
    return False


def opus_from_wav(wav: bytes) -> bytes | None:
    """Return WAV audio as Ogg Opus, as a quiet recording is kept; None if FFmpeg cannot."""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None or not wav:
        return None
    try:
        with _ENCODING:
            done = subprocess.run(
                [ffmpeg, *_BASE, "-f", "wav", "-i", "pipe:0", *_TO_OPUS, "pipe:1"],
                input=wav,
                capture_output=True,
                timeout=FFMPEG_TIMEOUT_S,
                check=False,
            )
    except OSError, subprocess.TimeoutExpired:
        return None
    return done.stdout if done.returncode == 0 and done.stdout else None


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


def wav_bytes(pcm: bytes, rate: int) -> bytes:
    """Return mono 16-bit PCM as a WAV file."""
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(pcm)
    return out.getvalue()


@dataclass(slots=True)
class Speech:
    """Turn recordings into words and replies into speech, keeping both per profile."""

    cfg: config.Config
    speaker: Callable[[str, str], bytes] | None = None  # (voice setting, text) to WAV; tests
    engine: Engine | None = None  # what speaks and hears; made when first needed
    _speaking: threading.Lock = field(default_factory=threading.Lock)
    _guard: threading.Lock = field(default_factory=threading.Lock)
    _streams: dict[tuple[str, str], int] = field(default_factory=dict[tuple[str, str], int])
    _streams_done: threading.Condition = field(default_factory=threading.Condition)
    _live: dict[tuple[str, str], StreamSpeaker] = field(
        default_factory=dict[tuple[str, str], "StreamSpeaker"]
    )

    def _models(self) -> Engine:
        with self._guard:
            if self.engine is None:
                self.engine = client.web_engine(self.cfg)
            return self.engine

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

    def live_pieces(
        self, root: Path, session: str, text: str, stopped: Callable[[], bool]
    ) -> Iterator[bytes]:
        """Yield what is spoken of a reply while it is written; nothing when it is no such one."""
        if (live := self._live_speaker(root, session, text)) is not None:
            yield from live.pieces(stopped)

    def await_streams(self, root: Path, session: str, stopped: Callable[[], bool] = _never) -> None:
        """Wait until no reply of this chat is spoken while it is written, or it is `stopped`."""
        key = (str(root), session)
        with self._streams_done:
            _wait(self._streams_done, lambda: key not in self._streams, stopped)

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

    def say_piece(
        self, root: Path, text: str, *, stopped: Callable[[], bool] | None = None
    ) -> tuple[bytes, bytes | None, int]:
        """Speak one streaming sentence or clause in the profile's voice, until `stopped()`.

        Returns `(wav_bytes, pcm_or_none, sample_rate)`. Acquires the synthesis lock per
        piece so concurrent profiles do not block each other for an entire reply.

        Raises:
            SpeechError: the voice could not be loaded or said nothing.
        """
        setting, fallback = _profile_voices(root, self.cfg)
        with self._voice(stopped or _never):
            try:
                if self.speaker is None:
                    pcm, rate = self._synthesize_pcm(setting, text, fallback, stopped)
                    return wav_bytes(pcm, rate), pcm, rate
                data = self.speaker(setting, text)
            except StoppedError as exc:
                raise SpeechError from exc
            except (OSError, ValueError, RuntimeError) as exc:
                log.warning("a streamed web reply piece could not be spoken: %s", exc)
                raise SpeechError from exc
            if not data:
                msg = "nothing was spoken"
                raise SpeechError(msg)
            return data, None, 0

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

    @contextlib.contextmanager
    def _voice(self, stopped: Callable[[], bool]) -> Generator[None]:
        """Have the voice to oneself, which one speaker at a time does.

        Raises:
            SpeechError: it was `stopped` before the voice was free.
        """
        while not self._speaking.acquire(timeout=STOP_POLL_S):
            if stopped():
                raise SpeechError
        try:
            yield
        finally:
            self._speaking.release()

    def _synthesize_pcm(
        self,
        setting: str,
        text: str,
        fallback: str = "",
        stopped: Callable[[], bool] | None = None,
    ) -> tuple[bytes, int]:
        from jarvis_host.speakable import speakable  # ruff: ignore[import-outside-top-level]

        words = speakable(text)[:MAX_SPOKEN_CHARS]
        with speech_timed("speak", chars=len(words)):
            return self._models().speak(words, setting, fallback=fallback, stopped=stopped)

    def can_speak(self) -> bool:
        """Whether a voice is there to speak replies now, without loading one."""
        return self.speaker is not None or (self.has_voice() and self._models().ready())

    def has_voice(self) -> bool:
        """Whether a voice is installed; its process may be down for a moment (`can_speak`)."""
        return self.speaker is not None or _voice_files(self.cfg)


def _wait(
    news: threading.Condition, is_there: Callable[[], bool], stopped: Callable[[], bool]
) -> None:
    """Wait with `news` held until it `is_there`, it is `stopped`, or `STREAM_WAIT_S` are over."""
    ends = time.monotonic() + STREAM_WAIT_S
    while not is_there() and not stopped() and (left := ends - time.monotonic()) > 0:
        news.wait(min(left, STOP_POLL_S))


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
        audio = settings(root).audio
        setting, fb = audio.synth_voice, audio.fallback_voice
    except config.ConfigError, OSError:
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


def _speech_dir(root: Path, last: str) -> int:
    """Open (making it) `speech/<last>` below the profile without following any link.

    The caller closes the returned descriptor.
    """
    return open_folder(root, speech_folder(root) / last)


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


def _write_kept(root: Path, session: str, name: str, data: bytes) -> None:
    """Keep a spoken reply in its session's folder, written whole, through no link."""
    folder = _speech_dir(root, session)
    try:
        write_new(folder, name, data)
    finally:
        os.close(folder)


def write_new(folder: int, name: str, data: bytes) -> None:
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
    try:
        with held(root, transcript_folder(root)) as transcripts:
            Transcript(transcripts, "web").speech(session, kind, relative, heard)
    except OSError:
        log.warning("a web recording could not be named in its transcript")


def _stamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S", time.gmtime())


_FENCE_LINE = re.compile(r"^[ \t]*(?:```|~~~)", re.MULTILINE)


def _joined(parts: list[bytes], rate: int) -> bytes:
    """Join spoken pieces into one recording, with a short pause between them."""
    return bytes(2 * int(rate * 0.12)).join(parts)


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
        self._pcm_parts: list[tuple[int, bytes]] = []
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
            target=logfiles.carrying(self.finish),
            args=(final_text,),
            name="jarvis-webchat-keep-reply",
            daemon=True,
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

    def pieces(self, stopped: Callable[[], bool] = _never) -> Iterator[bytes]:
        """Yield the final answer's spoken pieces in order, each as soon as it is spoken."""
        given = 0
        while True:
            with self._produced:
                _wait(
                    self._produced,
                    lambda given=given: self._done or len(self._spoken()) > given,
                    stopped,
                )
                ready = self._spoken()[given:]
                over = self._done or not ready
            for piece in ready:
                given += 1
                yield piece
            if over:
                return

    def _stopped(self) -> bool:
        return self._cancelled()  # `finish_later` changes what that is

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
        from jarvis_host.speakable import speakable  # ruff: ignore[import-outside-top-level]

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
                target=logfiles.carrying(self._run), name="jarvis-webchat-stream-tts", daemon=True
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
            wav, pcm, rate = self._speech.say_piece(self._root, piece, stopped=self._stopped)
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
