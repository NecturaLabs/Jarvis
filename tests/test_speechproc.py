"""The speech process: its protocol, whose turn it is, and what happens when it goes away."""

import contextlib
import errno
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast, override

import numpy as np
import pytest
from speech_paths import Models
from waiting import settle, wait_until

from jarvis.config import AudioConfig, Config
from jarvis_host.audioerror import HearingError
from jarvis_host.speechproc import client as client_module
from jarvis_host.speechproc import server as server_module
from jarvis_host.speechproc import wire
from jarvis_host.speechproc.bank import MAX_VOICES, VoiceBank
from jarvis_host.speechproc.base import NothingSpokenError
from jarvis_host.speechproc.client import (
    LostError,
    RemoteEngine,
    SpeechClient,
    SpeechFailedError,
    SpeechProcessError,
)
from jarvis_host.speechproc.engine import MOST_READ, SpeechEngine
from jarvis_host.speechproc.remote import RemoteKokoro, cleaner
from jarvis_host.speechproc.server import (
    LANES,
    MAX_CONNECTIONS,
    VOICE_CONNECTIONS,
    SpeechProcess,
    serving,
)
from jarvis_host.speechproc.turns import StoppedError
from jarvis_host.voice.parts import VadModel

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator, Mapping
    from pathlib import Path

    from jarvis_host.audio.wake import WakeWord
    from jarvis_host.speechproc.base import Lane

RATE = 24_000


class _Voice:
    """Speaks each word as a piece of its own, once the test lets that piece be made."""

    def __init__(self) -> None:
        self.begun: list[str] = []
        self.made: list[str] = []
        self.gate = threading.Semaphore(0)
        self.gates: dict[str, threading.Semaphore] = {}  # of the words with that first letter
        self.free = True  # pieces need no letting through
        self.loads: list[str] = []
        self.missing: set[str] = set()

    def pieces(self, text: str, between: Callable[[], None]) -> Iterator[np.ndarray]:
        for word in text.split():
            between()
            self.begun.append(word)
            if not self.free:
                assert self.gates.get(word[0], self.gate).acquire(timeout=10)
            self.made.append(word)
            if word != "silence":
                yield np.frombuffer(word.encode().ljust(64), dtype=np.int16)

    def get(self, _cfg: Config, setting: str, *_: object) -> tuple[_Voice, Callable[[], int]]:
        self.loads.append(setting)
        if setting in self.missing:
            msg = "no such voice"
            raise FileNotFoundError(msg)
        return self, lambda: RATE


@pytest.fixture
def voice(monkeypatch: pytest.MonkeyPatch) -> _Voice:
    voice = _Voice()
    monkeypatch.setattr(
        "jarvis_host.speechproc.bank.VoiceBank.get", lambda _self, *args: voice.get(*args)
    )
    return voice


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "run" / "speech.sock"


@contextlib.contextmanager
def _client(path: Path, lane: Lane = "web") -> Generator[SpeechClient]:
    client = SpeechClient(Config(), lane, path)
    with contextlib.closing(client):
        yield client


