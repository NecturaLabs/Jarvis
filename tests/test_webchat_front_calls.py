"""Model calls of computers through the Rust program: what goes on, comes back and is counted."""

import contextlib
import datetime as dt
import json
import logging
import re
import socket
import sqlite3
import ssl
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast, override

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    load_pem_private_key,
)
from cryptography.x509.oid import NameOID
from front_program import needs_program
from front_sides import Side, kept_files, serving
from test_webchat_front_gateway import ask, sign_in
from waiting import settle, wait_until

from jarvis import logfiles
from jarvis.config import ModelConfig
from jarvis.efforts import Routing
from jarvis.model import StrataModel
from jarvis_host.webchat.gateway import COMPLETIONS, MAX_CALL_BODY, MODELS
from jarvis_host.webchat.usage import Spent

if TYPE_CHECKING:
    from collections.abc import Generator

    from jarvis_host.webchat.gateway_research import ResearchGateway

pytestmark = needs_program
REAL_NAME = "example4-teacher-v3-30B"
USED = {
    "prompt_tokens": 100,
    "completion_tokens": 7,
    "prompt_tokens_details": {"cached_tokens": 90},
}


def _event(**more: object) -> bytes:
    return b"data: " + json.dumps({"model": REAL_NAME, "id": "1", **more}).encode() + b"\n\n"


def _said(words: str) -> bytes:
    return _event(choices=[{"index": 0, "delta": {"content": words}}])


DONE = b"data: [DONE]\n\n"
END = _event(choices=[], usage=USED)
# What the model server answers to a streamed call with these words, and whether it then breaks off.
STREAMS: dict[str, tuple[list[bytes], bool]] = {
    "plain": ([_said("Hi"), _said(" you"), END, DONE], False),
    "in one piece": ([_said("Hi") + _said(" you") + END + DONE], False),
    "in small pieces": ([bytes([byte]) for byte in _said("Hé") + END + DONE], False),
    "no usage": ([_said("Hi"), _said("a"), DONE], False),
    "usage twice": ([_said("Hi"), END, END, DONE], False),
    "odd usage": (
        [_event(choices=[], usage={"prompt_tokens": -1, "completion_tokens": 2.5}), DONE],
        False,
    ),
    "usage is a list": ([_event(choices=[], usage=[1]), DONE], False),
    "comments": ([b": ping\n\n", b"event: x\r\n", _said("Hi"), b"\n", DONE], False),
    "no JSON": ([b"data: {broken\n\n", b"data: [1]\n\n", _said("Hi"), DONE], False),
    "no events": (
        [json.dumps({"model": REAL_NAME, "choices": []}, indent=1).encode() + b"\n"],
        False,
    ),
    "a name in between": (
        [
            f": {REAL_NAME}\n\nevent: {REAL_NAME}\nid: {REAL_NAME}\n".encode(),
            f"data: {REAL_NAME}\n\n{REAL_NAME}\n".encode(),
            f'data: ["{REAL_NAME}"]\n\n'.encode(),
            _said("Hi"),
            END,
            b"data:[DONE]\n\n",
        ],
        False,
    ),
    "half an emoji": ([_said("\ud83d"), _said("\ude00"), END, DONE], False),
    "no name": ([b'data:{"choices":[{"delta":{}}]}\n\n', DONE], False),
    "no last line end": ([_said("Hi"), b"data: [DONE]"], False),
    "nothing": ([], False),
    "breaks": ([_said("Hi"), _said(" you")], True),
    "breaks at once": ([], True),
    "breaks after usage": ([_said("Hi"), END], True),
}
WHOLE: dict[str, tuple[int, bytes, dict[str, str]]] = {
    "plain": (200, json.dumps({"model": REAL_NAME, "choices": [], "usage": USED}).encode(), {}),
    "no usage": (200, json.dumps({"choices": [{"message": {"content": "é"}}]}).encode(), {}),
    "usage is null": (200, b'{"usage": null, "choices": []}', {}),
    "usage is a list": (200, b'{"usage": [], "choices": []}', {}),
    "a list": (200, b"[1, 2]", {}),
    "no JSON": (200, b"what?", {}),
    "nothing": (200, b"", {}),
    "created": (201, b"{}", {}),
    "too long": (400, b'{"error": {"message": "prompt too long"}}', {}),
    "too large": (413, b"large", {"Retry-After": "soon"}),
    "loading": (503, b'{"error": "loading"}', {"Retry-After": "7"}),
    "fails": (500, b'{"error": "/home/me/model.gguf"}', {"Retry-After": "7"}),
    "no key": (401, b'{"error": "key"}', {}),
    "too many": (429, b"{}", {"Retry-After": "3"}),
}


