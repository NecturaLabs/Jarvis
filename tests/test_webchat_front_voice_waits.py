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
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest
from front_program import needs_program
from front_sides import get, post, serving
from gateway_client import Computer
from h2.events import DataReceived, ResponseReceived, StreamEnded, StreamReset
from h2.settings import SettingCodes
from test_webchat_front_gateway import streams
from test_webchat_front_voice import (
    BEGIN,
    LISTEN,
    LOUD,
    SECOND,
    STOP,
    VOICE,
    WAKE_LISTEN,
    Pair,
    computer,
    with_speech,
)
from waiting import wait_until
from wsproto.events import CloseConnection, TextMessage

from jarvis_host.speechproc import wire
from jarvis_host.webchat import front, front_speech
from jarvis_host.webchat.speech import SpeechBusyError, wav_bytes
from jarvis_host.webchat.usage import UsageStore

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from contextlib import AbstractContextManager

    from front_sides import Side
    from gateway_client import WebSocket

    from jarvis_host.audio.wake import WakeWord
    from jarvis_host.webchat.server import Site

pytestmark = needs_program
STREAMS = 30
REPLY = 12 << 20


@pytest.fixture
def pair(tmp_path: Path) -> Generator[Pair]:
    with serving(tmp_path / "rust", rust=True) as rust:
        yield with_speech(rust, tmp_path)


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
    """Whether the account has no place now for more of the same."""
    root = pair.side.site.root / "profiles" / pair.side.kept["tester profile"]
    if where == "voice":
        place: AbstractContextManager[object] = pair.speech.spoken(root, "Hello.")
    elif where == "wake":
        place = pair.speech.wake_session(root)
    else:
        place = pair.speech.dictation(root, request=False)
    try:
        with place:
            return False
    except SpeechBusyError:
        return True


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
        pair.speech.speaker = then(wav_bytes(LOUD * 400, 16000))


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


