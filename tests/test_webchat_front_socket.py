"""The terminal client's chat socket through the Rust program, beside the Python server's own."""

import contextlib
import json
import logging
import re
import socket
import ssl
import struct
import threading
import time
import zlib
from dataclasses import replace
from typing import TYPE_CHECKING, Any, cast

import pytest
from front_program import needs_program, program
from front_sides import Side, get
from gateway_client import CHAT, Computer, WebSocket, finish_turn, generate, run_turn, said
from test_webchat_front_calls import (
    REAL_NAME,
    STREAMS,
    WHOLE,
    Pair,
    calls_of,
    cannot_count,
    forget_peak,
    memory,
    model_pair,
    peak,
)
from test_webchat_front_gateway import ask
from waiting import settle, wait_until
from wsproto.events import CloseConnection, Ping, Pong, TextMessage
from wsproto.frame_protocol import CloseReason

from jarvis import contract, logfiles
from jarvis_host.webchat import front
from jarvis_host.webchat.gateway import COMPLETIONS, MAX_CALL_BODY
from jarvis_host.webchat.transport import ensure_self_signed_cert
from jarvis_host.webchat.usage import Spent

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

pytestmark = needs_program
LIMITS = contract.LIMITS["chat_socket"]
BOTH = "cancel,zlib"
MIB = 1024 * 1024
MASK = b"\x01\x02\x03\x04"


@pytest.fixture
def pairs(tmp_path: Path) -> Generator[tuple[Pair, Pair]]:
    with (
        model_pair(tmp_path / "python", rust=False) as python,
        model_pair(tmp_path / "rust", rust=True) as rust,
    ):
        yield python, rust
        assert not [head for head in rust.side.handed_on if CHAT.encode() in head]


def computer(pair: Pair, who: str = "tester") -> Computer:
    side = pair.side
    return Computer(f"http://127.0.0.1:{side.port}", side.kept[f"{who} computer"])


@contextlib.contextmanager
def opened(pair: Pair, caps: str = BOTH, who: str = "tester") -> Generator[WebSocket]:
    with computer(pair, who).chat(caps) as ws:
        assert ws.status == 101
        assert ws.receive()["type"] == "ready"
        yield ws


def held(pair: Pair) -> bool:
    return pair.side.site.chat.holds(f"{pair.side.kept['tester profile']}:cli")


def timeless(frames: object) -> str:
    words = json.dumps(frames, sort_keys=True)
    assert REAL_NAME not in words
    return re.sub(r'(Retry-After": "|in |resets_at": )[\d.]+( h \d+ min)?', r"\1TIME", words)


def test_every_answer_is_the_same_and_costs_the_same(pairs: tuple[Pair, Pair]) -> None:
    failing = [f"refuses {name}" for name in WHOLE if WHOLE[name][0] >= 400]
    turns = [(how, True) for how in (*STREAMS, *failing, "lost")]
    turns += [(how, False) for how in (*WHOLE, "lost") if how != "a list"]  # no answer of a model
    with opened(pairs[0]) as python, opened(pairs[1]) as rust:
        for key, (how, stream) in enumerate(turns, 1):
            before, now = (run_turn(ws, key, how, stream=stream) for ws in (python, rust))
            assert timeless(now) == timeless(before), how
            assert calls_of(pairs[1]) == calls_of(pairs[0]), how
            assert pairs[1].strata.heard == pairs[0].strata.heard, how
    assert len(calls_of(pairs[1])) > len(STREAMS)


def test_the_first_message_says_what_both_can_do(pairs: tuple[Pair, Pair]) -> None:
    for caps, known in (
        ("", None),
        ("zlib", ["zlib"]),
        ("CANCEL , other ,, zlib", ["cancel", "zlib"]),
        ("cancel" + "," * 123, None),
        ("cancel" + "," * 122, ["cancel"]),
        ("no", None),
    ):
        hello: list[object] = []
        for pair in pairs:
            with computer(pair).chat(caps) as ws:
                hello.append(ws.receive())
        assert hello[0] == hello[1], caps
        assert cast("dict[str, Any]", hello[1]).get("capabilities") == known, caps