@dataclass
class Strata:
    """A model server on loopback: the last message says how it answers, and it keeps what came."""

    heard: list[tuple[str, dict[str, str], Any]] = field(default_factory=list)
    listed: bytes = b"{}"
    status: int = 200
    go_on: threading.Event = field(default_factory=threading.Event)
    left: threading.Event = field(default_factory=threading.Event)
    address: str = ""
    # Answers a question of the web filters, which is no call of a computer.
    judge: Callable[[dict[str, Any]], tuple[int, bytes] | None] = lambda _body: None
    stop: Callable[[], None] = lambda: None  # turns it off: a connection is refused from then on

    @contextmanager
    def serving(self, tls: ssl.SSLContext | None = None) -> Generator[None]:
        server = ThreadingHTTPServer(("127.0.0.1", 0), type("Bound", (_Handler,), {"strata": self}))
        server.daemon_threads = True
        setattr(server, "handle_error", lambda *_: None)  # ruff: ignore[setattr-with-constant] - a client that trusts nobody
        if tls is not None:
            server.socket = tls.wrap_socket(server.socket, server_side=True)
        self.address = f"http{'s' if tls else ''}://127.0.0.1:{server.server_port}/v1"
        threading.Thread(target=server.serve_forever, daemon=True).start()

        def stop() -> None:
            server.shutdown()
            server.server_close()

        self.stop = stop
        try:
            yield
        finally:
            self.go_on.set()
            stop()


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    strata: Strata

    @override
    def log_message(self, format: str, *args: object) -> None:
        pass

    def _keep(self, body: object) -> None:
        names = ("Authorization", "Content-Type")
        self.strata.heard.append(
            (self.path, {name: self.headers.get(name, "") for name in names}, body)
        )

    def _send(self, status: int, body: bytes, headers: dict[str, str]) -> None:
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        self.strata.heard.append((self.path, {}, None))
        self._send(self.strata.status, self.strata.listed, {})

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self._keep(body)
        if (verdict := self.strata.judge(body)) is not None:
            self._send(*verdict, {})
            return
        how = body["messages"][-1]["content"]
        if how == "lost":
            self.close_connection = True
            return
        if how == "thinks":  # as a model that reads a long prompt
            self.strata.go_on.wait(5)
            how = "plain" if body.get("stream") is not True else "slowly"
        if how in WHOLE and body.get("stream") is not True:
            self._send(*WHOLE[how])
            return
        if how.startswith("refuses "):
            self._send(*WHOLE[how.removeprefix("refuses ")])
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        if how == "waits":
            self._wait()
            return
        if how == "slowly":
            self._go_on()
            return
        pieces, breaks = STREAMS[how]
        for piece in pieces:
            self.wfile.write(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
            self.wfile.flush()
        self.close_connection = breaks
        if not breaks:
            self.wfile.write(b"0\r\n\r\n")

    def _go_on(self) -> None:
        """Say word after word, as a model does that nobody told to stop."""
        for piece in (*[_said("a")] * 20, END + DONE):
            try:
                self.wfile.write(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
            except OSError:
                self.close_connection = True
                return
            time.sleep(0.02)
        self.wfile.write(b"0\r\n\r\n")

    def _wait(self) -> None:
        """Say one word, and then nothing until told to go on or the reader leaves."""
        piece = _said("Hi")
        self.wfile.write(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
        self.wfile.flush()
        self.connection.settimeout(0.05)
        while not self.strata.go_on.is_set():
            try:
                if not self.connection.recv(1):
                    self.strata.left.set()
                    return
            except TimeoutError:
                continue
        self.connection.settimeout(5)
        rest = END + DONE
        self.wfile.write(f"{len(rest):x}\r\n".encode() + rest + b"\r\n0\r\n\r\n")


@dataclass
class Pair:
    """A server and the model server behind it."""

    side: Side
    strata: Strata


@contextmanager
def model_pair(
    root: Path, *, rust: bool, research: ResearchGateway | None = None
) -> Generator[Pair]:
    """Run a server with a model server of its own, and three accounts with a computer each."""
    strata = Strata()
    with strata.serving():
        config = ModelConfig(base_url=strata.address, model="the-owners-own", request_timeout_s=5)
        model = StrataModel(config, "the owner's key", efforts=Routing(("low", "high")))
        with serving(root, rust=rust, model=model, research=research) as side:
            for who in ("owner", "tester", "second"):
                sign_in(side, who)
            yield Pair(side, strata)


@pytest.fixture
def pairs(tmp_path: Path) -> Generator[tuple[Pair, Pair]]:
    with (
        model_pair(tmp_path / "python", rust=False) as python,
        model_pair(tmp_path / "rust", rust=True) as rust,
    ):
        yield python, rust


def _call(how: str, **more: object) -> dict[str, object]:
    return {"messages": [{"role": "user", "content": how}], **more}


def _whole(body: bytes) -> bytes:
    """Put the chunks of a body together; one that has no end keeps a mark of that."""
    whole = b""
    while body:
        size, _, body = body.partition(b"\r\n")
        if not (length := int(size, 16)):
            return whole
        whole, body = whole + body[:length], body[length + 2 :]
    return whole + b"<cut>"


def _alike(reply: bytes) -> str:
    """Write a reply so that the same JSON reads the same, however it is spaced."""

    def same(words: str) -> str:
        try:
            return json.dumps(json.loads(words), sort_keys=True)
        except ValueError:
            return words

    head, _, body = reply.partition(b"\r\n\r\n")
    if b"\r\nTransfer-Encoding: chunked" in head:
        lines = _whole(body).decode().split("\n")
        said = "\n".join(
            "data: " + same(line[5:].strip()) if line.startswith("data:") else line
            for line in lines
        )
    else:
        said = same(body.decode())
    kept = re.sub(r"\r\nContent-Length: \d+", "", head.decode())
    return re.sub(
        r"(Retry-After: |in |resets_at\": )[\d.]+( h \d+ min)?", r"\1TIME", f"{kept}\n\n{said}"
    )


type Asked = Callable[[Side], str]


def _alike_on_both(pairs: tuple[Pair, Pair], name: str, step: Asked, *, handed_on: bool) -> str:
    before = len(pairs[1].side.handed_on)
    python, rust = (_alike(pair.side.send(step(pair.side))) for pair in pairs)
    assert rust == python, name
    assert (len(pairs[1].side.handed_on) > before) == handed_on, name
    assert REAL_NAME not in rust
    return rust


def _kept(pair: Pair) -> dict[str, str]:
    kept = kept_files(pair.side.site.root)
    return {name: re.sub(r"'new:[0-9a-f]{16}'", "NEW", words) for name, words in kept.items()}


def calls_of(pair: Pair) -> list[tuple[object, ...]]:
    """Return what was counted for each call, the first one first."""
    usage = pair.side.site.usage_store()
    computers = pair.side.site.computers().computers(pair.side.kept["tester profile"])
    names = {computer.id: "its computer" for computer in computers}
    keys = ("channel", "prompt", "completion", "cached", "counted")
    return [
        (names.get(str(call["device"]), call["device"]), *(call[key] for key in keys))
        for call in reversed(usage.calls())
    ]


def test_a_streamed_answer_is_the_same_and_costs_the_same(pairs: tuple[Pair, Pair]) -> None:
    for how in (*STREAMS, *(f"refuses {name}" for name in WHOLE if WHOLE[name][0] >= 400), "lost"):
        step = ask(COMPLETIONS, _call(how, stream=True))
        _alike_on_both(pairs, how, step, handed_on=False)
        assert calls_of(pairs[1]) == calls_of(pairs[0]), how
    python, rust = (_kept(pair) for pair in pairs)
    assert rust == python


def test_a_whole_answer_is_the_same_and_costs_the_same(pairs: tuple[Pair, Pair]) -> None:
    for how in (*WHOLE, "lost"):
        step = ask(COMPLETIONS, _call(how))
        _alike_on_both(pairs, how, step, handed_on=False)
        assert calls_of(pairs[1]) == calls_of(pairs[0]), how


SENT: list[dict[str, object]] = [
    _call("plain"),
    _call("plain", stream=True, stream_options={"include_usage": False}),
    _call("plain", stream=False, stream_options={"include_usage": False}),
    _call("plain", stream=None),
    _call("plain", model="another", n=5, strata_prefix="mine", tools=[{"type": "function"}]),
    *(_call("plain", max_tokens=most) for most in (1, 0, -5, 32767, 32768, 10**9, None)),
    *(_call("plain", max_completion_tokens=most) for most in (5, 10**9, None)),
    *(_call("plain", reasoning_effort=effort) for effort in ("low", "medium", "high", "é", "")),
    _call("plain", reasoning_effort=None),
    {
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": 'é \u2028 😀 \\ "'}]},
            {"role": "user", "content": "plain"},
        ],
        "x": 1.5,
    },
    _call("plain", temperature=0.1, seed=2**60, stop=["\n\n"], metadata={"a": {"b": []}}),
]
REFUSED: list[object] = [
    {},
    {"messages": []},
    {"messages": " "},
    {"messages": None},
    {"messages": {"role": "user"}},
    {"messages": "words"},
    *(_call("plain", stream=stream) for stream in (1, "no", [0], 0)),
    *(_call("plain", max_tokens=most) for most in (5.0, "5", True, [5], 10**30)),
    _call("plain", reasoning_effort=5),
    _call("plain", name="\ud83d", stop="\ud83d"),
    '{"messages": [{"role": "user", "content": "plain"}], "temperature": 1e999}',
    '{"messages": [{"role": "user", "content": "plain"}], "tools": [{"a": -1e999}]}',
]
HANDED_ON: list[object] = [
    "[]",
    "{",
    '{"messages": NaN}',
    '{"messages": [{"role": "user", "content": "plain"}], "seed": NaN}',
    '"words"',
    '{"a": 1} x',
]


def test_an_answer_the_model_server_never_gives_is_not_free(pairs: tuple[Pair, Pair]) -> None:
    for stream in (True, False):
        for name in ("lost", "no JSON", "a list"):
            if stream and name != "lost":
                continue
            step = ask(COMPLETIONS, _call(name, stream=stream))
            said = _alike_on_both(pairs, name, step, handed_on=False)
            assert " 502 " in said.splitlines()[0], name
            assert "what?" not in said
    python, rust = (calls_of(pair) for pair in pairs)
    assert rust == python
    assert [prompt > 0 for _, _, prompt, *_ in cast("list[tuple[Any, ...]]", rust)] == [True] * 5


def test_the_model_server_is_sent_the_same(pairs: tuple[Pair, Pair]) -> None:
    for body in SENT:
        _alike_on_both(pairs, repr(body), ask(COMPLETIONS, body), handed_on=False)
        python, rust = (pair.strata.heard[-1] for pair in pairs)
        assert rust == python, body
        assert rust[1]["Authorization"] == "Bearer the owner's key"
        assert rust[2]["model"] == "the-owners-own"
    odd = _call("plain", reasoning_effort="x" * 65)
    _alike_on_both(pairs, "an effort that is none", ask(COMPLETIONS, odd), handed_on=False)
    assert pairs[1].strata.heard[-1] == pairs[0].strata.heard[-1]
    said = json.dumps(_call("plain")).replace('"plain"', '"plain", "name": "\\ud83d"')
    halved = _alike_on_both(pairs, "half a letter", ask(COMPLETIONS, said), handed_on=False)
    assert " 400 " in halved.splitlines()[0]
    twice = '{"n": 1, "messages": [], "messages": [{"role": "user", "content": "plain"}]}'
    _alike_on_both(pairs, "said twice", ask(COMPLETIONS, twice), handed_on=False)
    python, rust = (pair.strata.heard for pair in pairs)
    assert rust == python


@pytest.mark.parametrize("stream", [False, True])
def test_a_call_names_no_file_or_address_to_the_model_server(
    pairs: tuple[Pair, Pair], *, stream: bool
) -> None:
    """The model server opens those by itself, on the owner's PC."""
    held = {"type": "image_url", "image_url": {"url": "data:image/png;base64,eA=="}}
    text = {"type": "text", "text": "Look"}
    said = {"role": "user", "content": "plain"}

    def body(content: object, **more: object) -> dict[str, object]:
        messages = [{"role": "user", "content": content}, said]
        return {"messages": messages, "stream": stream, **more}

    for content in (None, "words", [], [held], [text, held]):
        _alike_on_both(pairs, repr(content), ask(COMPLETIONS, body(content)), handed_on=False)
        python, rust = (pair.strata.heard.pop() for pair in pairs)
        assert rust == python
        assert rust[2]["messages"][0]["content"] == content
    for content in ([text, {"type": "image_url", "image_url": {"url": "/home/me/x.png"}}], 5):
        said_no = _alike_on_both(
            pairs, repr(content), ask(COMPLETIONS, body(content)), handed_on=False
        )
        assert " 400 " in said_no.splitlines()[0]
    # What is said twice is read in one way by one server and in another by the next.
    outside, inside = '{"url": "/home/me/x.png"}', json.dumps(held["image_url"])
    for one, other in ((outside, inside), (inside, outside)):
        for name in ("image_url", "image\\u005furl"):
            part = f'{{"type": "image_url", "{name}": {one}, "image_url": {other}}}'
            words = f'{{"messages": [{{"role": "user", "content": [{part}]}}]}}'
            rust = pairs[1].side
            assert b"HTTP/1.1 400 " in rust.send(ask(COMPLETIONS, words)(rust))
    assert not any(pair.strata.heard for pair in pairs)
    own = {"strata_prefix": 1, "strata_mcp": True, "strata_tune": {"a": 1}}
    _alike_on_both(pairs, "its own", ask(COMPLETIONS, body("x", **own)), handed_on=False)
    for pair in pairs:
        assert not [name for name in pair.strata.heard[-1][2] if name.startswith("strata_")]


def test_a_call_that_nests_too_deep_is_refused(pairs: tuple[Pair, Pair]) -> None:
    rust = pairs[1].side
    for depth, status in ((100, 200), (200, 400), (1_000_000, 400)):
        deep = "[" * depth + "]" * depth
        said_before = '{"role": "user", "content": "[[["}, {"role": "user", "content": "plain"}'
        words = f'{{"tools": [{{"a": {deep}}}], "messages": [{said_before}]}}'
        said = rust.send(ask(COMPLETIONS, words)(rust))
        assert said.startswith(f"HTTP/1.1 {status} ".encode()), depth
    assert not rust.handed_on
    assert len(pairs[1].strata.heard) == 1


def memory(side: Side, what: str = "VmRSS") -> int:
    """Return how much memory the program holds now, in MiB."""
    assert side.front is not None
    status = Path(f"/proc/{side.front.pid}/status").read_text(encoding="ascii")
    return int(re.findall(rf"{what}:\s+(\d+) kB", status)[0]) // 1024


def peak(side: Side) -> int:
    """Return the most memory the program has held, in MiB."""
    return memory(side, "VmHWM")


def forget_peak(side: Side) -> None:
    """Begin to measure the most memory anew, from what the program holds now."""
    assert side.front is not None
    Path(f"/proc/{side.front.pid}/clear_refs").write_text("5", encoding="ascii")


@pytest.mark.parametrize("ends", ["]}", "}"])  # and one that is no JSON at its very end
def test_many_small_values_take_no_more_memory_than_the_body(
    pairs: tuple[Pair, Pair], ends: str
) -> None:
    rust = pairs[1].side
    before = peak(rust)
    size = 8 * 1024 * 1024
    many = '{"":0},' * (size // 7)
    said = '{"role": "user", "content": "no usage"}'
    call = f'{{"messages": [{said}], "tools": [{many} {{}}{ends}'
    status = 200 if ends == "]}" else 400
    assert f" {status} ".encode() in rust.send(ask(COMPLETIONS, call)(rust))[:20]
    named = ",".join(f'"{number}":0' for number in range(size // 12))
    assert b" 400 " in rust.send(ask(COMPLETIONS, f"{{{named}}}")(rust))[:20]
    calls = f'[{{"role": "assistant", "tool_calls": [{many} {{}}]}}, {said}]'
    guessed = f'{{"stream": true, "messages": {calls}}}'  # what it cost is a guess
    assert b" 200 " in rust.send(ask(COMPLETIONS, guessed)(rust))[:20]
    assert not rust.handed_on
    assert peak(rust) - before < 80


def cannot_count(pair: Pair) -> None:
    """Have the file of the use refuse every new line."""
    with contextlib.closing(sqlite3.connect(pair.side.site.root / "usage.sqlite3")) as db:
        (table,) = db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND sql LIKE '%completion%'"
        ).fetchone()
        db.execute(
            f"CREATE TRIGGER full BEFORE INSERT ON {table} BEGIN SELECT RAISE(ABORT, 'full'); END"
        )
        db.commit()


def test_a_call_that_cannot_be_counted_is_not_given_away(pairs: tuple[Pair, Pair]) -> None:
    for pair in pairs:
        cannot_count(pair)
        whole = pair.side.send(ask(COMPLETIONS, _call("plain"))(pair.side))
        assert b" you" not in whole
        streamed = pair.side.send(ask(COMPLETIONS, _call("plain", stream=True))(pair.side))
        assert b"[DONE]" not in streamed
        assert b"usage" not in streamed


def test_what_is_no_call_is_refused_and_not_sent(pairs: tuple[Pair, Pair]) -> None:
    for body in REFUSED:
        said = _alike_on_both(pairs, repr(body), ask(COMPLETIONS, body), handed_on=False)
        assert " 400 " in said.splitlines()[0]
    for body in HANDED_ON:
        said = _alike_on_both(pairs, repr(body), ask(COMPLETIONS, body), handed_on=True)
        assert " 400 " in said.splitlines()[0]
    over = f"Content-Length: {MAX_CALL_BODY + 1}\r\n"

    def longer(side: Side) -> str:
        return re.sub(r"Content-Length: \d+\r\n", over, ask(COMPLETIONS, {})(side))

    for name, step, status in (
        ("too long", longer, 400),
        ("no token", ask(COMPLETIONS, _call("plain"), bearer="Bearer x"), 401),
        ("no terms", ask(COMPLETIONS, _call("plain"), who="second"), 403),
        ("with a query", ask(COMPLETIONS + "?a=1", _call("plain")), 403),
        ("read", ask(COMPLETIONS), 404),
    ):
        said = _alike_on_both(pairs, name, step, handed_on=True)
        assert f" {status} " in said.splitlines()[0], name
    assert not any(pair.strata.heard for pair in pairs)
    assert all(len(calls_of(pair)) == 1 for pair in pairs)  # the seeded one


def test_limits_and_warnings_are_the_same(pairs: tuple[Pair, Pair]) -> None:
    step = ask(COMPLETIONS, _call("plain", stream=True))
    limits = pairs[0].side.site.usage_store().limits
    five, week = limits.t1.five_hours or 0, limits.t1.week or 0
    for name, more, status, words in (
        ("near five hours", int(five * 0.8), 200, "X-Jarvis-Usage-Warning: You've used 80% of"),
        ("a tenth on", five // 10, 200, "X-Jarvis-Usage-Warning: You've used 90% of your 5-hour"),
        ("past five hours", five // 10, 429, "You've reached your 5-hour limit."),
        ("past the week", week, 429, "You've reached your weekly limit."),
    ):
        for pair in pairs:
            usage = pair.side.site.usage_store()
            usage.record(pair.side.kept["tester profile"], Spent(more, 0, 0))
        said = _alike_on_both(pairs, name, step, handed_on=False)
        assert f" {status} " in said.splitlines()[0], name
        assert words in said, name


def test_the_model_list_is_the_same(pairs: tuple[Pair, Pair]) -> None:
    known = {"id": REAL_NAME, "path": "/home/me", "context_length": 65536}
    for listed in (
        {"data": [{**known, "status": {"value": "loaded"}}]},
        {"data": [{**known, "architecture": {"input_modalities": ["text", "image"]}}, known]},
        {"data": [{**known, "architecture": {"input_modalities": "image"}}]},
        {"data": [{**known, "architecture": None, "status": None}]},
        {"data": []},
        {"data": {"0": 1}},
        {"data": [1]},
        {"data": None},
        {},
        [],
        "words",
    ):
        for pair in pairs:
            pair.strata.listed = json.dumps(listed).encode()
        said = _alike_on_both(pairs, repr(listed), ask(MODELS), handed_on=False)
        assert (" 502 " in said) == (listed in ({"data": None}, [], "words")), listed
    for pair in pairs:
        pair.strata.status = 500
    _alike_on_both(pairs, "failing", ask(MODELS), handed_on=False)
    _alike_on_both(pairs, "with a query", ask(MODELS + "?a"), handed_on=True)


def test_a_model_server_that_is_not_there_is_told_as_not_started(tmp_path: Path) -> None:
    said: list[list[str]] = []
    for rust in (False, True):
        with model_pair(tmp_path / str(rust), rust=rust) as pair:
            address = pair.strata.address
        said.append([])
        config = ModelConfig(base_url=address, model="m")  # nobody listens there any more
        root = tmp_path / f"{rust} away"
        with serving(root, rust=rust, model=StrataModel(config, "k")) as side:
            sign_in(side, "tester")
            for step in (
                ask(COMPLETIONS, _call("plain")),
                ask(COMPLETIONS, _call("plain", stream=True)),
                ask(MODELS),
            ):
                said[-1].append(_alike(side.send(step(side))))
            assert not side.site.usage_store().calls(side.kept["tester profile"])[1:]
    assert said[0] == said[1]
    assert all("Jarvis-Dispatch: not-started" in reply for reply in said[1][:2])


def _certificate(
    folder: Path, *, names: str = "127.0.0.1", signs: bool = True, days: float = 1, by: str = ""
) -> tuple[Path, Path]:
    """Make a certificate for an address, by itself or by the one named `by`, and its key."""
    folder.mkdir(exist_ok=True)
    name = f"{names} {signs} {days} {by}".strip()
    key, now = ec.generate_private_key(ec.SECP256R1()), dt.datetime.now(dt.UTC)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    issuer, signer = subject, key
    if by:
        issuer = x509.load_pem_x509_certificate((folder / f"{by}.pem").read_bytes()).subject
        loaded = load_pem_private_key((folder / f"{by}.key").read_bytes(), None)
        assert isinstance(loaded, ec.EllipticCurvePrivateKey)
        signer = loaded
    public = x509.SubjectKeyIdentifier.from_public_key(key.public_key())
    signed_by = x509.AuthorityKeyIdentifier.from_issuer_public_key(signer.public_key())
    usage = x509.KeyUsage(
        digital_signature=True,
        key_cert_sign=signs,
        crl_sign=signs,
        content_commitment=False,
        key_encipherment=False,
        data_encipherment=False,
        key_agreement=False,
        encipher_only=False,
        decipher_only=False,
    )
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=5))
        .not_valid_after(now + dt.timedelta(days=days))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ip_address(names))]), critical=False
        )
        .add_extension(x509.BasicConstraints(ca=signs, path_length=None), critical=True)
        .add_extension(usage, critical=True)
        .add_extension(public, critical=False)
        .add_extension(signed_by, critical=False)
        .sign(signer, hashes.SHA256())
    )
    files = folder / f"{name}.pem", folder / f"{name}.key"
    files[0].write_bytes(certificate.public_bytes(Encoding.PEM))
    files[1].write_bytes(key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))
    return files


