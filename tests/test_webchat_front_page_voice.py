"""The page's own voice through the Rust program, beside the Python server's own."""

import base64
import contextlib
import json
import os
import re
import socket
import threading
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, NoReturn, cast

import pytest
from front_program import needs_program
from front_sides import PAGE, SITE, get, post, serving
from gateway_client import WebSocket
from h2.events import ResponseReceived
from h2.exceptions import StreamClosedError
from h2.settings import SettingCodes
from test_webchat_front_gateway import streams
from test_webchat_front_voice import (
    BEGIN,
    DICTATIONS,
    DIGEST,
    LOUD,
    MODEL,
    NAME,
    PING,
    SECOND,
    STOP,
    WAKES,
    Pair,
    act_out,
    settle_down,
    until_it_ends,
    with_speech,
)
from test_webchat_front_voice_waits import Slow, held_memory, slow
from waiting import wait_until

from jarvis_host.audio.base import RATE
from jarvis_host.audioerror import HearingError
from jarvis_host.webchat import front, front_speech, maintenance
from jarvis_host.webchat.speech import (
    Speech,
    SpeechBusyError,
    SpeechError,
    StreamSpeaker,
    speech_folder,
    wav_bytes,
)
from jarvis_host.webchat.store import Chats

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

    from front_sides import Side
    from h2.connection import H2Connection
    from wsproto.events import CloseConnection

    from jarvis_host.webchat.speech import Worker

pytestmark = needs_program
__all__ = ["slow"]  # a fixture of another file
LISTEN, WAKE_LISTEN = "/api/listen", "/api/wake-listen"
SPEAK, TRANSCRIBE, SAMPLE = "/api/speak", "/api/transcribe", "/api/voice-preview"
ADDRESSES = (LISTEN, SPEAK, TRANSCRIBE, SAMPLE, "/api/wake", "/api/vad/model")
CHAT, OTHER = "c" * 32, "e" * 32
CLIP = re.compile(rb'"clip": "([0-9a-f]{32})"')
SAID = "One thing. Another thing. A third."
OF_PAGE = f"Origin: {SITE}\r\nContent-Type: audio/wav\r\n"
RECORDING = wav_bytes(LOUD * 2 * SECOND, RATE)


def _root(side: Side, who: str = "tester") -> Path:
    return side.site.root / "profiles" / side.kept[f"{who} profile"]


def _of_page(side: Side) -> list[bytes]:
    """What the program left to Python of the page's voice."""
    return [head for head in side.handed_on if any(path.encode() in head for path in ADDRESSES)]


@pytest.fixture
def pairs(tmp_path: Path) -> Generator[tuple[Pair, Pair]]:
    with (
        serving(tmp_path / "python", rust=False) as python,
        serving(tmp_path / "rust", rust=True) as rust,
    ):
        both = with_speech(python, tmp_path), with_speech(rust, tmp_path)
        for pair in both:
            chats = Chats(_root(pair.side) / "chat.sqlite3")
            chats.add(CHAT, "Two", "Say it.", SAID, 1)
            chats.add(CHAT, "Two", "Again.", "A second reply.", 2)
            Chats(_root(pair.side, "owner") / "chat.sqlite3").add(OTHER, "Mine", "Hi.", "Mine.", 1)
        yield both
        assert not _of_page(rust)


@pytest.fixture
def pair(pairs: tuple[Pair, Pair]) -> Pair:
    return pairs[1]


def _send(side: Side, request: bytes, *, halfway: bool = False) -> bytes:
    with socket.create_connection(("127.0.0.1", side.port), timeout=30) as client:
        client.sendall(request)
        if halfway:
            client.shutdown(socket.SHUT_WR)
        reply = b""
        while part := client.recv(1 << 20):
            reply += part
    return reply


