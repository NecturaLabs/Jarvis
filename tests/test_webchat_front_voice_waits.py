"""The terminal client's voice when the models or a client are slow, hang or leave."""

import contextlib
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest
from front_server import needs_program
from front_sides import post
from h2.events import DataReceived, ResponseReceived, StreamEnded, StreamReset
from h2.settings import SettingCodes
from test_webchat_front_gateway import another, streams
from test_webchat_front_voice import (
    BEGIN,
    LISTEN,
    LOUD,
    SECOND,
    STOP,
    VOICE,
    WAKE_LISTEN,
    computer,
    signed_in,
    voices,
)
from waiting import wait_until
from wsproto.events import CloseConnection, TextMessage

from jarvis_host.webchat.speech import wav_bytes

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from gateway_client import WebSocket
    from speech_sides import Pair

    from jarvis_host.audio.wake import WakeWord
    from jarvis_host.voice.parts import VadModel

pytestmark = needs_program
STREAMS = 30
REPLY = 12 << 20


@pytest.fixture
def pair(tmp_path: Path) -> Generator[Pair]:
    with signed_in(tmp_path / "site", voices(tmp_path / "data")) as made:
        yield made


class Slow:
    """Work of a model that goes on until it is let go."""

    def __init__(self) -> None:
        self.began, self.let_go = threading.Event(), threading.Event()

    def __call__(self, *_given: object) -> None:
        self.began.set()
        self.let_go.wait(60)


@pytest.fixture
def slow() -> Generator[Slow]:
    work = Slow()
    yield work
    work.let_go.set()


def test_a_start_that_fails_ends_at_once(pair: Pair, tmp_path: Path) -> None:
    """What speech has begun by then does not hold it up: systemd starts it again once it ended."""
    server = pair.side.server
    server.stop()
    server.knows["accounts"]["certificates"] = str(tmp_path / "none")
    began = time.monotonic()
    with pytest.raises(RuntimeError, match="no-certificate-authorities"):
        server.start()
    assert time.monotonic() - began < 15


def _rest(ws: WebSocket, within: float) -> tuple[list[str], object, float]:
    """What a socket still says, how it ends, and after how long."""
    began, told = time.monotonic(), list[str]()
    while (left := began + within - time.monotonic()) > 0:
        try:
            event = ws.next(timeout_s=left)
        except TimeoutError:
            break
        except OSError:
            return told, "gone", time.monotonic() - began
        if isinstance(event, CloseConnection):
            return told, event.reason, time.monotonic() - began
        if isinstance(event, TextMessage):
            told.append(event.data)
    return told, "still open", within


def _sign_out(pair: Pair) -> None:
    profile = pair.side.kept["tester profile"]
    pair.side.site.usage_store().pause(profile, paused=True, actor="the owner")


def _speak(pair: Pair) -> str:
    bearer = f"Authorization: Bearer {pair.side.kept['tester computer']}\r\n"
    return post(VOICE, {"text": "Hello."}, extra=bearer)(pair.side)


def _is_taken(pair: Pair, where: str) -> bool:
    """Whether the account has no place now for more of the same; what looks for it is quick."""
    if where == "voice":
        speaks, pair.voices.speak = pair.voices.speak, lambda *_given: (LOUD, 16000)
        try:
            return pair.side.send(_speak(pair)).startswith(b"HTTP/1.1 429 ")
        finally:
            pair.voices.speak = speaks
    with computer(pair).socket(WAKE_LISTEN if where == "wake" else LISTEN) as ws:
        return ws.status == 429


def _makes_slow(pair: Pair, where: str, slow: Slow) -> None:
    def then[T](done: T) -> Callable[..., T]:
        def work(*_given: object) -> T:
            slow()
            return done

        return work

    if where == "words":
        pair.models.live_words = then("a private sentence")
    elif where == "final":
        pair.models.transcribe = then("a private sentence")
    elif where == "wake":

        class Ear:
            heard = staticmethod(then(done=True))
            take_detection = staticmethod(lambda: None)

        pair.models.wake = lambda: cast("WakeWord", Ear())
    else:
        pair.voices.speak = then((LOUD * 400, 16000))


def _talks(pair: Pair, where: str) -> WebSocket:
    """Begin what has the model work at `where`."""
    ws = computer(pair).socket(WAKE_LISTEN if where == "wake" else LISTEN)
    ws.receive()
    if where == "wake":
        ws.send_json(BEGIN)
    ws.send_bytes(LOUD * 2 * SECOND)
    if where == "final":
        ws.send_json(cast("dict[str, str]", STOP))
    return ws


@pytest.mark.parametrize("where", ["words", "final", "wake"])
def test_who_is_signed_out_while_a_model_works_hears_nothing_of_it(
    pair: Pair, slow: Slow, where: str
) -> None:
    _makes_slow(pair, where, slow)
    with contextlib.closing(_talks(pair, where)) as ws:
        assert slow.began.wait(5)
        _sign_out(pair)
        told, ended, after = _rest(ws, 10)
    assert ended == "signed out"
    assert after < 4
    assert "private" not in "".join(told)
    assert '"wake"' not in "".join(told)