@contextlib.contextmanager
def _raw(path: Path) -> Generator[socket.socket]:
    """Give a connection that says what the test makes it say."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        # With `settimeout` before it, `connect` errs at once while the server's queue is full.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO, struct.pack("ll", 10, 0))
        sock.connect(str(path))
        sock.settimeout(10)
        yield sock


def _hello(**changed: object) -> bytes:
    hello = {
        "hello": wire.NAME,
        "version": wire.VERSION,
        "as": "web",
        "data_dir": "/nonexistent",
        "audio": {},
    }
    return json.dumps(hello | changed).encode() + b"\n"


def _said(sock: socket.socket) -> dict[str, object]:
    """Return the next line said, or {} at the end."""
    line = b""
    while not line.endswith(b"\n") and (more := sock.recv(1)):
        line += more
    return cast("dict[str, object]", json.loads(line)) if line else {}


def _words(pieces: Iterator[tuple[bytes, int]]) -> list[str]:
    return [pcm.decode().strip() for pcm, _ in pieces]


def _speaking(client: SpeechClient, text: str) -> tuple[threading.Thread, list[str]]:
    """Have `text` spoken on a thread; its words come into the list as they do."""
    heard: list[str] = []

    def speak() -> None:
        for pcm, _ in client.spoken(text, "a voice"):
            heard.append(pcm.decode().strip())

    thread = threading.Thread(target=speak, daemon=True)
    thread.start()
    return thread, heard


def _worked_on() -> int:
    """Return how many requests the process is at."""
    return sum(thread.name == "jarvis-speech-beat" for thread in threading.enumerate())


# --- the protocol -------------------------------------------------------------------------------


def test_the_socket_and_its_folder_are_the_users_alone(path: Path) -> None:
    with serving(path):
        assert path.stat().st_mode & 0o777 == 0o600
        assert path.parent.stat().st_mode & 0o777 == 0o700
    assert not path.exists()


def test_a_second_process_does_not_take_the_socket(path: Path) -> None:
    with serving(path), _client(path) as client:
        with pytest.raises(OSError, match="already serving"):
            SpeechProcess(path).start()
        assert client.ready()


def test_another_user_is_told_nothing(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server_module, "peer_credentials", lambda _conn: (1, os.getuid() + 1))
    with serving(path), _raw(path) as sock:
        assert _said(sock) == {}
    with serving(path), _client(path) as client:
        assert not client.ready()


@pytest.mark.parametrize("hello", [{"version": 99}, {"hello": "something else"}])
def test_another_version_is_told_which_this_is(path: Path, hello: dict[str, object]) -> None:
    with serving(path), _raw(path) as sock:
        sock.sendall(_hello(**hello))
        assert _said(sock) == {"error": "version", "version": wire.VERSION}
        assert _said(sock) == {}


def test_a_process_of_another_version_is_no_process(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_module, "COMING_S", 0.0)
    path.parent.mkdir()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as newer, _client(path) as client:
        newer.bind(str(path))
        newer.listen()

        def answer() -> None:
            conn, _ = newer.accept()
            with conn:
                conn.sendall(b'{"error":"version","version":99}\n')
                conn.recv(1024)

        thread = threading.Thread(target=answer)
        thread.start()
        with pytest.raises(SpeechProcessError, match="another version"):
            client.load("a voice")
        thread.join()


@pytest.mark.parametrize(
    "said",
    [
        b"no json\n",
        b"[]\n",
        b'{"do":"speak"}\n',  # no id
        b'{"id":1,"do":"dance"}\n',
        b'{"id":1,"do":"speak","text":7}\n',
        b'{"id":1,"do":"status","bytes":2}\nxx',
        b'{"id":1,"bytes":-1}\n',
        b'{"id":1,"bytes":9999999}\n',
        b'{"id":1,"do":"clean"}\n{"id":2,"end":true}\n',
        b"x" * (wire.MAX_LINE + 10),
        b"[" * 100_000 + b"\n",
    ],
)
def test_what_is_no_request_ends_its_connection_alone(path: Path, said: bytes) -> None:
    with serving(path), _client(path) as other, _raw(path) as sock:
        assert other.ready()
        sock.sendall(_hello())
        assert _said(sock)["hello"] == wire.NAME
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            sock.sendall(said)
        assert _said(sock).get("error") == "refused"
        with contextlib.suppress(ConnectionResetError):
            assert _said(sock) == {}
        assert other.ask("status")["done"] is True


def test_names_come_back_as_they_sound(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("jarvis_host.espeak.sounds", lambda name: name.lower() * 600)
    names = ["Neil", "Kneel \0 \u05d0"]
    with serving(path), _client(path) as client:
        assert client.ask("sounds", {"names": names})["sounds"] == [
            ("neil" * 600)[: wire.SOUND_CHARS],
            ("kneel \0 \u05d0" * 600)[: wire.SOUND_CHARS],
        ]
        assert client.ask("sounds", {"names": []})["sounds"] == []


def test_as_many_names_as_may_be_asked_fit_into_one_answer(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("jarvis_host.espeak.sounds", lambda _name: "\u02d0" * 9999)
    names = ["\U0001d49e" * wire.NAME_CHARS] * wire.MAX_NAMES
    with serving(path), _client(path) as client:
        said = client.ask("sounds", {"names": names})["sounds"]
        assert said == ["\u02d0" * wire.SOUND_CHARS] * wire.MAX_NAMES


@pytest.mark.parametrize(
    "names",
    [["a"] * (wire.MAX_NAMES + 1), ["a" * (wire.NAME_CHARS + 1)], "Neil", ["Neil", 7], None],
)
def test_names_that_are_too_many_too_long_or_none_are_refused(
    path: Path, monkeypatch: pytest.MonkeyPatch, names: object
) -> None:
    asked: list[str] = []
    monkeypatch.setattr("jarvis_host.espeak.sounds", asked.append)
    with serving(path), _client(path) as client:
        with pytest.raises(OSError):  # ruff: ignore[pytest-raises-too-broad] - which kind depends on what is wrong
            client.ask("sounds", {"names": names})
        assert not asked
        assert client.ask("status")["done"] is True


def test_names_nobody_waits_for_are_not_worked_out(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked, began, goes_on = list[str](), threading.Event(), threading.Event()

    def sounds(name: str) -> str:
        asked.append(name)
        began.set()
        assert goes_on.wait(10)
        return name

    monkeypatch.setattr("jarvis_host.espeak.sounds", sounds)
    with serving(path), _raw(path) as sock:
        sock.sendall(_hello() + b'{"id":1,"do":"sounds","names":["a","b","c"]}\n')
        assert _said(sock)["hello"] == wire.NAME
        assert began.wait(5)
        sock.sendall(b'{"id":1,"cancel":true}\n')
        goes_on.set()
        assert _said(sock) == {"id": 1, "error": "stopped", "message": ""}
    assert asked == ["a"]


def test_names_that_cannot_be_worked_out_are_an_error_and_not_the_end(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def breaks(_name: str) -> str:
        raise ImportError

    monkeypatch.setattr("jarvis_host.espeak.sounds", breaks)
    with serving(path), _client(path) as client:
        with pytest.raises(SpeechFailedError):
            client.ask("sounds", {"names": ["Neil"]})
        assert client.ask("status")["done"] is True


@pytest.mark.parametrize(
    "hello",
    [{"as": "root"}, {"data_dir": "relative"}, {"audio": {"vad_threshold": 9}}, {"audio": 5}],
)
def test_settings_that_are_none_are_refused(path: Path, hello: dict[str, object]) -> None:
    with serving(path), _raw(path) as sock:
        sock.sendall(_hello(**hello))
        assert _said(sock).get("error") == "refused"


def test_a_web_server_from_before_an_update_is_still_answered(path: Path) -> None:
    """An update restarts this process and not the web server, whose settings may have gone."""
    with serving(path), _raw(path) as sock:
        sock.sendall(_hello(audio={"speech_process": True, "speech_speed": 1.5}))
        assert _said(sock) == {"hello": wire.NAME, "version": wire.VERSION}


def test_a_request_over_a_limit_is_refused(
    path: Path, voice: _Voice, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wire, "MAX_SOUND", 100)
    with serving(path), _client(path) as client:
        with pytest.raises(SpeechFailedError, match="too long"):
            list(client.spoken("word " * wire.MAX_TEXT, "a voice"))
        with pytest.raises(HearingError):
            RemoteEngine(client).hear(b"x" * 101)
        assert _words(client.spoken("still here", "a voice")) == ["still", "here"]
    assert voice.made == ["still", "here"]


def test_a_connection_that_says_nothing_is_let_go(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wire, "HELLO_S", 0.05)
    with serving(path), _raw(path) as sock:
        assert _said(sock) == {}


@pytest.mark.parametrize("number", ["NaN", "1e999", "1" + "0" * 400, "-1", "0", "99"])
def test_a_speed_that_is_none_is_refused(path: Path, voice: _Voice, number: str) -> None:
    del voice
    said = f'{{"id":1,"do":"speak","text":"a","voice":"a voice","speed":{number}}}\n'
    with serving(path), _raw(path) as sock:
        sock.sendall(_hello())
        _said(sock)
        sock.sendall(said.encode())
        assert _said(sock).get("error") == "refused"


def test_sound_that_stops_coming_is_not_waited_for(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wire, "SILENT_S", 0.1)
    with serving(path), _raw(path) as sock:
        sock.sendall(_hello())
        _said(sock)
        sock.sendall(b'{"id":1,"do":"clean"}\n{"id":1,"bytes":2}\nxx')
        assert _said(sock) == {}


def test_a_connection_that_cannot_be_taken_ends_no_service(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server_module, "RETRY_S", 0.01)
    failed = threading.Event()

    class Full:
        """A socket that has no room for its first connection."""

        def __init__(self, sock: socket.socket) -> None:
            self._sock = sock

        def accept(self) -> tuple[socket.socket, object]:
            if not failed.is_set():
                failed.set()
                raise OSError(errno.EMFILE, "too many open files")
            return self._sock.accept()

        def __getattr__(self, name: str) -> object:
            return getattr(self._sock, name)

    listen = server_module.listen

    def full(path: Path, backlog: int) -> tuple[Full, int]:
        sock, lock = listen(path, backlog)
        return Full(sock), lock

    monkeypatch.setattr(server_module, "listen", full)
    with serving(path), _client(path) as client:
        assert failed.wait(5)
        assert client.ready()


def test_an_answer_is_never_followed_by_a_sign_of_life(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    beating = threading.Event()
    send = wire.Wire.send

    def slowly(line: wire.Wire, message: Mapping[str, object], sound: bytes = b"") -> None:
        if "alive" in message:
            beating.set()  # the answer is ready before this has been sent
            settle(0.1)
        send(line, message, sound)

    monkeypatch.setattr(wire, "BEAT_S", 0.01)
    monkeypatch.setattr(wire.Wire, "send", slowly)
    monkeypatch.setattr(
        "jarvis_host.speechproc.bank.VoiceBank.get", lambda *_: beating.wait(5) and None
    )
    with serving(path), _raw(path) as sock:
        sock.sendall(_hello())
        _said(sock)
        sock.sendall(b'{"id":1,"do":"load","voice":"a voice"}\n')
        while "done" not in (said := _said(sock)):
            assert said == {"id": 1, "alive": True}
        sock.settimeout(0.3)
        with pytest.raises(TimeoutError):
            sock.recv(1)


def test_web_connections_leave_room_for_the_voice_service(path: Path) -> None:
    with serving(path), contextlib.ExitStack() as opened:
        for _ in range(MAX_CONNECTIONS - VOICE_CONNECTIONS):
            sock = opened.enter_context(_raw(path))
            sock.sendall(_hello())
            assert _said(sock)["hello"] == wire.NAME
        full = opened.enter_context(_raw(path))
        full.sendall(_hello())
        assert _said(full)["error"] == "busy"
        with _client(path, "voice") as spoken:
            assert spoken.ready()


def test_connections_that_say_nothing_keep_nobody_out(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wire, "HELLO_S", 30.0)
    monkeypatch.setattr(client_module, "COMING_S", 0.0)
    with serving(path), contextlib.ExitStack() as opened:
        silent = [opened.enter_context(_raw(path)) for _ in range(MAX_CONNECTIONS + 10)]
        for lane in LANES:
            with _client(path, lane) as client:
                assert client.ask("status")["done"] is True
        assert _said(silent[0]) == {}  # the ones silent longest are let go for new ones


def test_messages_come_whole_however_they_are_cut() -> None:
    ours, theirs = socket.socketpair()
    line = wire.Wire(ours)
    sound = bytes(range(256)) * 1000
    raw = b'{"id":1,"bytes":%d}\n' % len(sound) + sound + b'{"id":2}\n'

    def send() -> None:
        for first in range(0, len(raw), 997):
            theirs.sendall(raw[first : first + 997])

    thread = threading.Thread(target=send)
    thread.start()
    assert line.receive(10) == ({"id": 1, "bytes": len(sound)}, sound)
    assert line.receive(10) == ({"id": 2}, b"")
    thread.join()
    with pytest.raises(TimeoutError):
        line.receive(0.01)
    theirs.close()
    with pytest.raises(wire.ClosedError):
        line.receive(1)
    line.close()


# --- speaking -----------------------------------------------------------------------------------


def test_speech_comes_piece_by_piece_as_it_is_made(path: Path, voice: _Voice) -> None:
    voice.free = False
    with serving(path), _client(path) as client:
        pieces = client.spoken("one two", "a voice")
        voice.gate.release()
        assert next(pieces) == (b"one".ljust(64), RATE)
        assert voice.made == ["one"]
        voice.gate.release()
        assert next(pieces) == (b"two".ljust(64), RATE)
        assert list(pieces) == []


def test_what_cannot_be_spoken_says_why(path: Path, voice: _Voice) -> None:
    voice.missing.add("gone")
    with serving(path), _client(path) as client:
        engine = RemoteEngine(client)
        with pytest.raises(SpeechFailedError, match="no such voice"):
            engine.speak("hello", "gone")
        with pytest.raises(NothingSpokenError):
            engine.speak("silence", "a voice")
        assert engine.speak("hello", "a voice") == (b"hello".ljust(64), RATE)


def _read(client: SpeechClient, text: str, **values: object) -> list[object]:
    """Return what is said of `text`: each word as it comes, and each sentence's length."""
    told: list[object] = []
    with client.request("read", {"voice": "a voice", **values}) as asked:
        if text:
            asked.send({}, text.encode())
        asked.send({"end": True})
        while True:
            message, pcm = asked.answer()
            if asked.over:
                return told
            told.append(pcm.decode().strip() if pcm else message["said"])


