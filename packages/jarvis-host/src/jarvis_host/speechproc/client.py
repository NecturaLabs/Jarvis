"""Asks the speech process for what `engine` does, over its socket. Needs no NumPy.

A `SpeechClient` keeps the connections it no longer uses for the next request. When the process is
down, a request fails at once; for a short while after it was there, or after Jarvis itself
started, a request first waits for it to come (back). `keep` holds a connection of its own open,
so the voices are loaded again by the time they are needed after a restart.
"""

import contextlib
import errno
import itertools
import logging
import os
import socket
import struct
import threading
import time
from typing import TYPE_CHECKING, override

from jarvis_host.audioerror import HearingError
from jarvis_host.speechproc import wire
from jarvis_host.speechproc.base import Heard, NothingSpokenError
from jarvis_host.speechproc.turns import StoppedError
from jarvis_host.unixsocket import peer_credentials

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
    from pathlib import Path

    from jarvis.config import Config
    from jarvis_host.speechproc.base import Lane, State

log = logging.getLogger(__name__)

COMING_S = 5.0  # how long a request waits for a process that is starting
RECENT_S = 10.0  # ... if it was there, or this client was made, at most this long ago
RETRY_S = 0.05
ENDING_S = 1.0  # how long a stopped request may take to say so before its connection is dropped
LONGEST_S = 900.0  # no answer, or piece of one, takes longer: a request it does in is given up
STOP_POLL_S = 0.25  # how often a request that can be stopped looks whether it was
MAX_IDLE = 4  # connections kept for the next request
MAX_VOICES = 4  # voices loaded again after the process restarts
BACKOFF_S = (0.5, 30.0)  # the first and the longest wait before `keep` tries again


class SpeechProcessError(OSError):
    """The speech process is not there, or ended while it was asked."""


class SpeechFailedError(OSError):
    """The speech process could not do what it was asked."""


class LostError(SpeechProcessError):
    """The process went away during a request."""

    wordless = True


def _error(answer: Mapping[str, object]) -> Exception:
    """Return what an `error` answer stands for."""
    kind, why = answer.get("error"), str(answer.get("message", ""))
    match kind:
        case "stopped":
            return StoppedError()
        case "nothing":
            return NothingSpokenError(why or "nothing was spoken")
        case "hearing":
            return HearingError(why)
        case "version":
            msg = "the running speech process is of another version of Jarvis: restart it"
            return SpeechProcessError(msg)
        case "busy":
            return SpeechProcessError(why or "the speech process is busy")
        case _:
            return SpeechFailedError(why or str(kind))


class Request:
    """One request on a connection of its own; `over` once its last answer came.

    `ends` says that this answer ends the connection too.
    """

    def __init__(self, line: wire.Wire, number: int) -> None:
        """Talk about request `number` on `line`."""
        super().__init__()
        self._line = line
        self._id = number
        self.over = self.ends = False

    def send(self, values: Mapping[str, object], sound: bytes = b"") -> None:
        """Send one message, or `sound` in as many as it takes.

        A request that the process refused before it went raises what `answer` would.

        Raises:
            LostError: the process is gone.
        """
        try:
            for first in range(0, len(sound) or 1, wire.MAX_BYTES):
                part = sound[first : first + wire.MAX_BYTES]
                self._line.send({"id": self._id, **values}, part)
        except wire.WireError as exc:
            # It may have refused the request and hung up, and what it said is still to be read.
            with contextlib.suppress(SpeechProcessError):
                while not self.over:
                    self.answer()
            raise LostError(_GONE) from exc

    def answer(
        self, stopped: Callable[[], bool] | None = None, longest_s: float = LONGEST_S
    ) -> tuple[wire.Message, bytes]:
        """Wait for the next answer; one that is an error raises what it stands for.

        Raises:
            LostError: the process is gone, or making no sense.
            SpeechProcessError: it is stuck.
            StoppedError: `stopped()` turned true.
            _error: what the answer stands for.
        """
        ends = time.monotonic() + longest_s
        heard = time.monotonic()
        while True:
            now = time.monotonic()
            if now > ends or now - heard > wire.SILENT_S:
                msg = "the speech process did not answer in time"
                raise SpeechProcessError(msg)
            if stopped is not None and stopped():
                raise StoppedError
            wait = min(ends, heard + wire.SILENT_S) - now
            if stopped is not None:
                wait = min(wait, STOP_POLL_S)
            try:
                message, sound = self._line.receive(max(0.0, wait))
            except TimeoutError:
                continue
            except wire.WireError as exc:
                raise LostError(_GONE) from exc
            heard = time.monotonic()
            if message.get("id") != self._id:
                raise LostError(_GONE)
            if message.get("alive") is True:
                continue
            self.over = "error" in message or message.get("done") is True
            if "error" in message:
                self.ends = message["error"] == "too_big"
                raise _error(message)
            return message, sound

    def stop(self) -> None:
        """Have the process stop, and wait a moment until it has; else `SpeechProcessError`."""
        ended = (StoppedError, NothingSpokenError, HearingError, SpeechFailedError)
        with contextlib.suppress(*ended):
            self.send({"cancel": True})
        ends = time.monotonic() + ENDING_S
        while not self.over:
            with contextlib.suppress(*ended):
                self.answer(longest_s=max(0.0, ends - time.monotonic()))

    def leave(self) -> None:
        """Have the process stop, and end the line for whoever still waits on it."""
        with contextlib.suppress(SpeechProcessError):
            self.send({"cancel": True})
        self.over = self.ends = True
        self._line.close()