HANDSHAKE = {
    "Upgrade": "websocket",
    "Connection": "Upgrade",
    "Sec-WebSocket-Version": "13",
    "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
}


def test_who_gets_no_socket_is_told_the_same(tmp_path: Path) -> None:
    said_by: list[list[str]] = []
    for rust in (False, True):
        with model_pair(tmp_path / str(rust), rust=rust) as pair:
            side = pair.side

            def ask(
                path: str = CHAT,
                *,
                bearer: str = "tester",
                extra: str = "",
                side: Side = side,
                **changed: str,
            ) -> str:
                headers = HANDSHAKE | {name.replace("_", "-"): to for name, to in changed.items()}
                lines = "".join(f"{name}: {value}\r\n" for name, value in headers.items() if value)
                token = side.kept.get(f"{bearer} computer", bearer)
                lines += f"Authorization: Bearer {token}\r\n{extra}"
                reply = side.send(get(path, extra=lines)(side)).decode()
                return re.sub(r"Content-Length: \d+", "", reply)

            answers = [
                ask(bearer="nobody"),
                ask(bearer="second"),
            ]
            side.site.usage_store().pause(side.kept["tester profile"], paused=True, actor="x")
            answers.append(ask())
            side.site.usage_store().pause(side.kept["tester profile"], paused=False, actor="x")
            handed_on = len(side.handed_on)
            answers += [
                ask(f"{CHAT}?a=1"),
                ask(extra="Origin: https://chat.example.test\r\n"),
                ask(extra="Content-Length: 1\r\n"),
                ask(extra="Transfer-Encoding: chunked\r\n"),
                ask(Upgrade="h2c"),
                ask(Upgrade=""),
                ask(Connection="close"),
                ask(Sec_WebSocket_Version="8"),
                ask(Sec_WebSocket_Key="c2hvcnQ="),
                ask(f"{CHAT}/more"),
            ]
            if rust:  # what is no handshake of the client's is refused as before
                assert not handed_on
                assert len(side.handed_on) == 10
            said_by.append(answers)
    assert said_by[1] == said_by[0]
    statuses = [answer.split()[1] for answer in said_by[1]]
    assert statuses == ["401", "403", "403", *["400"] * 9, "404"]


def _frame(first: int, payload: bytes, *, mask: bool = True, size: int = 0) -> bytes:
    """Write one frame by hand, with its length in `size` bytes more than it needs."""
    bit = 0x80 if mask else 0
    if size == 8 or (size == 0 and len(payload) > 0xFFFF):
        length = bytes([bit | 127]) + struct.pack("!Q", len(payload))
    elif size == 2 or len(payload) > 125:
        length = bytes([bit | 126]) + struct.pack("!H", len(payload))
    else:
        length = bytes([bit | len(payload)])
    if mask:
        payload = bytes(byte ^ MASK[at % 4] for at, byte in enumerate(payload))
    return bytes([first]) + length + (MASK if mask else b"") + payload