@pytest.mark.usefixtures("voice")
def test_a_text_is_read_aloud_sentence_by_sentence(path: Path) -> None:
    text = "**One** thing.\n```\nlet x = 1;\n```\n# Another\n"
    with serving(path), _client(path) as client:
        read = _read(client, text)
        assert read == ["One", "thing.", 10, "let", "x", "=", "1;", 10, "Another", 7]
        assert _read(client, "  \n```\n") == _read(client, "") == []
        assert _read(client, text.partition("\n")[0] + " *Two.*", whole=True) == [
            *("One", "thing.", "Two."),
            15,
        ]
        for nothing in ({"whole": True}, {"whole": False}):
            with pytest.raises(NothingSpokenError):
                _read(client, "silence", **nothing)
        with pytest.raises(NothingSpokenError):
            _read(client, "", whole=True)


def test_a_text_is_read_aloud_as_far_as_its_limit(
    path: Path, voice: _Voice, monkeypatch: pytest.MonkeyPatch
) -> None:
    with serving(path), _client(path) as client:
        read = _read(client, "word " * 300 + ". " + "again and again. " * 900)
        lengths = [part for part in read if isinstance(part, int)]
        assert sum(lengths) == MOST_READ
        assert len(voice.made) < 900
        monkeypatch.setattr(wire, "MAX_WRITTEN", 100)
        with pytest.raises(SpeechFailedError, match="too long"):
            _read(client, "a" * 101)
        with client.request("read", {"voice": "a voice"}) as asked:
            asked.send({}, b"a" * 101)
            time.sleep(0.2)  # it is refused by then, while more is sent
            with pytest.raises(SpeechFailedError, match="too long"):
                asked.send({"end": True})
        with client.request("read", {"voice": "a voice"}) as asked:
            asked.send({}, b"\xff")
            with contextlib.suppress(LostError):  # it may be told, and gone, by then
                asked.send({"end": True})
            with pytest.raises(SpeechProcessError):
                asked.answer()
        assert _read(client, "Still here.") == ["Still", "here.", 11]