def _recording(side: Side, who: str, data: bytes = RECORDING, head: str = OF_PAGE) -> bytes:
    length = f"Content-Length: {len(data)}\r\n" if data else ""
    request = get(TRANSCRIBE, who, extra=head + length)(side).encode()
    return request.replace(b"GET", b"POST", 1) + data


def _whole(reply: bytes) -> str:
    """A reply without what differs between runs: the ID of a clip, and how it is cut."""
    head, _, body = reply.partition(b"\r\n\r\n")
    if b"chunked" in head:
        whole = b""
        while True:
            size, _, body = body.partition(b"\r\n")
            if not (count := int(size, 16)):
                assert body == b"\r\n"
                break
            whole, body = whole + body[:count], body[count + 2 :]
        body = whole
    words = (head + b"\r\n\r\n" + body).decode("latin-1")
    words = re.sub(r"\r\nDate: [^\r]*", "", words)
    return re.sub(r'"clip": "[0-9a-f]{32}"', '"clip": CLIP', words)


def _alike(pairs: tuple[Pair, Pair], step: Callable[[Side], bytes | str], what: object) -> str:
    replies = []
    for pair in pairs:
        request = step(pair.side)
        request = request.encode() if isinstance(request, str) else request
        replies.append(_whole(_send(pair.side, request)))
    assert replies[1] == replies[0], what
    return replies[1]


def _status(reply: str) -> int:
    return int(reply.split()[1])


HANDSHAKE = (
    "Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
    "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
)


def _asked() -> dict[str, Callable[[str], Callable[[Side], bytes | str]]]:
    """Each request there is of these addresses, good ones and bad ones, by who asks."""
    asked: dict[str, Callable[[str], Callable[[Side], bytes | str]]] = {}
    ours = f"Origin: {SITE}\r\n"
    for path in ("/api/wake", "/api/vad/model"):
        for query in ("", "?a=1"):
            asked[f"{path}{query}"] = lambda who, target=path + query: get(target, who)
        asked[f"{path} opened"] = lambda who, path=path: get(
            path, who, extra="Sec-Fetch-Mode: navigate\r\n"
        )
        asked[f"{path} from the page"] = lambda who, path=path: get(
            path, who, extra=f"Origin: {PAGE}\r\n"
        )
    for query in (
        *("", "?voice=", "?voice=a&voice=b", "?a=1&b=2&c=3&d=4&voice=x", "?voice"),
        *("?voice=kokoro:af_heart", "?voice=bluetts:none", "?voice=%C3%A9%00%22"),
    ):
        asked[SAMPLE + query] = lambda who, query=query: get(SAMPLE + query, who)
    for path in (LISTEN, WAKE_LISTEN):
        for name, extra in {
            "no origin": HANDSHAKE,
            "another origin": f"Origin: {SITE}.evil\r\n{HANDSHAKE}",
            "twice an origin": ours * 2 + HANDSHAKE,
            "no handshake": ours,
            "no handshake of the page": f"Origin: {PAGE}\r\n",
            "a short key": ours + HANDSHAKE.replace("dGhl", ""),
            "another version": ours + HANDSHAKE.replace("13", "12"),
            "no upgrade": ours + HANDSHAKE.replace("Connection: Upgrade", "Connection: close"),
        }.items():
            asked[f"{path} {name}"] = lambda who, path=path, extra=extra: get(
                path, who, extra=extra
            )
    for body in (
        *("{", "[]", "null", '"a"', "{}", '{"chat": 5}'),
        *({"chat": CHAT}, {"chat": CHAT, "turn": 9}, {"chat": CHAT, "turn": -1}),
        *({"chat": CHAT, "turn": True}, {"chat": CHAT, "turn": 0.0}, {"chat": CHAT, "turn": 1e30}),
        *({"chat": CHAT, "turn": 2**70}, {"chat": OTHER, "turn": 0}, {"chat": "x", "turn": 0}),
        *({"chat": CHAT, "request": None, "turn": 0}, {"chat": CHAT, "request": "", "turn": 0}),
        *({"chat": CHAT, "request": "legacy-2"}, {"chat": CHAT, "request": "legacy-3"}),
        *({"chat": CHAT, "turn": 0}, {"chat": CHAT, "turn": 0, "stream": 1}),
        {"chat": CHAT, "turn": 1, "stream": True},
        {"chat": CHAT, "turn": 1, "stream": True, "audio": "opus"},
        *(
            {"chat": CHAT, "turn": 1, "stream": stream, "audio": audio}
            for audio in ("mp3", None, 1, ["opus"])
            for stream in (True, False)
        ),
    ):
        asked[f"{SPEAK} {body}"] = lambda who, body=body: post(SPEAK, body, who)
    asked[f"{SPEAK} from the page"] = lambda who: post(
        SPEAK, {"chat": CHAT, "turn": 0}, who, origin=PAGE
    )
    empty = f"{OF_PAGE}Content-Length: 0\r\n"
    for name, (data, head) in {
        "a recording": (RECORDING, OF_PAGE),
        "a small one": (wav_bytes(LOUD * 5, RATE), OF_PAGE),
        "its kind has more": (RECORDING, OF_PAGE.replace("audio/wav", "Audio/WAV; codecs=1")),
        "no kind": (RECORDING, f"Origin: {SITE}\r\n"),
        "another kind": (RECORDING, OF_PAGE.replace("audio/wav", "application/json")),
        "no sound": (b"", empty),
        "no recording": (b"RIFF" * 9, OF_PAGE),
        "a cut head": (RECORDING[:30], OF_PAGE),
        "too short": (wav_bytes(LOUD, RATE), OF_PAGE),
        "another rate": (wav_bytes(LOUD * 9, 8000), OF_PAGE),
        "no length": (b"", OF_PAGE),
        "from the page": (RECORDING, OF_PAGE.replace(SITE, PAGE)),
    }.items():
        asked[f"{TRANSCRIBE} {name}"] = lambda who, data=data, head=head: (
            lambda side: _recording(side, who, data, head)
        )
    return asked