_GONE = "the speech process ended during a request"


class SpeechClient:
    """Requests to the speech process for one `[audio]` table and one kind of client."""

    def __init__(
        self, cfg: Config, lane: Lane, path: Path | None = None, *, idle: int = MAX_IDLE
    ) -> None:
        """Ask the process at `path` (`wire.socket_path`), as `lane`, with `cfg`'s settings.

        At most `idle` connections are kept for the next request.
        """
        super().__init__()
        self.path = path or wire.socket_path()
        self._hello = {
            "hello": wire.NAME,
            "version": wire.VERSION,
            "as": lane,
            "data_dir": str(cfg.data_dir),
            "audio": cfg.audio.model_dump(mode="json"),
        }
        self._numbers = itertools.count(1)
        self._guard = threading.Lock()
        self._most_idle = idle
        self._idle: list[wire.Wire] = []
        self._there = time.monotonic()  # when it last answered; at first, when this was made
        self._voices: dict[tuple[str, float | None, str], None] = {}  # the ones to load again
        self._keeper: threading.Thread | None = None
        self._held: wire.Wire | None = None  # the connection `keep` holds
        self._ready: list[Callable[[], object]] = []
        self._closed = threading.Event()

    # --- connections ----------------------------------------------------------------------------

    def _connect(self) -> wire.Wire:
        """Return a new connection that has said hello.

        Raises:
            SpeechProcessError: nobody answers, or not in these words.
        """
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            # How long it waits for room at a process that takes no more connections.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO, _timeval(wire.HELLO_S))
            sock.connect(str(self.path))
        except OSError as exc:
            sock.close()
            why = "is not running" if exc.errno in _DOWN else f"cannot be reached: {exc.strerror}"
            msg = f"the speech process {why}"
            raise SpeechProcessError(msg) from exc
        line = wire.Wire(sock)
        peer = peer_credentials(sock)
        if peer is None or peer[1] != os.getuid():
            line.close()
            raise SpeechProcessError(STRANGE)
        try:
            line.send(self._hello)
            answer, _ = line.receive(wire.SILENT_S)
        except (wire.WireError, TimeoutError) as exc:
            line.close()
            raise SpeechProcessError(STRANGE) from exc
        if answer.get("hello") != wire.NAME or answer.get("version") != wire.VERSION:
            line.close()
            raise _error(answer) if "error" in answer else SpeechProcessError(STRANGE)
        self._there = time.monotonic()
        return line

    def _line(self, *, patient: bool) -> wire.Wire:
        """Return a connection nobody uses, waiting for a process that is starting if `patient`.

        Raises:
            SpeechProcessError: there is none.
        """
        with self._guard:
            while self._idle:
                line = self._idle.pop()
                if line.quiet():
                    return line
                line.close()
        now = time.monotonic()
        ends = now + (COMING_S if patient and now - self._there < RECENT_S else 0.0)
        while True:
            try:
                return self._connect()
            except SpeechProcessError:
                if time.monotonic() >= ends or self._closed.wait(RETRY_S):
                    raise

    def _done_with(self, line: wire.Wire) -> None:
        self._there = time.monotonic()
        with self._guard:
            if len(self._idle) < self._most_idle and not self._closed.is_set():
                self._idle.append(line)
                return
        line.close()

    @contextlib.contextmanager
    def request(
        self, does: str, values: Mapping[str, object] | None = None, *, patient: bool = True
    ) -> Generator[Request]:
        """Begin a request; leaving the block before its last answer stops it.

        Raises:
            LostError: the process went away meanwhile.
        """
        line = self._line(patient=patient)
        asked = Request(line, next(self._numbers))
        try:
            asked.send({"do": does, **(values or {})})
            yield asked
        except LostError:
            self.lost()
            raise
        finally:
            if not asked.over:
                with contextlib.suppress(SpeechProcessError):
                    asked.stop()
            if asked.over and not asked.ends:
                self._done_with(line)
            else:
                line.close()

    def ask(
        self, does: str, values: Mapping[str, object] | None = None, *, patient: bool = True
    ) -> wire.Message:
        """Make a request that is one message each way."""
        with self.request(does, values, patient=patient) as asked:
            return asked.answer()[0]

    def ready(self) -> bool:
        """Whether the process is there now."""
        try:
            line = self._line(patient=False)
        except OSError:
            return False
        self._done_with(line)
        return True

    def lost(self) -> None:
        """Note that the process was there until now, so the next request waits for it."""
        self._there = time.monotonic()

    def close(self) -> None:
        """End the connections and `keep`."""
        self._closed.set()
        with self._guard:
            idle, self._idle = self._idle, []
            if self._held is not None:
                idle.append(self._held)
        for line in idle:
            line.close()

    # --- voices ---------------------------------------------------------------------------------

    def load(self, voice: str, *, speed: float | None = None, language: str = "") -> None:
        """Have a voice loaded, now and again after each restart of the process.

        A voice that cannot be loaded is a `SpeechFailedError`, no process a `SpeechProcessError`.
        """
        self.ask("load", _voice(voice, speed, language))
        self.remember(voice, speed=speed, language=language)

    def remember(self, voice: str, *, speed: float | None = None, language: str = "") -> None:
        """Have `keep` load a voice again after each restart of the process."""
        with self._guard:
            key = (voice, speed, language)
            self._voices.pop(key, None)
            self._voices[key] = None
            while len(self._voices) > MAX_VOICES:
                del self._voices[next(iter(self._voices))]

    def keep(
        self, voices: Sequence[str] = (), ready: Callable[[], object] | None = None
    ) -> threading.Thread:
        """Load `voices`, and those `load` got, now and each time the process is there again.

        It happens on one thread, which calls `ready` after each time. That thread is returned.
        """
        for voice in voices:
            self.remember(voice)
        with self._guard:
            if ready is not None:
                self._ready.append(ready)
            if self._keeper is None:
                self._keeper = threading.Thread(
                    target=self._keep, name="jarvis-speech-keep", daemon=True
                )
                self._keeper.start()
            return self._keeper

    def _keep(self) -> None:
        wait, longest = BACKOFF_S
        while not self._closed.is_set():
            try:
                self._hold()
                wait = BACKOFF_S[0]
            except OSError as exc:
                # Not there, or it refuses these settings until it, too, is of this release.
                level = logging.DEBUG if isinstance(exc, SpeechProcessError) else logging.WARNING
                log.log(level, "waiting for the speech process: %s", exc)
                self._closed.wait(wait)
                wait = min(wait * 2, longest)

    def _hold(self) -> None:
        """Load the voices and stay until the process ends; without it a `SpeechProcessError`."""
        # A new connection: a kept one may still be open to a process that is ending.
        with contextlib.closing(self._connect()) as line:
            with self._guard:
                self._held = line
            self._load_again()
            for call in list(self._ready):
                call()
            if not self._closed.is_set():
                with contextlib.suppress(OSError):
                    line.receive()  # nothing comes until the process or `close` ends it
        self.lost()

    def _load_again(self) -> None:
        """Load the voices; without the process it is a `SpeechProcessError`."""
        with self._guard:
            wanted = list(self._voices)
        for voice, speed, language in wanted:
            try:
                self.ask("load", _voice(voice, speed, language))
            except SpeechFailedError as exc:
                log.warning("the speech process could not load the voice %s: %s", voice, exc)

    def spoken(  # ruff: ignore[too-many-parameters] - what to say and how
        self,
        text: str,
        voice: str,
        *,
        fallback: str = "",
        language: str = "",
        speed: float | None = None,
        stopped: Callable[[], bool] | None = None,
    ) -> Iterator[tuple[bytes, int]]:
        """Yield `text` spoken in pieces, each with its sample rate, as they come.

        Raises:
            SpeechProcessError: the process is gone, or answers what is no speech.
        """
        said = {"text": text, "fallback": fallback, **_voice(voice, speed, language)}
        with self.request("speak", said) as asked:
            size = 0
            while True:
                message, pcm = asked.answer(stopped)
                if asked.over:
                    return
                size += len(pcm)
                rate = message.get("rate")
                if not pcm or size > wire.MAX_REPLY or not isinstance(rate, int) or rate <= 0:
                    raise SpeechProcessError(STRANGE)
                yield pcm, rate