def test_a_text_nobody_listens_to_any_more_is_not_read_on(path: Path, voice: _Voice) -> None:
    voice.free = False
    with serving(path), _client(path) as client:
        with client.request("read", {"voice": "a voice"}) as asked:
            asked.send({}, b"One. Two. Three. Four.")
            asked.send({"end": True})
            voice.gate.release()
            assert asked.answer()[1].strip() == b"One."
        voice.free = True
        voice.gate.release(3)
        assert _words(client.spoken("again", "a voice")) == ["again"]
    assert len(voice.made) <= 3, voice.made


@pytest.mark.parametrize("lane", ["voice", "web"])
def test_stopped_speech_stops_within_one_piece(path: Path, voice: _Voice, lane: Lane) -> None:
    voice.free = False
    stopped = threading.Event()
    with serving(path), _client(path, lane) as client:
        pieces = client.spoken("one two three four", "a voice", stopped=stopped.is_set)
        voice.gate.release()
        next(pieces)
        stopped.set()
        with pytest.raises(StoppedError):
            next(pieces)
        voice.gate.release(3)
        settle(0.1)
        assert len(voice.made) <= 2  # the piece being made when it was stopped is the last
        voice.free = True
        assert _words(client.spoken("again", "a voice")) == ["again"]


def test_speech_nobody_waits_for_any_more_stops(path: Path, voice: _Voice) -> None:
    voice.free = False
    with serving(path):
        with _client(path) as client:
            pieces = client.spoken("one two three four", "a voice")
            voice.gate.release()
            next(pieces)
            cast("Generator[object]", pieces).close()
        voice.gate.release(3)
        settle(0.1)
    assert len(voice.made) <= 2  # the piece being made when it was left is the last