def test_who_is_signed_out_while_the_models_open_is_not_let_in(
    pair: Pair, slow: Slow, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened = pair.speech.engine
    assert opened
    real = opened.dictation

    def dictation(*, request: bool, stopped: Callable[[], bool]) -> object:
        slow()
        return real(request=request, stopped=stopped)

    monkeypatch.setattr(opened, "dictation", dictation)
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
    pair: Pair, slow: Slow, where: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(front_speech, "LEFT_S", 1.0)
    _makes_slow(pair, where, slow)
    if where == "voice":
        client = socket.create_connection(("127.0.0.1", pair.side.port), timeout=10)
        client.sendall(_speak(pair).encode())
        leaves: Callable[[], object] = client.close
    else:
        leaves = _talks(pair, where).abort
    assert slow.began.wait(5)
    if where == "voice":
        pair.speech.speaker = lambda _voice, _text: b"RIFF"  # what looks for the place is quick
    assert _is_taken(pair, where)
    leaves()
    time.sleep(0.5)
    assert _is_taken(pair, where), "nobody has more work going than places"
    # The voice itself is still in use by the work that was left behind.
    slow.let_go.wait(1.5)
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


def test_replies_nobody_reads_hold_one_place_and_little_memory(
    tmp_path: Path, pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    pair.speech.speaker = lambda _voice, _text: wav_bytes(os.urandom(1024) * (REPLY >> 10), 24000)
    started: list[front.FrontServer] = []
    serve = front.serve_https

    def noted(*given: object) -> front.FrontServer:
        started.append(serve(*given))  # ty: ignore[invalid-argument-type] - as they were given
        return started[-1]

    monkeypatch.setattr(front, "serve_https", noted)
    body = json.dumps({"text": "Hello."}).encode()
    said: dict[int, str] = {}
    ended: set[int] = set()
    with streams(pair.side, tmp_path / "tls") as (connection, client, port):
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

        before = held_memory(started[0].pid)
        for _ in range(STREAMS):
            stream = connection.get_next_available_stream_id()
            connection.send_headers(
                stream,
                _asks_to_speak(pair, port, len(body)),
            )
            connection.send_data(stream, body, end_stream=True)
            client.sendall(connection.data_to_send())
            end = time.monotonic() + 10
            while stream not in said and time.monotonic() < end:
                pump()
        assert sorted(said.values()) == ["200"] + ["429"] * (STREAMS - 1)
        grown = held_memory(started[0].pid) - before
        assert grown < 12, f"{grown} MiB held for a reply of {REPLY >> 20} that nobody reads"
        assert _is_taken(pair, "voice")
        client.close()
        assert wait_until(lambda: not _is_taken(pair, "voice"), 5)


SERVER = """
import json, socket, sys, time
from dataclasses import replace
from pathlib import Path
import front_sides
from front_sides import serving
from test_webchat_front_voice import with_speech

root = Path(sys.argv[1])
taken = socket.socket(fileno=int(sys.argv[2]))

class Front(front_sides.FrontServer):
    def __init__(self, program, server, _own):
        address = "http://127.0.0.1:%d" % taken.getsockname()[1]
        server.site = replace(server.site, loopback=address)
        super().__init__(program, server, [taken])

front_sides.FrontServer = Front

def speaks(_voice, _text):
    print("speaks", flush=True)
    time.sleep(60)

with serving(root, rust=True) as side:
    pair = with_speech(side, root)
    pair.speech.speaker = speaks
    kept = {name: side.kept[f"tester {name}"] for name in ("computer", "profile")}
    print(json.dumps(kept), flush=True)
    sys.stdin.read()
"""


@pytest.mark.timeout(90)
def test_nobody_waits_long_for_a_python_server_that_is_stopped(tmp_path: Path) -> None:
    """Not one that ended, which closes its sockets: one that holds them and does nothing."""

    def says(port: int, request: str) -> tuple[bytes, float]:
        began = time.monotonic()
        with socket.create_connection(("127.0.0.1", port), timeout=60) as client:
            client.sendall(request.encode())
            return client.recv(1 << 16), time.monotonic() - began

    with (
        socket.create_server(("127.0.0.1", 0)) as taken,
        subprocess.Popen(
            [sys.executable, "-c", SERVER, str(tmp_path), str(taken.fileno())],
            pass_fds=[taken.fileno()],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            env=os.environ | {"PYTHONPATH": str(Path(__file__).parent)},
            text=True,
        ) as python,
        ThreadPoolExecutor() as others,
        contextlib.ExitStack() as open_ones,
    ):
        assert python.stdout
        try:
            at = json.loads(python.stdout.readline())
            port, bearer = taken.getsockname()[1], f"Authorization: Bearer {at['computer']}\r\n"
            client = Computer(f"http://127.0.0.1:{port}", at["computer"])
            listens, waits = client.socket(LISTEN), client.socket(WAKE_LISTEN)
            for ws in (listens, waits):
                open_ones.enter_context(contextlib.closing(ws)).receive()
            waits.send_json(BEGIN)
            side = cast("Side", SimpleNamespace(port=port, kept={}))
            speaks = others.submit(says, port, post(VOICE, {"text": "Hi."}, extra=bearer)(side))
            assert python.stdout.readline() == "speaks\n"
            python.send_signal(signal.SIGSTOP)
            for ws in (listens, waits):
                ws.send_bytes(LOUD * SECOND)
            model = others.submit(says, port, get("/gateway/v1/vad/model", extra=bearer)(side))
            opens = others.submit(client.socket, LISTEN, timeout_s=60)
            ends = [others.submit(_rest, ws, 60) for ws in (listens, waits)]
            for end in ends:
                told, why, after = end.result()
                assert (told, why) == ([], "stopped listening")
                assert 28 < after < 35
            assert open_ones.enter_context(contextlib.closing(opens.result())).status == 503
            assert model.result()[0].startswith(b"HTTP/1.1 503 ")
            assert model.result()[1] < 35
            assert not speaks.done()
            usage = UsageStore(tmp_path / "usage.sqlite3")
            usage.pause(at["profile"], paused=True, actor="the owner")
            assert speaks.result(timeout=4)[0].startswith(b"HTTP/1.1 403 ")
        finally:
            python.send_signal(signal.SIGCONT)
            python.communicate("")


@pytest.mark.parametrize("limits", [(2, 2), (20, 3)])
def test_no_more_texts_are_taken_at_once_than_requests_or_three_of_an_account(
    tmp_path: Path, pair: Pair, slow: Slow, monkeypatch: pytest.MonkeyPatch, limits: tuple[int, int]
) -> None:
    """A connection has 32 streams, and a text takes threads until its account has a place."""
    requests, most = limits
    monkeypatch.setattr(front, "MAX_CONNECTIONS", requests)
    asked: list[int] = []
    tells = front.ANSWERS["voice"]

    def voice(site: Site, question: dict[str, object]) -> object:
        asked.append(1)
        slow()
        return tells(site, question)

    monkeypatch.setitem(front.ANSWERS, "voice", voice)
    body = json.dumps({"text": "Hello."}).encode()
    with streams(pair.side, tmp_path / "tls") as (connection, client, port):
        for _ in range(12):
            stream = connection.get_next_available_stream_id()
            connection.send_headers(stream, _asks_to_speak(pair, port, len(body)))
            connection.send_data(stream, body, end_stream=True)
        client.sendall(connection.data_to_send())
        statuses, told = Counter[bytes](), b""
        client.settimeout(5)
        with contextlib.suppress(TimeoutError):  # or the rest waits, which fails below
            while told.count(b"The server is busy") < 12 - most:
                for event in connection.receive_data(client.recv(1 << 20)):
                    if isinstance(event, ResponseReceived):
                        statuses[dict(event.headers or ())[b":status"]] += 1
                    elif isinstance(event, DataReceived):
                        told += event.data
        wait_until(lambda: len(asked) >= most, 5)  # their answers and these come in any order
        taken = len(asked)
        slow.let_go.set()
    assert statuses == {b"503": 12 - most}
    assert told.count(b"The server is busy. Try again shortly.") == 12 - most
    assert taken == most


def test_a_reply_arrives_whole_and_its_place_is_free_again(pair: Pair) -> None:
    whole = wav_bytes(os.urandom(1024) * 3000, 24000)
    pair.speech.speaker = lambda _voice, _text: whole
    for _ in range(2):
        reply = pair.side.send(_speak(pair))
        head, _, body = reply.partition(b"\r\n\r\n")
        assert f"Content-Length: {len(whole)}".encode() in head
        assert body == whole
        assert wait_until(lambda: not _is_taken(pair, "voice"), 5)


def _workers() -> int:
    return sum(thread.name == "jarvis-web-speech" for thread in threading.enumerate())


def _open_files() -> int:
    return len(list(Path("/proc/self/fd").iterdir()))


def test_what_is_left_behind_does_not_pile_up(
    pair: Pair, slow: Slow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A recording is worked on for long, and its client and others come and leave meanwhile."""
    monkeypatch.setattr(front_speech, "LEFT_S", 0.5)
    transcribed: list[int] = []

    def transcribe(samples: object) -> str:
        transcribed.append(1)
        slow(samples)
        return "play some jazz"

    def says(who: str) -> None:
        with computer(pair, who).socket(LISTEN) as ws:
            assert ws.receive() == {"type": "ready"}
            ws.send_bytes(LOUD * 2 * SECOND)
            ws.send_json(STOP)
            assert wait_until(lambda: _workers() >= len(transcribed), 5)
            time.sleep(0.2)
            ws.abort()

    pair.models.transcribe = transcribe
    says("tester")
    assert slow.began.is_set()
    assert wait_until(lambda: not _is_taken(pair, "words"), 5), "its place is free again"
    before = _open_files()
    for _ in range(3):
        with computer(pair).socket(LISTEN) as ws:
            assert ws.status == 429, "one of its recordings is still worked on"
        says("owner")
        assert wait_until(lambda: _workers() == 1, 5), "who waits for the model stops waiting"
    assert _open_files() <= before + 2
    slow.let_go.set()
    assert wait_until(lambda: _workers() == 0, 5)
    assert transcribed == [1], "nobody waited for the others"
    with computer(pair).socket(LISTEN) as ws:
        ws.receive()
        ws.send_bytes(LOUD * 2 * SECOND)
        ws.send_json(STOP)
        assert '"final"' in "".join(_rest(ws, 5)[0])


def test_only_a_few_of_all_accounts_are_left_behind(
    slow: Slow, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(front_speech, "LEFT_S", 0.05)
    accounts = [str(number) for number in range(front_speech.MOST_LEFT)]
    with contextlib.ExitStack() as opened:

        def work(kind: str, account: str) -> front_speech.Work:
            ours, theirs = socket.socketpair()
            opened.enter_context(ours)
            theirs.close()  # nobody waits for it
            return front_speech.Work(ours, kind, account)

        begun = work("wake", accounts[0])
        assert begun.do(lambda: 1) == 1
        for account in accounts:
            with pytest.raises(wire.ClosedError):
                work("wake", account).do(slow)
        for account in (accounts[0], "one more"):
            with pytest.raises(SpeechBusyError):
                work("wake", account).do(lambda: 2)
        assert begun.do(lambda: 3) == 3, "what is under way goes on"
        assert work("speak", accounts[0]).do(lambda: 4) == 4
        slow.let_go.set()
        assert wait_until(lambda: _workers() == 0, 5)
        assert work("wake", "one more").do(lambda: 5) == 5


def test_work_nobody_waits_for_is_ended_late_or_left_behind(
    slow: Slow, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(front_speech, "LEFT_S", 0.3)
    ours, theirs = socket.socketpair()
    with ours, theirs:
        work = front_speech.Work(ours, "speak", "one")
        assert work.do(lambda: 7) == 7
        with pytest.raises(ValueError, match="no number"):
            work.do(lambda: int("no number"))
        ended = threading.Event()

        @contextlib.contextmanager
        def opening() -> Generator[str]:
            slow()
            try:
                yield "opened"
            finally:
                ended.set()

        assert not work.is_over()
        theirs.close()
        assert work.is_over()
        assert work.do(lambda: 8) == 8  # quick enough to end by itself
        began = time.monotonic()
        with pytest.raises(wire.ClosedError), work.entered(opening()):
            pass
        assert 0.3 <= time.monotonic() - began < 2
        assert not ended.is_set()
        slow.let_go.set()
        assert ended.wait(5), "what opened too late is closed again"