STRANGE = "what answers at the speech process's socket is not it"
_DOWN = frozenset({errno.ENOENT, errno.ECONNREFUSED})


def _timeval(seconds: float) -> bytes:
    return struct.pack("ll", int(seconds), int(seconds % 1 * 1_000_000))


def _voice(voice: str, speed: float | None, language: str) -> dict[str, object]:
    return {"voice": voice, "language": language} | ({} if speed is None else {"speed": speed})


class RemoteEngine:
    """What the web server asks of speech, asked of the speech process (`base.Engine`)."""

    def __init__(self, client: SpeechClient) -> None:
        """Ask through `client`."""
        super().__init__()
        self._client = client

    def keep(self, voices: Sequence[str]) -> threading.Thread:
        """Have `voices` loaded, on a thread of its own, and ready again after a restart."""
        return self._client.keep(voices)

    def ready(self) -> bool:
        """Whether the process is there now."""
        return self._client.ready()

    def speak(
        self,
        text: str,
        voice: str,
        *,
        fallback: str = "",
        stopped: Callable[[], bool] | None = None,
    ) -> tuple[bytes, int]:
        """Return `text` spoken and its sample rate.

        Raises:
            NothingSpokenError: the voice made no sound for it.
        """
        pieces = list(self._client.spoken(text, voice, fallback=fallback, stopped=stopped))
        if not pieces:
            msg = "nothing was spoken"
            raise NothingSpokenError(msg)
        return b"".join(pcm for pcm, _ in pieces), pieces[-1][1]

    def hear(self, pcm: bytes) -> str:
        """Return the words of a recording at 16 kHz."""
        return self._heard(pcm, {})

    def hear_video(self, pcm: bytes, timeout_s: float) -> str:
        """Return the words of a piece of a video's sound, in any language."""
        return self._heard(pcm, {"video_s": timeout_s})

    def _heard(self, pcm: bytes, values: Mapping[str, object]) -> str:
        with _hearing(), self._client.request("hear", values) as asked:
            if pcm:
                asked.send({}, pcm)
            asked.send({"end": True})
            return wire.text_of(asked.answer()[0], "words")

    @contextlib.contextmanager
    def dictation(
        self, *, request: bool, stopped: Callable[[], bool] | None = None
    ) -> Generator[RemoteListening]:
        """Listen while something is said; a `request` ends by itself after a pause.

        The process finds out by itself that nobody waits any more, not by `stopped`.
        """
        del stopped
        with contextlib.closing(RemoteListening(self._client, request=request)) as listening:
            yield listening

    @contextlib.contextmanager
    def wake(self) -> Generator[RemoteEar]:
        """Listen for the wake words."""
        with contextlib.closing(RemoteEar(self._client)) as ear:
            yield ear

    def hearing(self) -> State:
        """Whether speech becomes text now; it does not without the process."""
        try:
            state = self._client.ask("status", patient=False).get("hearing")
        except OSError as exc:
            log.debug("the speech process does not say whether it hears: %s", exc)
            return "unavailable"
        return "available" if state == "available" else "unavailable"