# Python reads this itself for now, as every request of the page with such a head.
LEFT = f"{TRANSCRIBE} no length"


def test_every_answer_is_the_same_whoever_asks(
    pairs: tuple[Pair, Pair], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Speech, "vad_model_bytes", lambda _self: (MODEL, DIGEST))
    asked = _asked()
    del asked[LEFT]
    statuses: dict[str, dict[str, int]] = {}
    for who in ("", "second", "gone", "tester"):
        for name, step in asked.items():
            statuses.setdefault(name, {})[who] = _status(_alike(pairs, step(who), (who, name)))
    assert pairs[1].spoken == pairs[0].spoken
    for name, by in statuses.items():
        if by["tester"] == 200:
            assert (by[""], by["second"], by["gone"]) == (401, 403, 401), name
    assert statuses[f"{LISTEN} no handshake"]["tester"] == 400
    assert statuses[f"{LISTEN} no origin"][""] == 403
    good = [name for name, by in statuses.items() if by["tester"] == 200]
    assert sum(name.startswith(SPEAK) for name in good) >= 5
    assert sum(name.startswith(TRANSCRIBE) for name in good) == 4

    for pair in pairs:
        maintenance.switch(pair.side.site.root, closed=True)
    for who, status in (("tester", 503), ("owner", 200)):
        assert _status(_alike(pairs, get("/api/wake", who), who)) == status
        assert _status(_alike(pairs, lambda side, who=who: _recording(side, who), who)) == status
    for pair in pairs:
        maintenance.switch(pair.side.site.root, closed=False)
        profile = pair.side.kept["tester profile"]
        pair.side.site.usage_store().pause(profile, paused=True, actor="x")
        pair.side.site.chat.speech = None
    # A pause is for what the model does. Without speech each address has its own words.
    for name, step in asked.items():
        _alike(pairs, step("tester"), ("no speech", name))