@contextmanager
def _far(root: Path, *, rust: bool, shows: tuple[Path, Path], trusts: Path) -> Generator[Pair]:
    """A model server on another machine, as far as the settings say, over TLS."""
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(*shows)
    strata = Strata()
    with strata.serving(tls):
        config = ModelConfig(base_url=strata.address, model="far", request_timeout_s=5)
        model = StrataModel(config, "the owner's key", remote=True, tls_ca=trusts)
        with serving(root, rust=rust, model=model) as side:
            sign_in(side, "tester")
            yield Pair(side, strata)


def test_a_model_server_on_another_machine_is_asked_only_when_it_shows_who_it_is(
    tmp_path: Path,
) -> None:
    made = tmp_path / "made"
    own, leaf = _certificate(made), _certificate(made, signs=False)
    other, old = _certificate(made, names="127.0.0.2"), _certificate(made, days=-1)
    signed = _certificate(made, signs=False, by="127.0.0.1 True 1")
    late = _certificate(made, signs=False, by="127.0.0.1 True -1")
    unfit = _certificate(made, signs=False, by="127.0.0.1 False 1")
    nothing = made / "nothing.pem"
    nothing.write_text("no certificate")
    for name, shows, trusts, status in (
        ("its own", own, own[0], 200),
        ("its own, which signs nothing", leaf, leaf[0], 200),
        ("signed by the one that is trusted", signed, own[0], 200),
        ("the very one, whoever signed it", signed, signed[0], 200),
        ("signed by a trusted one that is over", late, old[0], 503),
        ("signed by a trusted one that may not sign", unfit, leaf[0], 503),
        ("another", own, leaf[0], 503),
        ("one for another address", other, other[0], 503),
        ("one that is over", old, old[0], 503),
        ("no file", own, made / "missing.pem", 502),
        ("a file without one", own, nothing, 502),
    ):
        said: list[list[str]] = []
        for rust in (False, True):
            root = tmp_path / f"{name} {rust}"
            with _far(root, rust=rust, shows=shows, trusts=trusts) as pair:
                pair.strata.listed = b'{"data": [{"id": "m"}]}'
                steps = [
                    ask(COMPLETIONS, _call("plain", stream=stream)) for stream in (True, False)
                ]
                said.append(
                    [_alike(pair.side.send(step(pair.side))) for step in (*steps, ask(MODELS))]
                )
                assert len(pair.strata.heard) == (3 if status == 200 else 0), name
                assert not pair.side.handed_on, name
        assert said[1] == said[0], name
        assert f" {status} " in said[1][0].splitlines()[0], name