@contextlib.contextmanager
def _hearing() -> Generator[None]:
    """Turn a process that is not there into what a recording not made out raises.

    Raises:
        HearingError: whatever the process or its absence raised.
    """
    try:
        yield
    except OSError as exc:
        log.warning("the speech process could not listen: %s", exc)
        raise HearingError(str(exc)) from exc


def web_engine(cfg: Config, *, keep: bool = True) -> RemoteEngine:
    """Return what makes the web server's speech.

    Without `keep` it holds no connection to the speech process between two requests.
    """
    return RemoteEngine(SpeechClient(cfg, "web", idle=MAX_IDLE if keep else 0))


class _Conversation:
    """A request that takes sound and answers each piece; begun again when the process ends."""

    def __init__(self, client: SpeechClient, does: str, values: Mapping[str, object]) -> None:
        super().__init__()
        self._client, self._does, self._values = client, does, values
        self._open = contextlib.ExitStack()
        self._guard = threading.Lock()
        self._asking = self._over = False
        with _hearing():
            self._asked = self._begin()

    def _begin(self) -> Request:
        self._open.close()
        with contextlib.ExitStack() as opening:
            asked = opening.enter_context(self._client.request(self._does, self._values))
            asked.answer()
            self._open = opening.pop_all()
        return asked

    def _lost(self) -> None:
        """What is sent to the process that comes back is all of it."""

    def _ask[Answer](self, ask: Callable[[], Answer]) -> Answer:
        """Return what `ask` does, asked once more of a process that comes back.

        One that stays away, or ends again meanwhile, is a `HearingError`, and so is a `close`.

        Raises:
            LostError: the line is gone, which `_hearing` turns into that.
        """
        with _hearing():
            with self._guard:
                if self._over:
                    raise LostError(_GONE)
                self._asking = True
            try:
                return ask()
            except LostError:
                if self._over:  # `close` ended the line, not the process
                    raise
                log.info("the speech process ended while it listened: beginning again")
                self._client.lost()
                self._lost()
                self._asked = self._begin()
                if self._over:  # closed before there was this one to end
                    raise
                return ask()
            finally:
                with self._guard:
                    self._asking = False
                if self._over:  # what was begun again while it was closed
                    self._open.close()

    def close(self) -> None:
        """End the request, also while another thread waits for its answer."""
        with self._guard:
            self._over = True
            if self._asking:
                self._asked.leave()
        with contextlib.suppress(OSError):
            self._open.close()