def test_who_is_signed_out_while_the_models_open_is_not_let_in(pair: Pair, slow: Slow) -> None:
    vad = pair.models.vad
    assert vad

    def opens() -> VadModel:
        slow()
        return vad()

    pair.models.vad = opens
    asked: list[int] = []

    def asks() -> None:
        ws = computer(pair).socket(LISTEN, timeout_s=20)
        asked.append(ws.status)
        ws.close()

    thread = threading.Thread(target=asks)
    thread.start()
    assert slow.began.wait(5)
    _sign_out(pair)
    slow.let_go.set()
    thread.join(10)
    assert asked == [403]


def test_who_is_signed_out_while_a_text_is_spoken_gets_no_sound(pair: Pair, slow: Slow) -> None:
    _makes_slow(pair, "voice", slow)
    with socket.create_connection(("127.0.0.1", pair.side.port), timeout=10) as client:
        client.sendall(_speak(pair).encode())
        assert slow.began.wait(5)
        _sign_out(pair)
        reply = client.recv(1 << 16)
    assert reply.startswith(b"HTTP/1.1 403 ")
    assert b"RIFF" not in reply


@pytest.mark.parametrize("where", ["words", "final", "wake", "voice"])
def test_a_client_that_leaves_while_a_model_hangs_gives_its_place_back(
    pair: Pair, slow: Slow, where: str
) -> None:
    _makes_slow(pair, where, slow)
    if where == "voice":
        client = socket.create_connection(("127.0.0.1", pair.side.port), timeout=10)
        client.sendall(_speak(pair).encode())
        leaves: Callable[[], object] = client.close
    else:
        leaves = _talks(pair, where).abort
    assert slow.began.wait(5)
    assert _is_taken(pair, where)
    leaves()
    time.sleep(0.5)
    assert _is_taken(pair, where), "nobody has more work going than places"
    slow.let_go.set()
    assert wait_until(lambda: not _is_taken(pair, where), 5)


def held_memory(pid: int) -> int:
    words = Path(f"/proc/{pid}/smaps_rollup").read_text(encoding="ascii")
    return int(re.findall(r"^Pss:\s+(\d+) kB", words, re.MULTILINE)[0]) >> 10


def _asks_to_speak(pair: Pair, port: int, size: int) -> list[tuple[str, str]]:
    return [
        (":method", "POST"),
        (":scheme", "https"),
        (":authority", f"127.0.0.1:{port}"),
        (":path", VOICE),
        ("authorization", f"Bearer {pair.side.kept['tester computer']}"),
        ("content-type", "application/json"),
        ("content-length", str(size)),
    ]


def _is_spoken(pair: Pair, tls: Path, port: int) -> bool:
    """Whether the server on `port` speaks a text for the account."""
    body = json.dumps({"text": "Hello."}).encode()
    with another(tls, port) as (connection, client):
        stream = connection.get_next_available_stream_id()
        connection.send_headers(stream, _asks_to_speak(pair, port, len(body)))
        connection.send_data(stream, body, end_stream=True)
        client.sendall(connection.data_to_send())
        while True:
            for event in connection.receive_data(client.recv(1 << 20)):
                if isinstance(event, ResponseReceived):
                    return dict(event.headers or ())[b":status"] == b"200"


def test_replies_nobody_reads_hold_one_place_and_little_memory(tmp_path: Path, pair: Pair) -> None:
    pair.voices.speak = lambda _voice, _text: (os.urandom(1024) * (REPLY >> 10), 24000)
    body = json.dumps({"text": "Hello."}).encode()
    said: dict[int, str] = {}
    ended: set[int] = set()
    with streams(pair.side, tmp_path / "tls") as (connection, client, server):
        client.settimeout(0.2)
        connection.update_settings({SettingCodes.INITIAL_WINDOW_SIZE: 1})
        client.sendall(connection.data_to_send())

        def pump() -> None:
            with contextlib.suppress(TimeoutError):
                for event in connection.receive_data(client.recv(1 << 20)):
                    if isinstance(event, ResponseReceived):
                        said[event.stream_id] = dict(event.headers or ())[b":status"].decode()
                    elif isinstance(event, StreamEnded | StreamReset):
                        ended.add(event.stream_id)
            client.sendall(connection.data_to_send())

        before = held_memory(server.pid)
        for _ in range(STREAMS):
            stream = connection.get_next_available_stream_id()
            connection.send_headers(
                stream,
                _asks_to_speak(pair, server.port, len(body)),
            )
            connection.send_data(stream, body, end_stream=True)
            client.sendall(connection.data_to_send())
            end = time.monotonic() + 10
            while stream not in said and time.monotonic() < end:
                pump()
        assert sorted(said.values()) == ["200"] + ["429"] * (STREAMS - 1)
        grown = held_memory(server.pid) - before
        assert grown < (REPLY >> 20) + 12, (
            f"{grown} MiB held for a reply of {REPLY >> 20} that nobody reads"
        )
        pair.voices.speak = lambda _voice, _text: (LOUD, 16000)
        client.close()

        assert wait_until(lambda: _is_spoken(pair, tmp_path / "tls", server.port), 5)