def test_a_certificate_that_is_renewed_counts_at_once(tmp_path: Path) -> None:
    made = tmp_path / "made"
    own, leaf = _certificate(made), _certificate(made, signs=False)
    trusted = made / "trusted.pem"
    trusted.write_bytes(leaf[0].read_bytes())
    step = ask(COMPLETIONS, _call("plain"))
    with _far(tmp_path / "side", rust=True, shows=own, trusts=trusted) as pair:
        assert b" 503 " in pair.side.send(step(pair.side))[:20]
        trusted.write_bytes(own[0].read_bytes())
        assert b" 200 " in pair.side.send(step(pair.side))[:20]
        assert not pair.side.handed_on


def test_a_trusted_certificate_that_runs_out_counts_no_longer(tmp_path: Path) -> None:
    made = tmp_path / "made"
    soon = 4 / 86_400  # days
    signer = _certificate(made, days=soon)
    ends = time.time() + 4
    signed = _certificate(made, signs=False, by=signer[0].stem)
    with _far(tmp_path / "side", rust=True, shows=signed, trusts=signer[0]) as pair:

        def answers(how: str) -> bytes:
            return pair.side.send(ask(COMPLETIONS, _call(how, stream=True))(pair.side))

        assert b"Hi" in answers("breaks")  # and the connection with it
        assert time.time() < ends
        time.sleep(ends + 1.1 - time.time())  # it counts whole seconds
        assert b" 503 " in answers("plain")[:20]