PING = b'{"type": "ping"}'
CALL = json.dumps(generate(1, "plain")).encode()
WRONG: dict[str, tuple[str, bytes]] = {
    "id 0": ("", _frame(0x81, b'{"type":"generate","id":0,"body":{}}')),
    "id true": ("", _frame(0x81, b'{"type":"generate","id":true,"body":{}}')),
    "id 1.0": ("", _frame(0x81, b'{"type":"generate","id":1.0,"body":{}}')),
    "id -1": ("", _frame(0x81, b'{"type":"generate","id":-1,"body":{}}')),
    "id too large": ("", _frame(0x81, b'{"type":"generate","id":2147483648,"body":{}}')),
    "id huge": ("", _frame(0x81, b'{"type":"generate","id":99999999999999999999999,"body":{}}')),
    "no body": ("", _frame(0x81, b'{"type":"generate","id":1}')),
    "a list as body": ("", _frame(0x81, b'{"type":"generate","id":1,"body":[]}')),
    "a ping with more": ("", _frame(0x81, b'{"type":"ping","x":1}')),
    "unknown": ("", _frame(0x81, b'{"type":"other","id":1,"body":{}}')),
    "no type": ("", _frame(0x81, b"{}")),
    "a type that is no word": ("", _frame(0x81, b'{"type":["generate"],"id":1,"body":{}}')),
    "cancels nothing": (BOTH, _frame(0x81, b'{"type":"cancel","id":1}')),
    "cancels without leave": ("", _frame(0x81, b'{"type":"cancel","id":0}')),
    "no JSON": ("", _frame(0x81, b"{bad")),
    "a list": ("", _frame(0x81, b"[]")),
    "no UTF-8": ("", _frame(0x81, b'{"type":"ping","x":"\xff"}')),
    "binary without zlib": ("cancel", _frame(0x82, zlib.compress(CALL))),
    "no zlib": (BOTH, _frame(0x82, b"not zlib")),
    "binary that is empty without zlib": ("", _frame(0x82, b"")),
    "zlib cut short": (BOTH, _frame(0x82, zlib.compress(CALL)[:-1])),
    "zlib of a wrong sum": (BOTH, _frame(0x82, zlib.compress(CALL)[:-1] + b"\x00")),
    "zlib of no UTF-8": (BOTH, _frame(0x82, zlib.compress(b"\xff\xfe"))),
    "raw deflate": (BOTH, _frame(0x82, zlib.compress(CALL)[2:-4])),
    "not masked": ("", _frame(0x81, PING, mask=False)),
    "an extension": ("", _frame(0xC1, PING)),
    "an unknown kind": ("", _frame(0x83, PING)),
    "more of nothing": ("", _frame(0x80, PING)),
    "two at once": ("", _frame(0x01, PING) + _frame(0x81, PING)),
    "a ping in parts": ("", _frame(0x09, b"x")),
    "a long ping": ("", _frame(0x89, b"x" * 126)),
    "a length too long": ("", _frame(0x81, PING, size=2)),
    "a length far too long": ("", _frame(0x81, PING, size=8)),
    "goodbye": ("", _frame(0x88, struct.pack("!H", 1000))),
    "goodbye without a word": ("", _frame(0x88, b"")),
}


def test_a_wrong_message_ends_the_socket_the_same_way(pairs: tuple[Pair, Pair]) -> None:
    for name, (caps, sent) in WRONG.items():
        ends: list[tuple[object, ...]] = []
        for pair in pairs:
            with opened(pair, caps) as ws:
                ws.raw(sent)
                end = ws.next()
                assert isinstance(end, CloseConnection), (name, end)
                ends.append((end.code, end.reason or ""))
            assert not pair.strata.heard, name
        if ends[0][0] in {CloseReason.PROTOCOL_ERROR, CloseReason.INVALID_FRAME_PAYLOAD_DATA}:
            ends = [end[:1] for end in ends]  # the words are those of the Python library
        assert ends[1] == ends[0], name


def test_messages_come_in_parts_and_pings_are_answered(pairs: tuple[Pair, Pair]) -> None:
    squeezed = zlib.compress(json.dumps(generate(2, "plain")).encode())
    parts = [
        _frame(0x01, CALL[:10]),
        _frame(0x89, b"are you there"),
        _frame(0x00, b""),
        _frame(0x80, CALL[10:]),
    ]
    for pair in pairs:
        with opened(pair) as ws:
            ws.raw(_frame(0x81, b"") + _frame(0x82, b""))  # nothing is said
            for byte in b"".join(parts):
                ws.raw(bytes([byte]))
            assert ws.next() == Pong(payload=b"are you there")
            (first,) = finish_turn(ws, 1)
            ws.raw(_frame(0x02, squeezed[:7]) + _frame(0x80, squeezed[7:] + b"and what follows"))
            (second,) = finish_turn(ws, 2)
            assert first["status"] == second["status"] == 200
            ws.send_json({"type": "ping"})
            assert ws.receive() == {"type": "pong"}
            ws.send_json({"type": "cancel", "id": 2})  # too late
            ws.send(Ping(payload=b"x"))
            assert ws.next() == Pong(payload=b"x")