class RemoteListening(_Conversation):
    """One dictation (`base.Listening`). The sound is kept here too, for its recording."""

    def __init__(self, client: SpeechClient, *, request: bool) -> None:
        """Begin to listen; `HearingError` when it can't be done now."""
        self._sound = bytearray()
        self._sent = 0
        self._ended = False
        super().__init__(client, "listen", {"request": request})

    @property
    def seconds(self) -> float:
        """How much sound was taken."""
        return len(self._sound) / wire.SECOND

    def add(self, pcm: bytes) -> None:
        """Take more sound, at 16 kHz."""
        self._sound += pcm

    @override
    def _lost(self) -> None:
        self._sent = 0

    def hear(self) -> Heard:
        """Listen to what was added."""
        return self._ask(self._hear)

    def _hear(self) -> Heard:
        words = ""
        while self._sent < len(self._sound):
            part = bytes(self._sound[self._sent : self._sent + wire.MAX_BYTES])
            self._asked.send({}, part)
            self._sent += len(part)
            heard, _ = self._asked.answer()
            words = wire.text_of(heard, "words") or words
            self._ended = heard.get("ended") is True
        return Heard(words, ended=self._ended)

    def finish(self) -> str:
        """Return the words of the whole recording, "" when a request was none."""

        def finish() -> str:
            self._hear()
            self._asked.send({"end": True})
            return wire.text_of(self._asked.answer()[0], "words")

        return self._ask(finish)

    def recording(self) -> bytes:
        """Return all the sound that was taken, its whole samples."""
        return bytes(self._sound[: len(self._sound) // 2 * 2])


class RemoteEar(_Conversation):
    """A wake word detector (`base.WakeEar`). It begins afresh if the process ends."""

    def __init__(self, client: SpeechClient) -> None:
        """Begin to listen; `HearingError` when it can't be done now."""
        self._phrase = ""
        super().__init__(client, "wake", {})

    def heard(self, frames: bytes) -> int | None:
        """Return the number of the first whole frame a wake word ended in, or None."""
        if not frames:
            return None

        def ask() -> int | None:
            self._asked.send({}, frames)
            answer, _ = self._asked.answer()
            frame = answer.get("frame")
            if not isinstance(frame, int):
                return None
            self._phrase = wire.text_of(answer, "phrase")
            return frame

        return self._ask(ask)

    def phrase(self) -> str:
        """Return the wake word that was heard last."""
        return self._phrase