def test_a_model_server_elsewhere_must_be_on_a_private_network(tmp_path: Path) -> None:
    said: list[list[str]] = []
    for rust in (False, True):
        # An address of the documentation's own, which nobody has.
        config = ModelConfig(model="far", request_timeout_s=5)
        config = config.model_copy(update={"base_url": "https://192.0.2.1/v1"})
        model = StrataModel(config, "k", remote=True)
        with serving(tmp_path / str(rust), rust=rust, model=model) as side:
            sign_in(side, "tester")
            began = time.monotonic()
            steps = (ask(COMPLETIONS, _call("plain")), ask(MODELS))
            said.append([_alike(side.send(step(side))) for step in steps])
            assert time.monotonic() - began < 1.5  # nobody was called
            assert len(side.site.usage_store().calls()) == 1
            assert not side.handed_on
    assert said[0] == said[1]
    assert all(" 502 " in reply.splitlines()[0] for reply in said[1])


def _open(pair: Pair, step: Asked) -> socket.socket:
    client = socket.create_connection(("127.0.0.1", pair.side.port), timeout=8)
    client.sendall(step(pair.side).encode())
    return client


def test_one_call_at_a_time_and_one_that_is_left_ends_at_once(pairs: tuple[Pair, Pair]) -> None:
    waits, plain = (ask(COMPLETIONS, _call(how, stream=True)) for how in ("waits", "plain"))
    for pair in pairs:
        with _open(pair, waits) as client:
            assert b"200 OK" in client.recv(20)
            busy = _alike(pair.side.send(plain(pair.side)))
            assert " 409 " in busy.splitlines()[0]
            assert "Jarvis-Dispatch: not-started" in busy
    rust = pairs[1]
    assert rust.strata.left.wait(5)  # without a word more from the model
    assert wait_until(
        lambda: not rust.side.site.chat.holds(f"{rust.side.kept['tester profile']}:cli")
    )
    assert wait_until(lambda: len(calls_of(rust)) == 2)
    kind, channel, _prompt, completion, _cached, _counted = calls_of(rust)[-1]
    assert (kind, channel, completion) == ("its computer", "cli", 1)
    assert " 200 " in _alike(rust.side.send(plain(rust.side))).splitlines()[0]


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("how", ["thinks", "slowly"])
def test_leaving_costs_something_and_no_more_than_before(
    pairs: tuple[Pair, Pair], how: str, *, stream: bool
) -> None:
    step = ask(COMPLETIONS, _call(how, stream=stream))
    costs: list[tuple[int, int]] = []
    for pair in pairs:
        with _open(pair, step) as client:
            assert wait_until(lambda pair=pair: bool(pair.strata.heard))
            if how == "slowly" and stream:
                assert b"200 OK" in client.recv(20)
        settle(0.1)
        pair.strata.go_on.set()
        assert wait_until(lambda pair=pair: len(calls_of(pair)) == 2)
        _kind, _channel, prompt, completion, _cached, _counted = calls_of(pair)[-1]
        costs.append((cast("int", prompt), cast("int", completion)))
    (prompt_before, completion_before), (prompt, completion) = costs
    assert 0 < prompt <= prompt_before
    assert completion <= completion_before