def test_each_call_is_let_in_anew(pairs: tuple[Pair, Pair]) -> None:
    answers: list[str] = []
    for pair in pairs:
        side = pair.side
        profile, usage = side.kept["tester profile"], side.site.usage_store()
        with opened(pair) as ws, opened(pair) as other:
            usage.pause(profile, paused=True, actor="x")
            frames = run_turn(ws, 1, "plain")
            usage.pause(profile, paused=False, actor="x")
            bad: dict[str, Any] = {"type": "generate", "id": 2, "body": {"messages": []}}
            ws.send_json(bad)
            frames += finish_turn(ws, 2)
            usage.record(profile, Spent(int((usage.limits.t1.five_hours or 0) * 0.85), 0, 0))
            frames += run_turn(ws, 3, "plain", stream=True)
            usage.record(profile, Spent(usage.limits.t1.week or 0, 0, 0))
            frames += run_turn(ws, 4, "plain")
            (mine,) = side.site.computers().computers(profile)
            assert side.site.computers().revoke(mine.id)
            frames += run_turn(ws, 5, "plain")
            other.send_json({"type": "ping"})
            assert other.closed().reason == "sign-in changed"
        statuses = [frame["status"] for frame in frames if "status" in frame]
        assert statuses == [403, 400, 200, 429, 401]
        assert "X-Jarvis-Usage-Warning" in json.dumps(frames)
        answers.append(timeless(frames))
    assert answers[1] == answers[0]


def test_a_field_of_a_wrong_type_is_refused_here_too(pairs: tuple[Pair, Pair]) -> None:
    answers: list[str] = []
    for pair in pairs:
        frames: list[dict[str, Any]] = []
        with opened(pair) as ws:
            for key, more in enumerate(({"stream": 1}, {"seed": "7"}, {"stop": "\ud83d"}), 1):
                call = generate(key, "plain")
                call["body"] |= more
                ws.send_json(call)
                frames += finish_turn(ws, key)
            assert said(run_turn(ws, 4, "plain", stream=True)) == "Hi you"
        assert [frame["status"] for frame in frames] == [400] * 3
        assert len(pair.strata.heard) == 1
        answers.append(timeless(frames))
    assert answers[1] == answers[0]


def test_an_account_has_eight_sockets_and_one_call_at_a_time(pairs: tuple[Pair, Pair]) -> None:
    for pair in pairs:
        with contextlib.ExitStack() as open_ones:
            first, second, *_ = [
                open_ones.enter_context(opened(pair)) for _ in range(LIMITS["an_account"])
            ]
            with computer(pair).chat(BOTH) as refused:
                assert refused.status == 503
            with opened(pair, who="owner") as other:
                assert run_turn(other, 1, "plain")[0]["status"] == 200
            first.send_json(generate(1, "waits", stream=True))
            assert [first.receive()["type"] for _ in range(2)] == ["start", "delta"]
            (busy,) = run_turn(second, 1, "plain")
            assert busy["status"] == 409
            assert busy["headers"]["Jarvis-Dispatch"] == "not-started"
            pair.strata.go_on.set()
            assert finish_turn(first, 1)[-1]["type"] == "done"
            assert run_turn(second, 2, "plain")[0]["status"] == 200
            second.abort()

            def let_in(pair: Pair = pair) -> bool:
                with computer(pair).chat() as ws:
                    return ws.status == 101

            assert wait_until(let_in)