def test_what_the_program_leaves_to_python_is_answered_the_same(tmp_path: Path) -> None:
    with (
        serving(tmp_path / "python", rust=False) as python,
        serving(tmp_path / "rust", rust=True) as rust,
    ):
        pairs = with_speech(python, tmp_path), with_speech(rust, tmp_path)
        assert _status(_alike(pairs, _asked()[LEFT]("tester"), LEFT)) == 400
        assert len(_of_page(rust)) == 1


def test_failures_of_speech_are_said_the_same(
    pairs: tuple[Pair, Pair], monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _asked()
    steps = [
        asked[f"{TRANSCRIBE} a recording"]("tester"),
        asked[f"{SPEAK} {{'chat': '{CHAT}', 'turn': 0}}"]("tester"),
        post(SPEAK, {"chat": CHAT, "turn": 0, "stream": True}, "tester"),
        asked[f"{SAMPLE}?voice=bluetts:none"]("tester"),
    ]
    seen: list[list[int]] = []
    for error in (SpeechBusyError, SpeechError, OSError):

        def fails(*_given: object, error: type[Exception] = error, **_more: object) -> bytes:
            raise error

        monkeypatch.setattr(Speech, "hear", fails)
        monkeypatch.setattr(Speech, "say", fails)
        monkeypatch.setattr(Speech, "say_pieces", fails)
        monkeypatch.setattr(Speech, "preview_voice", fails)
        those = steps[:1] if error is OSError else steps
        seen.append([_status(_alike(pairs, step, error)) for step in those])
    assert seen == [[429, 429, 200, 429], [422, 503, 200, 404], [500]]


def _socket(pair: Pair, path: str, who: str = "tester") -> WebSocket:
    origin = f"http://127.0.0.1:{pair.side.port}"
    cookie = f"jarvis-chat={pair.side.kept[who]}"
    return WebSocket(origin, path, {"Origin": origin, "Cookie": cookie})


def _without_clips(told: list[object], clips: list[str]) -> list[object]:
    for said in told:
        if isinstance(said, dict) and said.get("clip"):
            clips.append(said["clip"])
            said["clip"] = "CLIP"
    return told


def _kept(pair: Pair, clips: list[str]) -> list[tuple[bytes, str, int]]:
    """Each recording that waits, in the order the page heard of it; no other is there."""
    pending = speech_folder(_root(pair.side)) / "pending"
    files = sorted(file.name for file in pending.glob("*")) if pending.exists() else []
    assert files == sorted(f"{clip}.{kind}" for clip in clips for kind in ("wav", "txt"))
    return [
        (wav.read_bytes(), wav.with_suffix(".txt").read_text(), wav.stat().st_mode & 0o777)
        for wav in (pending / f"{clip}.wav" for clip in clips)
    ]


def test_what_is_said_becomes_the_same_words_and_is_kept(pairs: tuple[Pair, Pair]) -> None:
    clips: tuple[list[str], list[str]] = ([], [])
    ends_itself: list[bool] = []
    for name, (query, acts) in DICTATIONS.items():
        told: list[list[object]] = []
        for pair, own in zip(pairs, clips, strict=True):
            if name == "another query":  # which pass hears its end depends on when it comes
                pair.models.live_words = pair.models.transcribe
            with _socket(pair, LISTEN + query) as ws:
                assert ws.receive() == {"type": "ready"}
                for act in acts:
                    act_out(ws, act)
                told.append(_without_clips(until_it_ends(ws), own))
            settle_down(pair)
        assert told[1] == told[0], name
        assert told[1][-1] == (1000, ""), name
        ends_itself += [STOP not in acts] * (len(clips[1]) - len(ends_itself))
    kept = list(map(_kept, pairs, clips, strict=True))
    assert len(kept[1]) == len(kept[0]) >= 5
    for (sound, *rest), (before, *others), by_itself in zip(
        *reversed(kept), ends_itself, strict=True
    ):
        assert rest == others
        assert rest[1] == 0o600
        if by_itself:  # how much of the silence is in it depends on the pieces it comes in
            said = 44 + len(LOUD) * 2 * SECOND
            assert sound[44:said] == before[44:said]
            assert min(len(sound), len(before)) >= said
        else:
            assert sound == before
    assert any(ends_itself)


def test_the_wake_word_and_the_request_after_it_are_heard_the_same(
    pairs: tuple[Pair, Pair],
) -> None:
    clips: tuple[list[str], list[str]] = ([], [])
    told: list[list[object]] = [[], []]
    for pair, all_of_it, own in zip(pairs, told, clips, strict=True):
        with _socket(pair, WAKE_LISTEN) as ws:
            for acts in WAKES.values():
                all_of_it.append(ws.receive())
                for act, answers in acts:
                    act_out(ws, act)
                    all_of_it.extend(ws.receive() for _ in range(answers))
                while (said := cast("dict[str, str]", all_of_it[-1]))["type"] not in {
                    "final",
                    "cancelled",
                }:
                    if said["type"] == "words":
                        all_of_it.pop()
                    all_of_it.append(ws.receive())
            for act in (PING, STOP):
                act_out(ws, act)
            all_of_it.extend(until_it_ends(ws))
        _without_clips(all_of_it, own)
    assert told[1] == told[0]
    assert _kept(pairs[1], clips[1]) == _kept(pairs[0], clips[0])
    assert clips[1]


@pytest.mark.parametrize("path", [LISTEN, WAKE_LISTEN])
def test_a_broken_message_ends_it_and_a_failed_recording_is_told(
    pairs: tuple[Pair, Pair], path: str
) -> None:
    for sent in (
        "x" * 1025,
        "é" * 513,
        b"\x83\x80\x01\x02\x03\x04",
        b"\x81\x81\x00\x00\x00\x00\xff",
    ):
        ends: list[object] = []
        for pair in pairs:
            with _socket(pair, path) as ws:
                ws.receive()
                ws.send_text(sent) if isinstance(sent, str) else ws.raw(sent)
                ends.append(cast("CloseConnection", ws.next()).code)
        assert ends[1] == ends[0], sent[:9]

    def fails(_samples: object) -> str:
        raise HearingError

    told: list[list[object]] = []
    for pair in pairs:
        pair.models.transcribe = fails
        pair.models.live_words = lambda _samples: None
        with _socket(pair, path) as ws:
            ws.receive()
            if path == WAKE_LISTEN:
                act_out(ws, BEGIN)
                act_out(ws, NAME)
                assert ws.receive()["type"] == "wake"
            act_out(ws, LOUD * 2 * SECOND)
            act_out(ws, STOP)
            told.append([ws.receive()])
        assert _kept(pair, []) == []
    assert told[1] == told[0]
    assert cast("dict[str, str]", told[1][0])["type"] == "error"


def test_an_account_has_one_dictation_and_another_its_own(pairs: tuple[Pair, Pair]) -> None:
    for pair in pairs:
        with _socket(pair, LISTEN) as first, _socket(pair, WAKE_LISTEN) as wake:
            assert first.receive() == {"type": "ready"}
            wake.receive()
            for path in (LISTEN, WAKE_LISTEN):
                with _socket(pair, path) as second:
                    assert second.status == 429
            with _socket(pair, LISTEN, "owner") as other:
                assert other.status == 101
            first.abort()
        settle_down(pair)


def test_who_signs_out_or_is_shut_out_hears_no_more(pairs: tuple[Pair, Pair]) -> None:
    for pair in pairs:
        side = pair.side
        for path in (LISTEN, WAKE_LISTEN):
            with _socket(pair, path) as ws:
                ws.receive()
                maintenance.switch(side.site.root, closed=True)
                assert ws.closed().reason == "signed out"
            maintenance.switch(side.site.root, closed=False)
            settle_down(pair)
        with _socket(pair, LISTEN) as ws:
            ws.receive()
            side.store.close(side.kept["tester"])
            assert ws.closed().reason == "signed out"


@pytest.mark.parametrize("path", [LISTEN, f"{LISTEN}?request=1", WAKE_LISTEN])
def test_a_page_that_goes_on_sending_and_leaves_before_its_words_keeps_no_recording(
    pair: Pair, slow: Slow, path: str
) -> None:
    pair.models.live_words = lambda _samples: "private"
    pair.models.transcribe = lambda _samples: slow() or "private words"
    with _socket(pair, path) as ws:
        ws.receive()
        if path == WAKE_LISTEN:
            act_out(ws, BEGIN)
            act_out(ws, NAME)
            assert ws.receive()["type"] == "wake"
        act_out(ws, LOUD * 2 * SECOND)
        act_out(ws, STOP)
        assert slow.began.wait(5)
        for _ in range(5):  # what a page still hears until it is told the words
            act_out(ws, LOUD * SECOND)
        ws.abort()
    time.sleep(0.5)
    slow.let_go.set()
    settle_down(pair)
    assert _kept(pair, []) == []


def _events(reply: bytes) -> list[dict[str, object]]:
    return [json.loads(line) for line in _whole(reply).partition("\r\n\r\n")[2].splitlines()]


def _speak(side: Side, turn: int = 0, **more: object) -> bytes:
    return post(SPEAK, {"chat": CHAT, "turn": turn, **more}, "tester")(side).encode()


def test_a_reply_is_spoken_once_and_kept_as_it_is_today(pairs: tuple[Pair, Pair]) -> None:
    kept: list[list[tuple[str, bytes, int]]] = []
    for pair in pairs:
        first = _events(_send(pair.side, _speak(pair.side, stream=True)))
        assert [event["type"] for event in first] == ["audio"] * 3 + ["done"]
        assert len(pair.spoken) == 3
        # The stand-in's sound cannot be joined, so only a reply that is asked for whole is kept.
        whole = _send(pair.side, _speak(pair.side)).partition(b"\r\n\r\n")[2]
        (again, _) = _events(_send(pair.side, _speak(pair.side, stream=True)))
        assert again["whole"] is True
        assert base64.b64decode(str(again["data"])) == whole
        assert len(pair.spoken) == 4
        files = [file for file in speech_folder(_root(pair.side)).rglob("*") if file.is_file()]
        kept.append([(f.name, f.read_bytes(), f.stat().st_mode & 0o777) for f in files])
    assert kept[1] == kept[0]
    assert [mode for _, _, mode in kept[1]] == [0o600]


def test_a_reply_is_heard_while_it_is_still_being_written(pairs: tuple[Pair, Pair]) -> None:
    for pair in pairs:
        root = _root(pair.side)
        session = Chats(root / "chat.sqlite3").session(CHAT)
        spoken, goes_on = threading.Event(), threading.Event()

        def speaker(
            _voice: str,
            text: str,
            spoken: threading.Event = spoken,
            goes_on: threading.Event = goes_on,
        ) -> bytes:
            if text != "One thing.":
                goes_on.wait(20)
            spoken.set()
            return b"RIFF" + text.encode()

        pair.speech.speaker = speaker
        written = StreamSpeaker(pair.speech, root, session, lambda: False, None)
        written.feed(SAID)
        written.finish_later(SAID)
        assert spoken.wait(5)
        with socket.create_connection(("127.0.0.1", pair.side.port), timeout=10) as client:
            client.sendall(_speak(pair.side, stream=True))
            reply = b""
            while b'"seq": 0' not in reply:
                reply += client.recv(1 << 16)
            assert b'"seq": 1' not in reply
            goes_on.set()
            while part := client.recv(1 << 16):
                reply += part
        said = [base64.b64decode(str(event.get("data", ""))) for event in _events(reply)]
        assert said == [b"RIFFOne thing.", b"RIFFAnother thing.", b"RIFFA third.", b""]


def _sound(*_given: object) -> bytes:
    return wav_bytes(LOUD * 4, RATE)


def _ends(work: object) -> NoReturn:
    raise InterruptedError(work)


# It does no work and ends whoever has got as far as giving it some.
_IDLE = cast("Worker", SimpleNamespace(is_over=lambda: False, do=_ends))


def _is_taken(pair: Pair, where: str) -> bool:
    """Whether the account has no place now for more of the same."""
    try:
        if where == TRANSCRIBE:
            pair.speech.hear(_root(pair.side), RECORDING, _IDLE)
        else:
            pair.speech.say(_root(pair.side), "", "Another text.", _IDLE)
    except SpeechBusyError:
        return True
    except InterruptedError:
        return False
    pytest.fail("it was spoken before")


@pytest.mark.parametrize("where", ["stream", "whole", TRANSCRIBE])
def test_a_page_that_leaves_while_a_model_hangs_gives_its_place_back(
    pair: Pair, slow: Slow, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    monkeypatch.setattr(front_speech, "LEFT_S", 0.5)
    pair.speech.speaker = lambda *_given: slow() or _sound()
    pair.models.transcribe = lambda _samples: slow() or "private words"
    request = {
        "stream": lambda: _speak(pair.side, stream=True),
        "whole": lambda: _speak(pair.side),
        TRANSCRIBE: lambda: _recording(pair.side, "tester"),
    }[where]()
    with socket.create_connection(("127.0.0.1", pair.side.port), timeout=10) as client:
        client.sendall(request)
        assert slow.began.wait(5)
        assert _is_taken(pair, where)
    assert wait_until(lambda: not _is_taken(pair, where), 5), "nobody waits for it any more"
    slow.let_go.set()
    pair.speech.speaker = _sound
    answered: list[bytes] = []

    def is_answered() -> bool:
        reply = _send(pair.side, request)
        answered.extend([reply] * reply.startswith(b"HTTP/1.1 200 "))
        return len(answered) == 4  # more than an account may have at once

    assert wait_until(is_answered, 5)
    clips = [found[1].decode() for found in map(CLIP.search, answered) if found]
    assert len(clips) == (4 if where == TRANSCRIBE else 0)
    assert len(_kept(pair, clips)) == len(clips), "what nobody was told of is not kept"


def test_who_is_signed_out_while_a_model_works_gets_nothing_of_it(pair: Pair, slow: Slow) -> None:
    pair.models.transcribe = lambda _samples: slow() or "private words"
    with socket.create_connection(("127.0.0.1", pair.side.port), timeout=10) as client:
        client.sendall(_recording(pair.side, "tester"))
        assert slow.began.wait(5)
        pair.side.store.close(pair.side.kept["tester"])
        reply = client.recv(1 << 16)
    assert reply.startswith(b"HTTP/1.1 401 ")
    slow.let_go.set()
    assert wait_until(lambda: not _is_taken(pair, TRANSCRIBE), 5)
    assert _kept(pair, []) == []


def test_a_reply_read_aloud_ends_when_its_reader_signs_out(pair: Pair) -> None:
    def speaker(_voice: str, _text: str) -> bytes:
        time.sleep(0.7)
        return _sound()

    pair.speech.speaker = speaker
    text = " ".join(
        f"This is sentence number {n}, and it is long enough to be read on its own."
        for n in range(20)
    )
    Chats(_root(pair.side) / "chat.sqlite3").add(CHAT, "Two", "More.", text, 3)
    with socket.create_connection(("127.0.0.1", pair.side.port), timeout=10) as client:
        client.sendall(_speak(pair.side, 2, stream=True))
        reply = client.recv(1 << 16)
        pair.side.store.close(pair.side.kept["tester"])
        began = time.monotonic()
        while part := client.recv(1 << 16):
            reply += part
    assert time.monotonic() - began < 5
    assert b'"done"' not in reply
    assert not reply.endswith(b"0\r\n\r\n")
    assert wait_until(lambda: not _is_taken(pair, SPEAK), 5)


def _ask(connection: H2Connection, client: socket.socket, origin: str, token: str) -> str:
    """Ask for a reply read aloud on a stream of its own, and return the status."""
    body = json.dumps({"chat": CHAT, "turn": 0, "stream": True}).encode()
    stream = connection.get_next_available_stream_id()
    head = {
        ":method": "POST",
        ":scheme": "https",
        ":authority": origin.removeprefix("https://"),
        ":path": SPEAK,
        "origin": origin,
        "cookie": f"__Host-jarvis-chat={token}",
        "content-type": "application/json",
        "content-length": str(len(body)),
    }
    connection.send_headers(stream, list(head.items()))
    connection.send_data(stream, body, end_stream=True)
    client.sendall(connection.data_to_send())
    end = time.monotonic() + 10
    status = ""
    while not status and time.monotonic() < end:
        with contextlib.suppress(TimeoutError):
            for event in connection.receive_data(client.recv(1 << 20)):
                if isinstance(event, ResponseReceived) and event.stream_id == stream:
                    status = dict(event.headers or ())[b":status"].decode()
        client.sendall(connection.data_to_send())
    return status


def test_replies_nobody_reads_hold_few_places_and_little_memory(
    tmp_path: Path, pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    pair.speech.speaker = lambda *_given: wav_bytes(os.urandom(1024) * (12 << 10), 24000)
    assert _send(pair.side, _speak(pair.side)).startswith(b"HTTP/1.1 200 ")  # now it is kept
    started: list[front.FrontServer] = []
    serve = front.serve_https

    def noted(*given: object) -> front.FrontServer:
        started.append(serve(*given))  # ty: ignore[invalid-argument-type] - as they were given
        return started[-1]

    monkeypatch.setattr(front, "serve_https", noted)
    said: list[str] = []
    with streams(pair.side, tmp_path / "tls") as (connection, client, port):
        client.settimeout(0.2)
        connection.update_settings({SettingCodes.INITIAL_WINDOW_SIZE: 1})
        client.sendall(connection.data_to_send())
        before = held_memory(started[0].pid)
        page = (f"https://127.0.0.1:{port}", pair.side.kept["tester"])
        said += [_ask(connection, client, *page) for _ in range(12)]
        assert sorted(said) == ["200"] * 3 + ["503"] * 9
        grown = held_memory(started[0].pid) - before
        assert grown < 12, f"{grown} MiB held for replies of 16 that nobody reads"
        for stream in range(1, 24, 2):  # the page lets go of them all
            with contextlib.suppress(StreamClosedError):
                connection.reset_stream(stream)
        client.sendall(connection.data_to_send())
        assert wait_until(lambda: _ask(connection, client, *page) == "200", 5)


def test_a_recording_that_does_not_come_is_given_up(pairs: tuple[Pair, Pair]) -> None:
    rust = pairs[1].side
    whole = _recording(rust, "tester")
    began = time.monotonic()
    with socket.create_connection(("127.0.0.1", rust.port), timeout=20) as client:
        client.sendall(whole[:-1000])
        reply = b""
        while part := client.recv(1 << 16):
            reply += part
    assert reply.startswith(b"HTTP/1.1 408 ")
    assert b"The recording took too long to arrive." in reply
    assert time.monotonic() - began < 10
    # One that stops halfway is Python's to refuse, as every such request is for now.
    replies = [
        _whole(_send(pair.side, _recording(pair.side, "tester")[:-1000], halfway=True))
        for pair in pairs
    ]
    assert replies[1] == replies[0]
    assert _status(replies[1]) == 400
    rust.handed_on.clear()