def test_leaving_before_the_model_server_is_reached_costs_nothing(tmp_path: Path) -> None:
    with socket.create_server(("127.0.0.1", 0), backlog=0) as full, contextlib.ExitStack() as held:
        for _ in range(2):  # it takes nobody, and has no room for another who waits
            waiting = held.enter_context(socket.socket())
            waiting.setblocking(False)
            waiting.connect_ex(full.getsockname())
        address = f"http://127.0.0.1:{full.getsockname()[1]}/v1"
        config = ModelConfig(base_url=address, model="m", request_timeout_s=30)
        with serving(tmp_path, rust=True, model=StrataModel(config, "k")) as side:
            sign_in(side, "tester")
            key = f"{side.kept['tester profile']}:cli"
            step = ask(COMPLETIONS, _call("plain", stream=True))
            with socket.create_connection(("127.0.0.1", side.port)) as client:
                client.sendall(step(side).encode())
                assert wait_until(lambda: side.site.chat.holds(key))
                settle(0.3)
            assert wait_until(lambda: not side.site.chat.holds(key))
            settle(0.1)
            assert len(side.site.usage_store().calls()) == 1  # the seeded one


def test_the_next_call_finds_the_turn_free(pairs: tuple[Pair, Pair]) -> None:
    rust = pairs[1].side
    for stream in (True, False):
        step = ask(COMPLETIONS, _call("plain", stream=stream))
        assert all(b"HTTP/1.1 200 " in rust.send(step(rust)) for _ in range(30))