def test_a_cancelled_call_ends_at_the_model_server_and_the_socket_goes_on(
    pairs: tuple[Pair, Pair],
) -> None:
    costs: list[object] = []
    for pair in pairs:
        with opened(pair) as ws:
            ws.send_json(generate(1, "waits", stream=True))
            assert [ws.receive()["type"] for _ in range(2)] == ["start", "delta"]
            ws.send_json({"type": "ping"})  # nothing but a cancel is heard now
            ws.send_json({"type": "cancel", "id": 7})
            ws.send_json(generate(2, "x" * 100_000))
            cancel = _frame(0x81, b'{"type": "cancel", "id": 1}')
            ws.raw(cancel[:9])
            settle(0.05)
            ws.raw(cancel[9:])
            assert finish_turn(ws, 1) == [{"type": "interrupted", "id": 1}]
            assert pair.strata.left.wait(5)
            assert not held(pair)
            assert said(run_turn(ws, 3, "plain", stream=True)) == "Hi you"
        costs.append([call[:4] for call in calls_of(pair)])
    assert costs[1] == costs[0]


def test_a_call_is_cancelled_while_the_model_reads_and_in_line(pairs: tuple[Pair, Pair]) -> None:
    rust = pairs[1]
    chat = rust.side.site.chat
    with opened(rust) as ws:
        ws.send_json(generate(1, "thinks", stream=True))
        assert wait_until(lambda: bool(rust.strata.heard))
        ws.send_json({"type": "cancel", "id": 1})
        assert finish_turn(ws, 1) == [{"type": "interrupted", "id": 1}]
        assert not held(rust)
        _kind, _channel, prompt, completion, *_ = calls_of(rust)[-1]
        assert cast("int", prompt) > 0  # the model server had begun
        assert completion == 0
        rust.strata.go_on.set()
        with chat.claim("another", "0" * 32, threading.Event()):
            ws.send_json(generate(2, "plain", stream=True))
            assert wait_until(lambda: held(rust))
            ws.send_json({"type": "cancel", "id": 2})
            assert finish_turn(ws, 2) == [{"type": "interrupted", "id": 2}]
            assert not held(rust)  # it gave its place back first, so the next call may come
        assert len(rust.strata.heard) == 1
        assert len(calls_of(rust)) == 2
        assert said(run_turn(ws, 3, "plain", stream=True)) == "Hi you"


@pytest.mark.parametrize("caps", ["", BOTH])
def test_a_socket_lost_during_a_call_ends_it_and_is_counted(
    pairs: tuple[Pair, Pair], caps: str
) -> None:
    rust = pairs[1]
    with opened(rust, caps) as ws:
        ws.send_json(generate(1, "waits", stream=True))
        assert [ws.receive()["type"] for _ in range(2)] == ["start", "delta"]
        ws.abort()
    assert rust.strata.left.wait(5)
    assert wait_until(lambda: not held(rust) and len(calls_of(rust)) == 2)
    assert calls_of(rust)[-1][3] == 1
    with opened(rust, caps) as ws:
        assert said(run_turn(ws, 1, "plain", stream=True)) == "Hi you"


def test_what_comes_early_is_answered_later(pairs: tuple[Pair, Pair]) -> None:
    for pair in pairs:
        with opened(pair, "") as ws:
            for key in (1, 2, 3):
                ws.send_json(generate(key, "plain", stream=True))
            ws.send_json({"type": "ping"})
            for key in (1, 2, 3):
                assert said(finish_turn(ws, key)) == "Hi you"
            assert ws.receive() == {"type": "pong"}


def _large(key: int, size: int, *, squeezed: bool) -> bytes:
    """A call of `size` bytes, most of which nobody reads."""
    call = json.dumps(generate(key, "plain"))[:-2] + ', "metadata": "' + "x" * size + '"}}'
    return zlib.compress(call.encode(), 1) if squeezed else call.encode()