def test_two_people_take_turns_and_the_voice_goes_first(path: Path, voice: _Voice) -> None:
    voice.free = False
    voice.gates = {name: threading.Semaphore(0) for name in "abj"}
    with (
        serving(path),
        _client(path) as anna,
        _client(path) as ben,
        _client(path, "voice") as jarvis,
    ):
        first, _ = _speaking(anna, "a1 a2 a3")
        assert wait_until(lambda: voice.begun == ["a1"])
        second, _ = _speaking(ben, "b1 b2")
        assert wait_until(lambda: _worked_on() == 2)
        settle(0.1)  # ben waits his turn
        voice.gates["a"].release()
        assert wait_until(lambda: voice.begun == ["a1", "b1"])  # they take turns
        spoken, _ = _speaking(jarvis, "j1 j2")
        assert wait_until(lambda: voice.begun == ["a1", "b1", "j1"])  # beside it, at once
        voice.gates["b"].release()
        assert wait_until(lambda: voice.made == ["a1", "b1"])
        settle(0.1)
        assert voice.begun == ["a1", "b1", "j1"]  # nobody else begins a piece while Jarvis speaks
        voice.gates["j"].release()
        assert wait_until(lambda: voice.begun == ["a1", "b1", "j1", "j2"])
        for gate in voice.gates.values():
            gate.release(10)
        for thread in (first, second, spoken):
            thread.join(5)
            assert not thread.is_alive()
    assert voice.made[2:] == ["j1", "j2", "a2", "b2", "a3"]


def test_who_leaves_speech_unread_keeps_nobody_else_waiting(
    path: Path, voice: _Voice, monkeypatch: pytest.MonkeyPatch
) -> None:
    more_than_a_socket_holds = b"x" * 4 * wire.MAX_BYTES
    pieces = voice.pieces

    def long_pieces(text: str, between: Callable[[], None]) -> Iterator[np.ndarray]:
        for piece in pieces(text, between):
            long = np.frombuffer(more_than_a_socket_holds, dtype=np.int16)
            yield long if text.startswith("long") else piece

    monkeypatch.setattr(voice, "pieces", long_pieces)
    with serving(path), _client(path) as slow, _client(path) as other:
        unread = slow.spoken("long speech", "a voice")
        next(unread)  # and no more of it
        assert wait_until(lambda: voice.made == ["long"])
        began = time.monotonic()
        assert _words(other.spoken("hello", "a voice")) == ["hello"]
        assert time.monotonic() - began < wire.WRITE_S / 2
        cast("Generator[object]", unread).close()


def test_a_long_request_says_that_it_is_worked_on(
    path: Path, voice: _Voice, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wire, "BEAT_S", 0.05)
    monkeypatch.setattr(wire, "SILENT_S", 0.3)
    voice.free = False
    with serving(path), _client(path) as client:
        thread, heard = _speaking(client, "slowly")
        settle(0.6)  # twice as long as it may be silent
        voice.gate.release()
        thread.join(5)
        assert heard == ["slowly"]


def test_a_stuck_process_is_given_up(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wire, "SILENT_S", 0.1)
    monkeypatch.setattr(client_module, "COMING_S", 0.0)
    path.parent.mkdir()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stuck:
        stuck.bind(str(path))
        stuck.listen()
        with _client(path) as client:
            began = time.monotonic()
            with pytest.raises(SpeechProcessError):
                client.load("a voice")
            assert time.monotonic() - began < 1


def test_another_users_process_is_told_nothing(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_module, "COMING_S", 0.0)
    monkeypatch.setattr(client_module, "peer_credentials", lambda _s: (1, os.getuid() + 1))
    with (
        serving(path),
        _client(path) as client,
        pytest.raises(SpeechProcessError, match="is not it"),
    ):
        client.load("a voice")


def test_a_process_that_takes_no_connections_is_given_up(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wire, "HELLO_S", 0.1)
    monkeypatch.setattr(client_module, "COMING_S", 0.0)
    path.parent.mkdir()
    with (
        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stuck,
        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as waits,
        _client(path) as client,
    ):
        stuck.bind(str(path))
        stuck.listen(0)
        waits.connect(str(path))  # the one there is room for
        thread = threading.Thread(target=client.ready, daemon=True)
        thread.start()
        thread.join(5)
        assert not thread.is_alive()


