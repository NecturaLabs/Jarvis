"""The speech process: holds the models once and answers the voice service, the web and tools.

`jarvisctl speech` runs one `SpeechProcess`. Each connection has a thread, which reads one request
at a time (`wire`) and has a `SpeechEngine` do it: one engine for each kind of client and its
`[audio]` table, all with the same loaded voices and the same turns. A thread with nothing to do
sleeps in `accept` or `poll`.
"""

import contextlib
import json
import logging
import os
import socket
import threading
import time
import traceback
from pathlib import Path
from typing import TYPE_CHECKING, cast

from jarvis.bounds import MAX_SPEECH_SPEED, MIN_SPEECH_SPEED
from jarvis.config import AudioConfig, Config
from jarvis_host.audioerror import HearingError
from jarvis_host.speechproc import wire
from jarvis_host.speechproc.bank import VoiceBank
from jarvis_host.speechproc.base import NothingSpokenError
from jarvis_host.speechproc.engine import UNLOADABLE, SpeechEngine
from jarvis_host.speechproc.turns import StoppedError, Turns
from jarvis_host.unixsocket import listen, peer_credentials

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping

    from jarvis_host.speechproc.base import Lane
    from jarvis_host.speechproc.wire import Message

log = logging.getLogger(__name__)

MAX_CONNECTIONS = 64
VOICE_CONNECTIONS = 8  # of those, how many only the voice service gets
MAX_WAITING = 16  # connections beside them that have not said hello yet
RETRY_S = 1.0  # after a connection could not be taken
MAX_ENGINES = 8  # kinds of client and their settings kept
MAX_VIDEO_S = 900.0  # the longest a piece of a video may be listened to
LANES: tuple[Lane, ...] = ("voice", "web", "tool")

type Make = Callable[[Config, Lane, VoiceBank, Turns], SpeechEngine]


class _TooBigError(Exception):
    """A request is over a limit."""


def _engine(cfg: Config, lane: Lane, bank: VoiceBank, turns: Turns) -> SpeechEngine:
    return SpeechEngine(cfg, lane, bank=bank, turns=turns)