@pytest.mark.parametrize("squeezed", [True, False])
def test_a_large_call_is_taken_up_to_its_limit(pairs: tuple[Pair, Pair], *, squeezed: bool) -> None:
    empty = len(_large(1, 0, squeezed=False))
    fits = MAX_CALL_BODY + LIMITS["around_a_call"] - empty
    for pair in pairs:
        with opened(pair) as ws:
            _send(ws, _large(1, fits, squeezed=squeezed), text=not squeezed)
            assert finish_turn(ws, 1)[0]["status"] == 200
            with contextlib.suppress(OSError):  # it may leave before all of it came
                _send(ws, _large(2, fits + 1, squeezed=squeezed), text=not squeezed)
            with contextlib.suppress(OSError):
                assert not isinstance(ws.next(), TextMessage)
        assert len(pair.strata.heard) == 1


def _send(ws: WebSocket, data: bytes, *, text: bool = False) -> None:
    """Send one message under a mask of zeros, which takes no time to put on."""
    head = bytes([0x81 if text else 0x82, 0x80 | 127]) + struct.pack("!Q", len(data)) + bytes(4)
    ws.raw(head if len(data) > 0xFFFF else head[:1] + bytes([0xFE]) + head[8:10] + bytes(4))
    ws.raw(data)


def test_large_calls_at_once_take_little_more_memory_than_one_by_one(
    pairs: tuple[Pair, Pair],
) -> None:
    """An account's large calls come one after another, whatever they grow to."""
    rust = pairs[1]
    bomb = _large(1, 16 * MIB, squeezed=True)
    assert len(bomb) < MIB
    with opened(rust) as ws:
        for key in range(1, 9):
            _send(ws, _large(key, 16 * MIB, squeezed=True))
            assert ws.receive(timeout_s=20)["status"] == 200
    before = peak(rust.side)
    peaks: list[int] = []
    for _ in range(3):  # what the allocator keeps differs, and only ever adds
        forget_peak(rust.side)
        with contextlib.ExitStack() as open_ones:
            sockets = [open_ones.enter_context(opened(rust)) for _ in range(LIMITS["an_account"])]
            for ws in sockets:
                _send(ws, bomb)
            statuses = [ws.receive(timeout_s=40)["status"] for ws in sockets]
        assert set(statuses) <= {200, 409}
        assert 200 in statuses
        peaks.append(peak(rust.side))
    assert min(peaks) - before < 48


@pytest.mark.parametrize("over", ["http", "socket", "socket, squeezed"])
def test_the_memory_of_large_calls_is_given_back(pairs: tuple[Pair, Pair], over: str) -> None:
    rust, squeezed = pairs[1], over.endswith("squeezed")

    def call(key: int, mebibytes: int) -> None:
        words = ("x" * (mebibytes * MIB), "plain")
        body = {"messages": [{"role": "user", "content": text} for text in words]}
        if over == "http":
            assert b" 200 " in rust.side.send(ask(COMPLETIONS, json.dumps(body))(rust.side))[:20]
            return
        sent = json.dumps({"type": "generate", "id": key, "body": body}).encode()
        _send(ws, zlib.compress(sent, 1) if squeezed else sent, text=not squeezed)
        assert ws.receive(timeout_s=20)["status"] == 200

    with opened(rust) as ws:
        call(1, 1)
        before = memory(rust.side)
        for key, mebibytes in enumerate((3, 9, 15, 6, 12, 15, 9, 3), 2):
            call(key, mebibytes)
        assert memory(rust.side) - before < 8


def test_a_client_that_takes_nothing_holds_nobody_up(pairs: tuple[Pair, Pair]) -> None:
    rust = pairs[1]
    with opened(rust) as slow, opened(rust, who="owner") as other:
        slow.send_json(generate(1, "slowly", stream=True))
        assert said(run_turn(other, 1, "plain", stream=True)) == "Hi you"
        time.sleep(0.1)
        assert finish_turn(slow, 1)[-1]["type"] == "done"