@contextlib.contextmanager
def _answering(path: Path, answers: bytes) -> Generator[threading.Event]:
    """Serve something that says hello and then `answers` for ever; gives what stops it."""
    path.parent.mkdir()
    over = threading.Event()
    hello = json.dumps({"hello": wire.NAME, "version": wire.VERSION}).encode() + b"\n"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as rogue:
        rogue.bind(str(path))
        rogue.listen()

        def answer() -> None:
            conn, _ = rogue.accept()
            with conn, contextlib.suppress(OSError):
                conn.sendall(hello)
                while not over.is_set():
                    conn.sendall(answers)

        thread = threading.Thread(target=answer, daemon=True)
        thread.start()
        try:
            yield over
        finally:
            over.set()
            thread.join(5)


_SOUND = b'{"id":1,"bytes":4,"rate":1}\nxxxx'
_EMPTY = b'{"id":1,"rate":1}\n'
_CHUNK = b'{"id":1,"symbols":["a"],"frames":[1],"lead":0}\n'


@pytest.mark.parametrize(
    ("answers", "ask"),
    [
        (_SOUND, lambda client: list(client.spoken("a", "a voice"))),
        (_EMPTY, lambda client: list(client.spoken("a", "a voice"))),
        (_SOUND, lambda client: RemoteKokoro(client, "a voice").timed("a")),
        (_CHUNK, lambda client: RemoteKokoro(client, "a voice").timed("a")),
        (b'{"id":1,"frames":[1]}\n', lambda client: RemoteKokoro(client, "a voice").timed("a")),
        (b'{"id":1,"done":true}\n', lambda client: RemoteKokoro(client, "a voice").symbols("a")),
    ],
    ids=["speech", "no speech", "timed", "timed without sound", "half a chunk", "no symbols"],
)
def test_an_answer_without_end_or_sense_is_given_up(
    path: Path,
    monkeypatch: pytest.MonkeyPatch,
    answers: bytes,
    ask: Callable[[SpeechClient], object],
) -> None:
    monkeypatch.setattr(wire, "MAX_REPLY", 1000)
    with _answering(path, answers), _client(path) as client, pytest.raises(SpeechProcessError):
        ask(client)


@pytest.mark.parametrize("answers", [_SOUND, _EMPTY])
def test_a_cleaned_recording_that_does_not_end_is_not_waited_for(
    path: Path, answers: bytes
) -> None:
    sound = np.zeros(8, np.int16)
    with _answering(path, answers), _client(path) as client:
        assert cleaner(client)(sound) is sound


# --- hearing ------------------------------------------------------------------------------------


def test_a_recording_longer_than_a_message_arrives_whole(path: Path) -> None:
    heard: list[np.ndarray] = []
    models = Models(lambda samples: heard.append(samples) or " some words ")
    sound = np.arange(wire.MAX_BYTES, dtype=np.int16)  # two bytes each
    with serving(path, models.engine), _client(path) as client:
        assert RemoteEngine(client).hear(sound.tobytes()) == "some words"
    assert (heard[0] == sound).all()


class _Speech(VadModel):
    """Hears speech in every frame."""

    @override
    def speech_probability(self, frame: np.ndarray) -> float:
        return 1.0

    @override
    def reset(self) -> None:
        """Nothing is remembered."""


class _Awake:
    """A wake word heard in every frame."""

    @staticmethod
    def heard(_frame: np.ndarray) -> bool:
        return True

    @staticmethod
    def take_detection() -> None:
        return None


SOUND = np.full(1280, 9000, np.int16).tobytes()


def test_a_dictation_goes_on_when_the_process_comes_back(path: Path) -> None:
    models = Models(lambda samples: f"{len(samples)} heard", lambda _s: None, _Speech)
    with (
        _client(path) as client,
        serving(path, models.engine) as process,
        RemoteEngine(client).dictation(request=False) as listening,
    ):
        listening.add(SOUND * 5)
        listening.hear()
        process.close()
        with serving(path, models.engine):
            listening.add(SOUND * 5)
            listening.hear()
            assert listening.finish() == "12800 heard"
            assert listening.recording() == SOUND * 10


def test_a_long_dictation_waits_for_the_process_to_come_back(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_module, "RECENT_S", 0.1)
    models = Models(lambda samples: f"{len(samples)} heard", lambda _s: None, _Speech)
    with (
        _client(path) as client,
        contextlib.ExitStack() as opened,
        serving(path, models.engine) as process,
        RemoteEngine(client).dictation(request=False) as listening,
    ):
        settle(0.2)  # it began longer ago than a process is waited for
        process.close()
        back = threading.Timer(0.3, lambda: opened.enter_context(serving(path, models.engine)))
        back.start()
        listening.add(SOUND * 5)
        assert listening.finish() == "6400 heard"
        back.join()


def test_a_dictation_ends_when_the_process_stays_away(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_module, "COMING_S", 0.1)
    models = Models(lambda _s: "words", lambda _s: None, _Speech)
    with (
        _client(path) as client,
        serving(path, models.engine) as process,
        RemoteEngine(client).dictation(request=False) as listening,
    ):
        process.close()
        listening.add(SOUND)
        with pytest.raises(HearingError):
            listening.hear()