class SpeechProcess:
    """Serves the socket until `close`."""

    def __init__(self, path: Path | None = None, make: Make = _engine) -> None:
        """Serve at `path` (`wire.socket_path`) with the engines `make` makes."""
        super().__init__()
        self.path = path or wire.socket_path()
        self._make = make
        self._bank, self._turns = VoiceBank(), Turns()
        self._engines: dict[str, SpeechEngine] = {}
        self._guard = threading.Lock()
        self._wires: dict[wire.Wire, Lane] = {}
        self._waiting: dict[wire.Wire, None] = {}  # they have not said hello, the first one first
        self._sock: socket.socket | None = None
        self._lock_fd = -1

    def start(self) -> None:
        """Take the socket; another process serving it, or a folder not to be had, is `OSError`."""
        self._sock, self._lock_fd = listen(self.path, MAX_CONNECTIONS)

    def serve(self) -> None:
        """Answer until `close`, each connection on a thread of its own."""
        sock = self._sock
        while sock is not None:
            try:
                conn, _ = sock.accept()
            except OSError as exc:
                if self._sock is None:
                    return  # closed
                log.warning("could not take a speech connection: %s", exc)
                time.sleep(RETRY_S)  # there may be room for one again
                continue
            threading.Thread(
                target=self._connection, args=(conn,), name="jarvis-speech-conn", daemon=True
            ).start()

    def close(self) -> None:
        """Stop answering and end every connection."""
        with self._guard:
            sock, self._sock = self._sock, None
        if sock is None:
            return
        with contextlib.suppress(OSError):
            sock.shutdown(socket.SHUT_RDWR)  # wakes `accept`
        sock.close()
        with contextlib.suppress(OSError):
            self.path.unlink()
        os.close(self._lock_fd)
        with self._guard:
            wires = [*self._wires, *self._waiting]
        for one in wires:
            one.close()

    def _connection(self, conn: socket.socket) -> None:
        peer = peer_credentials(conn)
        if peer is None or peer[1] != os.getuid():
            log.warning("refused a speech connection from another user")
            conn.close()
            return
        line = wire.Wire(conn)
        try:
            self._talk(line)
        except wire.GarbledError:
            log.warning("ended a speech connection that sent what is no request")
            with contextlib.suppress(OSError):
                line.send({"error": "refused", "message": "that is not a request"})
        except OSError:
            pass  # the client is gone, or said nothing
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - it ends this connection alone
            log.error("a speech connection failed: %s", _where(exc))  # ruff: ignore[logging-error-instead-of-exception] - see `_where`
        finally:
            with self._guard:
                self._wires.pop(line, None)
                self._waiting.pop(line, None)
            line.close()

    def _talk(self, line: wire.Wire) -> None:
        if not self._let_in(line):
            return
        hello, _ = line.receive(wire.HELLO_S)
        if hello.get("hello") != wire.NAME or hello.get("version") != wire.VERSION:
            line.send({"error": "version", "version": wire.VERSION})
            return
        lane, cfg = _asked(hello)
        if not self._has_room(line, lane):
            line.send({"error": "busy", "message": "too many connections"})
            return
        engine = self._engine_for(cfg, lane)
        line.send({"hello": wire.NAME, "version": wire.VERSION})
        while True:
            message, sound = line.receive()
            if "do" not in message and message.get("cancel") is True:
                continue  # it came as the request ended by itself
            if sound:
                raise wire.GarbledError
            _Request(line, _id(message)).answer(engine, message)

    def _let_in(self, line: wire.Wire) -> bool:
        """Count a new connection; of too many that have said nothing the oldest is let go."""
        silent = None
        with self._guard:
            if self._sock is None:
                return False  # accepted as `close` ended the others
            if len(self._waiting) >= MAX_WAITING:
                silent = next(iter(self._waiting))
                del self._waiting[silent]
            self._waiting[line] = None
        if silent is not None:
            silent.close()  # its thread finds out; who means to talk has said hello by now
        return True

    def _has_room(self, line: wire.Wire, lane: Lane) -> bool:
        """Give a connection that said hello a place among its kind, if there is one."""
        with self._guard:
            others = sum(kind != "voice" for kind in self._wires.values())
            if (
                line not in self._waiting  # just let go
                or len(self._wires) >= MAX_CONNECTIONS
                or (lane != "voice" and others >= MAX_CONNECTIONS - VOICE_CONNECTIONS)
            ):
                return False
            del self._waiting[line]
            self._wires[line] = lane
            return True

    def _engine_for(self, cfg: Config, lane: Lane) -> SpeechEngine:
        key = json.dumps([lane, str(cfg.data_dir), cfg.audio.model_dump_json()])
        with self._guard:
            if (engine := self._engines.pop(key, None)) is None:
                engine = self._make(cfg, lane, self._bank, self._turns)
            self._engines[key] = engine  # the one used last is the last one here
            while len(self._engines) > MAX_ENGINES:
                del self._engines[next(iter(self._engines))]
            return engine


def _asked(hello: Mapping[str, object]) -> tuple[Lane, Config]:
    """Return who says hello and the settings they gave.

    Raises:
        GarbledError: they are no settings.
    """
    lane, data_dir = hello.get("as"), Path(wire.text_of(hello, "data_dir"))
    said = hello.get("audio")
    if isinstance(said, dict):
        # A web server that an update left running may still name a setting that is gone since.
        known = AudioConfig.model_fields
        said = {key: value for key, value in cast("Message", said).items() if key in known}
    try:
        audio = AudioConfig.model_validate(said)
    except ValueError as exc:
        raise wire.GarbledError from exc
    if lane not in LANES or not data_dir.is_absolute():
        raise wire.GarbledError
    cfg = Config().model_copy(update={"audio": audio, "data_dir": data_dir})
    return cast("Lane", lane), cfg


def _id(message: Mapping[str, object]) -> int:
    number = message.get("id")
    if isinstance(number, bool) or not isinstance(number, int):
        raise wire.GarbledError
    return number