def test_a_call_that_cannot_be_counted_is_not_given_away(
    pairs: tuple[Pair, Pair],
) -> None:
    rust = pairs[1]
    with opened(rust) as ws:
        cannot_count(rust)
        frames = run_turn(ws, 1, "plain", stream=True)
        assert frames[-1]["type"] == "interrupted"
        assert "usage" not in json.dumps(frames)
        assert run_turn(ws, 2, "plain") == [{"type": "interrupted", "id": 2}]


def test_a_socket_works_over_tls(pairs: tuple[Pair, Pair], tmp_path: Path) -> None:
    rust = pairs[1]
    cert, key = ensure_self_signed_cert(tmp_path)
    context = ssl.create_default_context(cafile=str(cert))
    context.set_alpn_protocols(["http/1.1"])
    site = replace(rust.side.site, origin="")
    with front.serve_https(program(), 0, site, cert, key) as running:
        threading.Thread(target=running.serve_forever, daemon=True).start()
        raw = socket.create_connection(("127.0.0.1", running.port), timeout=8)
        with context.wrap_socket(raw, server_hostname="127.0.0.1") as client:
            head = "".join(f"{name}: {value}\r\n" for name, value in HANDSHAKE.items())
            token = rust.side.kept["tester computer"]
            asked = f"GET {CHAT} HTTP/1.1\r\nHost: 127.0.0.1:{running.port}\r\n{head}"
            asked += f"Authorization: Bearer {token}\r\n\r\n"
            # The call comes in the same breath.
            client.sendall(asked.encode() + _frame(0x81, CALL))
            heard = b""
            while b'"type":"result"' not in heard:
                part = client.recv(65536)
                assert part, heard
                heard += part
        assert heard.startswith(b"HTTP/1.1 101 ")
        assert b'"status":200' in heard
        running.shutdown()


def test_a_call_on_a_socket_is_logged_as_any_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(caplog.handler, "formatter", logfiles.JsonFormatter("web"))
    caplog.set_level(logging.DEBUG)
    seen: list[list[tuple[object, ...]]] = []
    for rust in (False, True):
        caplog.clear()
        with model_pair(tmp_path / str(rust), rust=rust) as pair:
            with opened(pair) as ws:
                run_turn(ws, 1, "plain", stream=True)
                run_turn(ws, 2, "refuses fails", stream=True)
                for key in (3, 4, 5) if rust else (3,):  # only the first of them is worth a line
                    ws.send_json({"type": "generate", "id": key, "body": {}})
                    assert finish_turn(ws, key)[-1]["status"] == 400
            assert wait_until(lambda: '"route": "/gateway/v1/chat/ws"' in caplog.text)
        lines = [json.loads(line) for line in caplog.text.splitlines()]
        keys = ("event", "outcome", "reason", "route", "prompt_tokens", "completion_tokens")
        ours = {"gateway.call.ended", "web.refused", "web.request.ended"}
        kept = [line for line in lines if line.get("event") in ours]
        seen.append([tuple(line.get(key) for key in keys) for line in kept])
        assert len({line["request"] for line in kept}) == 1
        assert not any(words in caplog.text for words in ("refuses", "the owner's key", REAL_NAME))
    assert seen[1] == seen[0]
    assert len(seen[1]) > 4


def test_a_stop_of_the_server_ends_a_socket_at_once(tmp_path: Path) -> None:
    with model_pair(tmp_path, rust=True) as pair:
        ws = computer(pair).chat(BOTH)
        ws.receive()
        began = time.monotonic()
    assert time.monotonic() - began < 1.5  # and not after the last replies' time
    with contextlib.suppress(OSError), contextlib.closing(ws):
        assert isinstance(ws.next(), CloseConnection)