def test_what_is_closed_while_it_listens_does_not_begin_again(path: Path) -> None:
    began, let_go, made = threading.Event(), threading.Event(), list[int]()

    class Slow(_Awake):
        @staticmethod
        @override
        def heard(_frame: np.ndarray) -> bool:
            began.set()
            return let_go.wait(10)

    def wake() -> WakeWord:
        made.append(1)
        return cast("WakeWord", Slow())

    with (
        _client(path) as client,
        serving(path, Models(wake=wake).engine),
        ThreadPoolExecutor() as pool,
    ):
        with RemoteEngine(client).wake() as ear:
            heard = pool.submit(ear.heard, SOUND)
            assert began.wait(5)
        with pytest.raises(HearingError):
            heard.result(5)
        let_go.set()
        settle(0.3)
        assert made == [1]


def test_a_recording_that_nobody_waits_for_is_not_transcribed(path: Path) -> None:
    began, let_go, heard = threading.Event(), threading.Event(), list[int]()

    def transcribe(samples: np.ndarray) -> str:
        heard.append(len(samples))
        began.set()
        let_go.wait(10)
        return "words"

    models = Models(transcribe, lambda _s: None, _Speech)
    with _client(path) as client, serving(path, models.engine), ThreadPoolExecutor() as pool:
        engine = RemoteEngine(client)
        first = pool.submit(engine.hear, SOUND)
        assert began.wait(5)
        with engine.dictation(request=False) as listening:
            listening.add(SOUND * 5)
            waits = pool.submit(listening.finish)
            settle(0.4)
        with pytest.raises(HearingError):
            waits.result(5)
        assert engine.hearing() == "available", "no line has two that wait on it"
        settle(0.6)
        let_go.set()
        assert first.result(5) == "words"
        assert engine.hear(SOUND * 2) == "words"
    assert heard == [len(SOUND) // 2, len(SOUND)]


def test_the_wake_word_is_listened_for_through_every_restart(path: Path) -> None:
    models = Models(wake=lambda: cast("WakeWord", _Awake()))
    with _client(path) as client, contextlib.ExitStack() as opened:
        process = opened.enter_context(serving(path, models.engine))
        with RemoteEngine(client).wake() as ear:
            for _ in range(3):
                assert ear.heard(SOUND) == 0
                process.close()
                process = opened.enter_context(serving(path, models.engine))


@pytest.mark.parametrize("wanted", [True, False])
def test_the_noise_removal_is_loaded_only_when_it_is_wanted(
    path: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, wanted: bool
) -> None:
    # Without its model a recording is heard as it is, and the process never asks itself.
    asked: list[object] = []
    monkeypatch.setattr("jarvis_host.speechproc.engine.for_hearing", asked.append)
    monkeypatch.setattr("jarvis_host.speechproc.remote.shared", lambda *_: pytest.fail("itself"))
    monkeypatch.setattr("jarvis_host.audio.transcribe", lambda *_args, **_more: "some words")
    audio = AudioConfig(clean_speech=wanted)
    client = SpeechClient(Config(audio=audio, data_dir=tmp_path), "web", path)
    with serving(path), contextlib.closing(client):
        assert RemoteEngine(client).hear(SOUND) == "some words"
    assert asked == ([tmp_path] if wanted else [])


# --- it goes and comes --------------------------------------------------------------------------


def test_a_process_that_ends_mid_reply_is_said_at_once(path: Path, voice: _Voice) -> None:
    voice.free = False
    with serving(path) as process, _client(path) as client:
        pieces = client.spoken("one two", "a voice")
        voice.gate.release()
        next(pieces)
        process.close()
        began = time.monotonic()
        with pytest.raises(SpeechProcessError, match="ended during"):
            next(pieces)
        assert time.monotonic() - began < 1
        voice.gate.release()


def test_a_request_waits_for_a_process_that_is_starting(path: Path, voice: _Voice) -> None:
    del voice
    with _client(path) as client:
        thread, heard = _speaking(client, "hello")
        settle(0.2)
        with serving(path):
            thread.join(5)
        assert heard == ["hello"]


def test_a_process_lost_in_a_long_request_is_waited_for(
    path: Path, voice: _Voice, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_module, "RECENT_S", 0.2)
    voice.free = False
    with _client(path) as client:
        with serving(path) as process:
            pieces = client.spoken("one two", "a voice")
            voice.gate.release()
            next(pieces)
            settle(0.3)  # longer ago than a process is waited for
            process.close()
            with pytest.raises(SpeechProcessError):
                next(pieces)
            voice.gate.release()
        voice.free = True
        thread, heard = _speaking(client, "hello")
        settle(0.1)
        with serving(path):
            thread.join(5)
        assert heard == ["hello"]


def test_closing_a_client_ends_its_keeping(path: Path) -> None:
    ready = threading.Event()
    with serving(path):
        with _client(path) as client:
            keeper = client.keep([], ready.set)
            assert ready.wait(5)
        keeper.join(5)
        assert not keeper.is_alive()


def test_without_a_process_a_request_fails_at_once(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_module, "RECENT_S", 0.0)  # it was there long ago
    with _client(path) as client:
        engine = RemoteEngine(client)
        began = time.monotonic()
        with pytest.raises(SpeechProcessError, match="not running"):
            engine.speak("hello", "a voice")
        with pytest.raises(HearingError, match="not running"):
            engine.hear(b"xx")
        assert not engine.ready()
        assert engine.hearing() == "unavailable"
        assert time.monotonic() - began < 1


def test_the_voices_are_loaded_again_when_the_process_is_back(
    path: Path, voice: _Voice, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_module, "BACKOFF_S", (0.01, 0.05))
    back: list[int] = []
    with _client(path, "voice") as client:
        client.keep(["first"], lambda: back.append(len(voice.loads)))  # before there is one
        settle(0.05)
        for times in (1, 2):
            with serving(path):
                assert wait_until(lambda times=times: len(back) == times)
                if times == 1:
                    client.load("second")
        assert voice.loads == ["first", "second", "first", "second"]
        assert back == [1, 4]


def test_voices_lost_while_they_load_are_not_called_ready(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_module, "BACKOFF_S", (0.01, 0.05))
    loads: list[str] = []
    ready: list[int] = []
    closed = threading.Event()
    with _client(path) as client, serving(path) as first:

        def load(_bank: object, _cfg: Config, setting: str, *_: object) -> None:
            loads.append(setting)
            if len(loads) == 1:
                first.close()
                closed.set()

        monkeypatch.setattr("jarvis_host.speechproc.bank.VoiceBank.get", load)
        client.keep(["a voice"], lambda: ready.append(len(loads)))
        assert closed.wait(10)  # Its lock goes after its socket, and the next one needs both.
        with serving(path):
            assert wait_until(lambda: ready)
    assert ready == [2]


def _refusing(path: Path) -> Generator[None]:
    """Serve a process that refuses the first hello it gets and is gone."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as other:
        other.bind(str(path))
        other.listen()
        yield
        conn, _ = other.accept()
        with conn:
            conn.recv(wire.MAX_LINE)
            conn.sendall(b'{"error":"refused","message":"that is not a request"}\n')
    path.unlink()


def _no_sockets(monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    """Have the client's next socket not made."""
    failed = threading.Event()

    def full(*args: int) -> socket.socket:
        if not failed.is_set():
            failed.set()
            raise OSError(errno.EMFILE, "too many open files")
        return socket.socket(*args)

    stand_in = SimpleNamespace(**(vars(socket) | {"socket": full}))
    monkeypatch.setattr(client_module, "socket", stand_in)
    yield
    assert failed.wait(5)


@pytest.mark.parametrize("trouble", ["refused", "no socket"])
def test_the_voices_come_back_whatever_kept_them_away(
    path: Path, voice: _Voice, monkeypatch: pytest.MonkeyPatch, trouble: str
) -> None:
    # A process of another release refuses a setting it does not know until it is restarted too.
    monkeypatch.setattr(client_module, "BACKOFF_S", (0.01, 0.05))
    path.parent.mkdir()
    ready = threading.Event()
    away = _refusing(path) if trouble == "refused" else _no_sockets(monkeypatch)
    with _client(path) as client:
        next(away)
        client.keep(["a voice"], ready.set)
        with pytest.raises(StopIteration):
            next(away)
        with serving(path):
            assert ready.wait(5)
    assert voice.loads == ["a voice"]


def test_a_voice_that_does_not_load_keeps_no_other_back(path: Path, voice: _Voice) -> None:
    voice.missing.add("gone")
    ready = threading.Event()
    with serving(path), _client(path) as client:
        client.keep(["gone", "there"], ready.set)
        assert ready.wait(5)
    assert voice.loads == ["gone", "there"]


# --- the loaded voices ---------------------------------------------------------------------------


def test_the_voice_services_voice_stays_loaded_however_many_the_web_asks_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loads: list[str] = []

    def load(_data_dir: Path, setting: str, *_: object, **__: object) -> tuple[str, object]:
        loads.append(setting)
        return setting, None

    monkeypatch.setattr("jarvis_host.speechproc.bank.load_voice", load)
    bank = VoiceBank()
    jarvis, web = (SpeechEngine(Config(), lane, bank=bank) for lane in ("voice", "web"))
    web.load("kokoro:af_heart")
    jarvis.load("kokoro:af_heart")  # the same voice, which a web user had first
    for number in range(MAX_VOICES + 1):
        web.load(f"kokoro:af_heart*0.{number + 10}+af_bella*0.5")
    jarvis.load("kokoro:af_heart")
    assert len(loads) == MAX_VOICES + 2
    web.load("kokoro:af_heart*0.10+af_bella*0.5")  # the web's own oldest did go
    assert len(loads) == MAX_VOICES + 3


# --- the web server without the speech stack ----------------------------------------------------


def test_the_web_server_loads_no_speech_stack() -> None:
    code = (
        "import sys, jarvis_host.webchat.__main__\n"
        "from jarvis.config import Config\n"
        "from jarvis_host.webchat.speech import Speech\n"
        "Speech(Config()).can_speak()\n"
        "found = {m.split('.')[0] for m in sys.modules} & {'numpy', 'onnxruntime', 'piper_tts'}\n"
        "stack = ('audio.', 'voice.', 'kokoro', 'bluetts', 'pockettts', 'rvc')\n"
        "stack = tuple('jarvis_host.' + name for name in stack)\n"
        "found |= {m for m in sys.modules if m.startswith(stack)}\n"
        "print(sorted(found))"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]", done.stdout