class _Request:
    """One request: its messages, whether it was stopped, and its answers."""

    def __init__(self, line: wire.Wire, number: int) -> None:
        super().__init__()
        self._line = line
        self._id = number
        self._stopped = False
        self._working = True
        self._over = False  # the last answer was sent, or is being
        self._answering = threading.Lock()

    def answer(self, engine: SpeechEngine, message: Mapping[str, object]) -> None:
        """Do what `message` asks and say how it ended.

        Raises:
            ClosedError: the client is gone, or sent too much.
            GarbledError: it broke the protocol.
            WireError: either, while the request was worked on.
        """
        does = _DOES.get(wire.text_of(message, "do"))
        if does is None:
            raise wire.GarbledError
        over = threading.Event()
        beat = threading.Thread(
            target=self._beat, args=(over,), name="jarvis-speech-beat", daemon=True
        )
        beat.start()
        try:
            answer = does(engine, self, message) or {}
            self._last({"done": True, **answer})
        except wire.WireError:
            raise
        except _TooBigError:
            self._last({"error": "too_big", "message": "the request is too long"})
            # What more it sends of that sound is no request.
            raise wire.ClosedError from None
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - the client is told, whatever failed
            kind, why = _told(exc)
            self._last({"error": kind, "message": why})
        finally:
            over.set()

    def _beat(self, over: threading.Event) -> None:
        """Say now and then that the request is being worked on."""
        while not over.wait(wire.BEAT_S):
            with self._answering, contextlib.suppress(OSError):  # its own thread finds out too
                if self._working and not self._over:
                    self._send(alive=True)

    def _last(self, answer: Mapping[str, object]) -> None:
        """Send the last answer; nothing follows it, so the connection takes the next request."""
        with self._answering:
            self._over = True
            self._line.send({"id": self._id, **answer})

    def _send(self, sound: bytes | memoryview = b"", **values: object) -> None:
        self._line.send({"id": self._id, **values}, sound)

    def stopped(self) -> bool:
        """Whether the client has stopped the request.

        Raises:
            GarbledError: it said something else.
        """
        if not self._stopped:
            try:
                message, _ = self._line.receive(0)
            except TimeoutError:
                return False
            if message.get("cancel") is not True:
                raise wire.GarbledError
            self._stopped = True
        return True

    def next(self, timeout: float | None = None) -> bytes | None:
        """Wait for more of the request's sound; None is its end.

        Without a `timeout` it waits for as long as the client is there: somebody may be silent.

        Raises:
            GarbledError: something else came.
            StoppedError: the client stopped the request.
        """
        self._working = False
        message, sound = self._line.receive(timeout)
        self._working = True
        if message.get("cancel") is True:
            raise StoppedError
        if _id(message) != self._id or (not sound and message.get("end") is not True):
            raise wire.GarbledError
        return sound or None

    def sound(self) -> bytes:
        """Return all the sound the request sends, at most `wire.MAX_SOUND`."""
        return self.all(wire.MAX_SOUND)

    def all(self, most: int) -> bytes:
        """Return all the bytes the request sends; `ClosedError` when they stop coming.

        Raises:
            _TooBigError: they are more than `most`.
        """
        came = bytearray()
        while (more := self._soon()) is not None:
            came += more
            if len(came) > most:
                raise _TooBigError
        return bytes(came)

    def _soon(self) -> bytes | None:
        """Return more of the sound of a client that has it all.

        Raises:
            ClosedError: it is stuck.
        """
        try:
            return self.next(wire.SILENT_S)
        except TimeoutError as exc:
            raise wire.ClosedError from exc

    def reply(self, sound: bytes = b"", **values: object) -> None:
        """Send part of the answer, its sound in pieces the wire takes."""
        for first in range(0, len(sound) or 1, wire.MAX_BYTES):
            self._send(memoryview(sound)[first : first + wire.MAX_BYTES], **values)


def _told(exc: Exception) -> tuple[str, str]:
    """Return the kind of failure and what to say of it."""
    if isinstance(exc, StoppedError):
        return "stopped", ""
    if isinstance(exc, NothingSpokenError):
        return "nothing", str(exc)
    if isinstance(exc, HearingError):
        return "hearing", str(exc)
    if isinstance(exc, UNLOADABLE):
        return "voice", str(exc) or type(exc).__name__
    log.error("a speech request failed: %s", _where(exc))
    return "failed", type(exc).__name__


def _where(exc: Exception) -> str:
    """Return the kind of failure and where it was, without its words: they may quote a request."""
    return f"{type(exc).__name__}\n{''.join(traceback.format_tb(exc.__traceback__))}"


def _text(message: Mapping[str, object]) -> str:
    text = wire.text_of(message, "text")
    if len(text) > wire.MAX_TEXT:
        raise _TooBigError
    return text


def _pace(message: Mapping[str, object]) -> float:
    return wire.number_of(message, "speed", 1.0, least=MIN_SPEECH_SPEED, most=MAX_SPEECH_SPEED)


def _speed(message: Mapping[str, object]) -> float | None:
    return _pace(message) if "speed" in message else None


def _load(engine: SpeechEngine, _: _Request, message: Mapping[str, object]) -> None:
    engine.load(
        wire.text_of(message, "voice"),
        speed=_speed(message),
        language=wire.text_of(message, "language"),
    )


def _speak(engine: SpeechEngine, request: _Request, message: Mapping[str, object]) -> None:
    pieces = engine.stream(
        _text(message),
        wire.text_of(message, "voice"),
        fallback=wire.text_of(message, "fallback"),
        language=wire.text_of(message, "language"),
        speed=_speed(message),
        stopped=request.stopped,
    )
    for pcm, rate in pieces:
        if pcm:
            request.reply(pcm, rate=rate)