SERVICE = """
import sys, time
from pathlib import Path
from test_webchat_front_voice import voices
from jarvis_host.speechproc.server import SpeechProcess

def speaks(_voice, _text):
    print("speaks", flush=True)
    time.sleep(60)

given = voices(Path(sys.argv[2]))
given.speak = speaks
process = SpeechProcess(Path(sys.argv[1]), given.engine)
process.start()
print("ready", flush=True)
process.serve()
"""


@pytest.mark.timeout(90)
def test_nobody_waits_long_for_a_speech_process_that_is_stopped(tmp_path: Path) -> None:
    """Not one that ended, which closes its sockets: one that holds them and does nothing."""

    def says(port: int, request: str) -> tuple[bytes, float]:
        began = time.monotonic()
        with socket.create_connection(("127.0.0.1", port), timeout=60) as client:
            client.sendall(request.encode())
            return client.recv(1 << 16), time.monotonic() - began

    with (
        signed_in(tmp_path / "site", voices(tmp_path / "data")) as pair,
        contextlib.ExitStack() as open_ones,
    ):
        pair.process.close()
        with (
            subprocess.Popen(
                [sys.executable, "-c", SERVICE, str(pair.process.path), str(tmp_path / "data")],
                stdout=subprocess.PIPE,
                env=os.environ | {"PYTHONPATH": str(Path(__file__).parent)},
                text=True,
            ) as service,
            ThreadPoolExecutor() as others,
        ):
            assert service.stdout
            try:
                assert service.stdout.readline() == "ready\n"
                port, client = pair.side.port, computer(pair)
                listens, waits = client.socket(LISTEN), client.socket(WAKE_LISTEN)
                for ws in (listens, waits):
                    open_ones.enter_context(contextlib.closing(ws)).receive()
                waits.send_json(BEGIN)
                speaks = others.submit(says, port, _speak(pair))
                assert service.stdout.readline() == "speaks\n"
                service.send_signal(signal.SIGSTOP)
                for ws in (listens, waits):
                    ws.send_bytes(LOUD * SECOND)
                opens = others.submit(computer(pair, "owner").socket, LISTEN, timeout_s=60)
                ends = [others.submit(_rest, ws, 60) for ws in (listens, waits)]
                for end, words in zip(
                    ends, ("make out that recording", "stopped listening for its"), strict=True
                ):
                    told, _why, after = end.result()
                    assert words in "".join(told)
                    assert 18 < after < 26
                assert open_ones.enter_context(contextlib.closing(opens.result())).status == 503
                assert speaks.result()[0].startswith(b"HTTP/1.1 503 ")
                assert speaks.result()[1] < 26
            finally:
                service.send_signal(signal.SIGCONT)
                service.kill()


def test_of_many_texts_at_once_an_account_has_one_spoken(
    tmp_path: Path, pair: Pair, slow: Slow
) -> None:
    """A connection has 32 streams, and the others are told so at once."""
    _makes_slow(pair, "voice", slow)
    body = json.dumps({"text": "Hello."}).encode()
    with streams(pair.side, tmp_path / "tls") as (connection, client, server):
        for _ in range(12):
            stream = connection.get_next_available_stream_id()
            connection.send_headers(stream, _asks_to_speak(pair, server.port, len(body)))
            connection.send_data(stream, body, end_stream=True)
        client.sendall(connection.data_to_send())
        statuses, told = Counter[bytes](), b""
        client.settimeout(5)
        with contextlib.suppress(TimeoutError):  # or the rest waits, which fails below
            while statuses.total() < 11:
                for event in connection.receive_data(client.recv(1 << 20)):
                    if isinstance(event, ResponseReceived):
                        statuses[dict(event.headers or ())[b":status"]] += 1
                    elif isinstance(event, DataReceived):
                        told += event.data
        assert statuses.total() == 11
        assert set(statuses) <= {b"429", b"503"}
        assert slow.began.wait(5)
        assert len(pair.spoken) == 1
        assert b"Jarvis is already speaking a reply for you." in told or b"is busy" in told
        slow.let_go.set()


def test_a_reply_arrives_whole_and_its_place_is_free_again(pair: Pair) -> None:
    sound = os.urandom(1024) * 3000
    whole = wav_bytes(sound, 24000)
    pair.voices.speak = lambda _voice, _text: (sound, 24000)
    for _ in range(2):
        reply = pair.side.send(_speak(pair))
        head, _, body = reply.partition(b"\r\n\r\n")
        assert f"Content-Length: {len(whole)}".encode() in head
        assert body == whole
        assert wait_until(lambda: not _is_taken(pair, "voice"), 5)