def test_a_call_left_in_line_is_never_sent(pairs: tuple[Pair, Pair]) -> None:
    rust = pairs[1]
    chat, stop = rust.side.site.chat, threading.Event()
    step = ask(COMPLETIONS, _call("plain", stream=True))
    with chat.claim("another", "0" * 32, stop):
        with _open(rust, step):
            key = f"{rust.side.kept['tester profile']}:cli"
            assert wait_until(lambda: chat.holds(key))
            time.sleep(0.1)
        assert wait_until(lambda: not chat.holds(key), timeout_s=5)
    assert not rust.strata.heard
    chat.draining = True
    said = _alike(rust.side.send(step(rust.side)))
    chat.draining = False
    assert " 503 " in said.splitlines()[0]
    assert "The server is busy. Try again shortly." in said


def test_a_call_is_logged_with_its_tokens_and_not_a_word(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(caplog.handler, "formatter", logfiles.JsonFormatter("web"))
    caplog.set_level(logging.DEBUG)
    seen: list[list[tuple[object, ...]]] = []
    for rust in (False, True):
        caplog.clear()
        with model_pair(tmp_path / str(rust), rust=rust) as pair:
            for how in ("plain", "no usage", "refuses fails", "refuses too long"):
                pair.side.send(ask(COMPLETIONS, _call(how, stream=True))(pair.side))
            pair.side.send(ask(COMPLETIONS, _call("plain"))(pair.side))
        lines = [json.loads(line) for line in caplog.text.splitlines()]
        keys = ("outcome", "prompt_tokens", "cached_tokens", "completion_tokens")
        ended = [line for line in lines if line.get("event") == "gateway.call.ended"]
        seen.append([tuple(line.get(key) for key in keys) for line in ended])
        assert all(line["waited_ms"] >= 0 and line["duration_ms"] >= 0 for line in ended)
        assert not any(words in caplog.text for words in ("no usage", "the owner's key"))
    assert seen[0] == seen[1]
    assert [outcome for outcome, *_ in seen[1]] == ["ok", "ok", "failed", "failed", "ok"]


@pytest.mark.parametrize("stream", [True, False])
def test_the_users_words_are_kept_for_the_computers_look_ups(
    pairs: tuple[Pair, Pair], caplog: pytest.LogCaptureFixture, *, stream: bool
) -> None:
    caplog.set_level(logging.DEBUG)
    said = [
        {"role": "user", "content": "Hello."},
        {"role": "assistant", "content": "Hi."},
        {"role": "user", "content": "Which marzipan \U0001f36c is “best”?\n\x01"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "a"}]},
        {"role": "tool", "content": "Buy it here.", "tool_call_id": "a"},
        {"role": "user", "content": "plain"},  # how the model server answers, too
    ]
    for pair in pairs:
        reply = pair.side.send(ask(COMPLETIONS, {"messages": said, "stream": stream})(pair.side))
        assert b" 200 " in reply[:20]
        (computer,) = pair.side.site.computers().computers(pair.side.kept["tester profile"])
        words, listed = pair.side.site.research.filter.recent.of(computer.id)
        assert words == "Which marzipan \U0001f36c is “best”?\n\x01\nplain"
        assert not listed
    assert "marzipan" not in caplog.text