def _read(engine: SpeechEngine, request: _Request, message: Mapping[str, object]) -> None:
    voice, fallback = wire.text_of(message, "voice"), wire.text_of(message, "fallback")
    whole = message.get("whole") is True
    try:
        text = request.all(wire.MAX_WRITTEN).decode()
    except UnicodeDecodeError as exc:
        raise wire.GarbledError from exc
    read = engine.read(text, voice, fallback=fallback, whole=whole, stopped=request.stopped)
    for part in read:
        if isinstance(part, int):
            request.reply(said=part)
        elif part[0]:
            request.reply(part[0], rate=part[1])


def _timed(engine: SpeechEngine, request: _Request, message: Mapping[str, object]) -> None:
    speed = _pace(message)
    for chunk in engine.timed(
        wire.text_of(message, "voice"), _text(message), speed, request.stopped
    ):
        request.reply(chunk.audio.astype("<f4").tobytes())
        request.reply(
            symbols=list(chunk.symbols), frames=[int(n) for n in chunk.frames], lead=chunk.lead
        )


def _symbols(
    engine: SpeechEngine, _: _Request, message: Mapping[str, object]
) -> Mapping[str, object]:
    return {"symbols": list(engine.symbols(wire.text_of(message, "voice"), _text(message)))}


def _sounds(
    engine: SpeechEngine, request: _Request, message: Mapping[str, object]
) -> Mapping[str, object]:
    names = message.get("names")
    if not isinstance(names, list):
        raise wire.GarbledError
    names = cast("list[object]", names)
    if len(names) > wire.MAX_NAMES:
        raise _TooBigError
    whole = [name for name in names if isinstance(name, str)]
    if len(whole) < len(names):
        raise wire.GarbledError
    if any(len(name) > wire.NAME_CHARS for name in whole):
        raise _TooBigError
    sounds: list[str] = []
    for sound in engine.sounds(whole):
        sounds.append(sound)
        if request.stopped():
            raise StoppedError
    return {"sounds": sounds}


def _clean(engine: SpeechEngine, request: _Request, _: Mapping[str, object]) -> None:
    if sound := engine.clean(request.sound()):
        request.reply(sound)


def _hear(
    engine: SpeechEngine, request: _Request, message: Mapping[str, object]
) -> Mapping[str, object]:
    sound = request.sound()
    if "video_s" in message:
        return {
            "words": engine.hear_video(
                sound, wire.number_of(message, "video_s", least=0, most=MAX_VIDEO_S)
            )
        }
    return {"words": engine.hear(sound)}


def _listen(
    engine: SpeechEngine, request: _Request, message: Mapping[str, object]
) -> Mapping[str, object]:
    by_itself = message.get("request") is True
    with engine.dictation(request=by_itself, stopped=request.stopped) as listening:
        request.reply(ready=True)
        size = 0
        while (sound := request.next()) is not None:
            size += len(sound)
            if size > wire.MAX_SOUND:
                raise _TooBigError
            listening.add(sound)
            heard = listening.hear()
            request.reply(heard=True, words=heard.words, ended=heard.ended)
        return {"words": listening.finish()}


def _wake(engine: SpeechEngine, request: _Request, _: Mapping[str, object]) -> None:
    with engine.wake() as ear:
        request.reply(ready=True)
        while (sound := request.next()) is not None:
            frame = ear.heard(sound)
            if frame is None:
                request.reply(heard=True)
            else:
                request.reply(heard=True, frame=frame, phrase=ear.phrase())


def _status(engine: SpeechEngine, _: _Request, __: Mapping[str, object]) -> Mapping[str, object]:
    return {"hearing": engine.hearing()}


type _Do = Callable[[SpeechEngine, _Request, Mapping[str, object]], Mapping[str, object] | None]
_DOES: dict[str, _Do] = {
    "load": _load,
    "speak": _speak,
    "read": _read,
    "timed": _timed,
    "symbols": _symbols,
    "sounds": _sounds,
    "clean": _clean,
    "hear": _hear,
    "listen": _listen,
    "wake": _wake,
    "status": _status,
}


@contextlib.contextmanager
def serving(path: Path, make: Make = _engine) -> Generator[SpeechProcess]:
    """Serve on a thread of this process: for tests."""
    process = SpeechProcess(path, make)
    process.start()
    thread = threading.Thread(target=process.serve, name="jarvis-speech", daemon=True)
    thread.start()
    try:
        yield process
    finally:
        process.close()
        thread.join()
