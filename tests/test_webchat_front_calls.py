"""Model calls of computers through the Rust program: what goes on, comes back and is counted."""

import contextlib
import datetime as dt
import json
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
from front_server import log_text, needs_program
from front_sides import Side, ends_access, kept_files, serving
from frozen import held
from test_webchat_front_gateway import ask, sign_in
from waiting import settle, wait_until
from web_site import COMPLETIONS, MAX_CALL_BODY, MODELS

from jarvis.config import ModelConfig
from jarvis.efforts import Routing
from jarvis.model import StrataModel
from jarvis_host.webchat.usage import Spent

if TYPE_CHECKING:
    from collections.abc import Generator

    from web_site import Research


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
def model_pair(root: Path, *, research: Research | None = None) -> Generator[Pair]:
    """Run a server with a model server of its own, and three accounts with a computer each."""
    strata = Strata()
    with strata.serving():
        config = ModelConfig(base_url=strata.address, model="the-owners-own", request_timeout_s=5)
        model = StrataModel(config, "the owner's key", efforts=Routing(("low", "high")))
        with serving(root, model=model, research=research) as side:
            for who in ("owner", "tester", "second"):
                sign_in(side, who)
            yield Pair(side, strata)


@pytest.fixture
def pair(tmp_path: Path) -> Generator[Pair]:
    with model_pair(tmp_path) as made:
        yield made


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


def _as_before(pair: Pair, name: str, step: Asked) -> str:
    now = _alike(pair.side.send(step(pair.side)))
    held(name, now)
    assert REAL_NAME not in now
    return now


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


def test_a_streamed_answer_is_the_same_and_costs_the_same(pair: Pair) -> None:
    for how in (*STREAMS, *(f"refuses {name}" for name in WHOLE if WHOLE[name][0] >= 400), "lost"):
        step = ask(COMPLETIONS, _call(how, stream=True))
        _as_before(pair, how, step)
        held(f"{how}, counted", calls_of(pair))
    now = _kept(pair)
    held("all", now)


def test_a_whole_answer_is_the_same_and_costs_the_same(pair: Pair) -> None:
    for how in (*WHOLE, "lost"):
        step = ask(COMPLETIONS, _call(how))
        _as_before(pair, how, step)
        held(f"{how}, counted", calls_of(pair))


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
    "[]",
    "{",
    '{"messages": NaN}',
    '{"messages": [{"role": "user", "content": "plain"}], "seed": NaN}',
    '"words"',
    '{"a": 1} x',
]


def test_an_answer_the_model_server_never_gives_is_not_free(pair: Pair) -> None:
    for stream in (True, False):
        for name in ("lost", "no JSON", "a list"):
            if stream and name != "lost":
                continue
            step = ask(COMPLETIONS, _call(name, stream=stream))
            said = _as_before(pair, name, step)
            assert " 502 " in said.splitlines()[0], name
            assert "what?" not in said
    now = calls_of(pair)
    held("all", now)
    assert [prompt > 0 for _, _, prompt, *_ in cast("list[tuple[Any, ...]]", now)] == [True] * 5


def test_the_model_server_is_sent_the_same(pair: Pair) -> None:
    for body in SENT:
        _as_before(pair, repr(body), ask(COMPLETIONS, body))
        now = pair.strata.heard[-1]
        held(body, now)
        assert now[1]["Authorization"] == "Bearer the owner's key"
        assert now[2]["model"] == "the-owners-own"
    odd = _call("plain", reasoning_effort="x" * 65)
    _as_before(pair, "an effort that is none", ask(COMPLETIONS, odd))
    held("heard", pair.strata.heard[-1])
    said = json.dumps(_call("plain")).replace('"plain"', '"plain", "name": "\\ud83d"')
    halved = _as_before(pair, "half a letter", ask(COMPLETIONS, said))
    assert " 400 " in halved.splitlines()[0]
    twice = '{"n": 1, "messages": [], "messages": [{"role": "user", "content": "plain"}]}'
    _as_before(pair, "said twice", ask(COMPLETIONS, twice))
    now = pair.strata.heard
    held("all", now)


@pytest.mark.parametrize("stream", [False, True])
def test_a_call_names_no_file_or_address_to_the_model_server(pair: Pair, *, stream: bool) -> None:
    """The model server opens those by itself, on the owner's PC."""
    picture = {"type": "image_url", "image_url": {"url": "data:image/png;base64,eA=="}}
    text = {"type": "text", "text": "Look"}
    said = {"role": "user", "content": "plain"}

    def body(content: object, **more: object) -> dict[str, object]:
        messages = [{"role": "user", "content": content}, said]
        return {"messages": messages, "stream": stream, **more}

    for content in (None, "words", [], [picture], [text, picture]):
        _as_before(pair, repr(content), ask(COMPLETIONS, body(content)))
        now = pair.strata.heard.pop()
        held("all", now)
        assert now[2]["messages"][0]["content"] == content
    for content in ([text, {"type": "image_url", "image_url": {"url": "/home/me/x.png"}}], 5):
        said_no = _as_before(pair, repr(content), ask(COMPLETIONS, body(content)))
        assert " 400 " in said_no.splitlines()[0]
    # What is said twice is read in one way by one server and in another by the next.
    outside, inside = '{"url": "/home/me/x.png"}', json.dumps(picture["image_url"])
    for one, other in ((outside, inside), (inside, outside)):
        for name in ("image_url", "image\\u005furl"):
            part = f'{{"type": "image_url", "{name}": {one}, "image_url": {other}}}'
            words = f'{{"messages": [{{"role": "user", "content": [{part}]}}]}}'
            assert b"HTTP/1.1 400 " in pair.side.send(ask(COMPLETIONS, words)(pair.side))
    assert not pair.strata.heard
    own = {"strata_prefix": 1, "strata_mcp": True, "strata_tune": {"a": 1}}
    _as_before(pair, "its own", ask(COMPLETIONS, body("x", **own)))
    assert not [name for name in pair.strata.heard[-1][2] if name.startswith("strata_")]


def test_a_call_that_nests_too_deep_is_refused(pair: Pair) -> None:
    side = pair.side
    for depth, status in ((100, 200), (200, 400), (1_000_000, 400)):
        deep = "[" * depth + "]" * depth
        said_before = '{"role": "user", "content": "[[["}, {"role": "user", "content": "plain"}'
        words = f'{{"tools": [{{"a": {deep}}}], "messages": [{said_before}]}}'
        said = side.send(ask(COMPLETIONS, words)(side))
        assert said.startswith(f"HTTP/1.1 {status} ".encode()), depth
    assert len(pair.strata.heard) == 1


def memory(side: Side, what: str = "VmRSS") -> int:
    """Return how much memory the program holds now, in MiB."""
    status = Path(f"/proc/{side.server.pid}/status").read_text(encoding="ascii")
    return int(re.findall(rf"{what}:\s+(\d+) kB", status)[0]) // 1024


def peak(side: Side) -> int:
    """Return the most memory the program has held, in MiB."""
    return memory(side, "VmHWM")


def forget_peak(side: Side) -> None:
    """Begin to measure the most memory anew, from what the program holds now."""
    Path(f"/proc/{side.server.pid}/clear_refs").write_text("5", encoding="ascii")


@pytest.mark.parametrize("ends", ["]}", "}"])  # and one that is no JSON at its very end
def test_many_small_values_take_no_more_memory_than_the_body(pair: Pair, ends: str) -> None:
    side = pair.side
    before = peak(side)
    size = 8 * 1024 * 1024
    many = '{"":0},' * (size // 7)
    said = '{"role": "user", "content": "no usage"}'
    call = f'{{"messages": [{said}], "tools": [{many} {{}}{ends}'
    status = 200 if ends == "]}" else 400
    assert f" {status} ".encode() in side.send(ask(COMPLETIONS, call)(side))[:20]
    named = ",".join(f'"{number}":0' for number in range(size // 12))
    assert b" 400 " in side.send(ask(COMPLETIONS, f"{{{named}}}")(side))[:20]
    calls = f'[{{"role": "assistant", "tool_calls": [{many} {{}}]}}, {said}]'
    guessed = f'{{"stream": true, "messages": {calls}}}'  # what it cost is a guess
    assert b" 200 " in side.send(ask(COMPLETIONS, guessed)(side))[:20]
    assert peak(side) - before < 80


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


def test_a_call_that_cannot_be_counted_is_not_given_away(pair: Pair) -> None:
    cannot_count(pair)
    whole = pair.side.send(ask(COMPLETIONS, _call("plain"))(pair.side))
    assert b" you" not in whole
    streamed = pair.side.send(ask(COMPLETIONS, _call("plain", stream=True))(pair.side))
    assert b"[DONE]" not in streamed
    assert b"usage" not in streamed


def test_what_is_no_call_is_refused_and_not_sent(pair: Pair) -> None:
    for body in REFUSED:
        said = _as_before(pair, repr(body), ask(COMPLETIONS, body))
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
        said = _as_before(pair, name, step)
        assert f" {status} " in said.splitlines()[0], name
    assert not pair.strata.heard
    assert len(calls_of(pair)) == 1  # the seeded one


def test_limits_and_warnings_are_the_same(pair: Pair) -> None:
    step = ask(COMPLETIONS, _call("plain", stream=True))
    limits = pair.side.site.usage_store().limits
    five, week = limits.t1.five_hours or 0, limits.t1.week or 0
    for name, more, status, words in (
        ("near five hours", int(five * 0.8), 200, "X-Jarvis-Usage-Warning: You've used 80% of"),
        ("a tenth on", five // 10, 200, "X-Jarvis-Usage-Warning: You've used 90% of your 5-hour"),
        ("past five hours", five // 10, 429, "You've reached your 5-hour limit."),
        ("past the week", week, 429, "You've reached your weekly limit."),
    ):
        usage = pair.side.site.usage_store()
        usage.record(pair.side.kept["tester profile"], Spent(more, 0, 0))
        said = _as_before(pair, name, step)
        assert f" {status} " in said.splitlines()[0], name
        assert words in said, name


def test_the_model_list_is_the_same(pair: Pair) -> None:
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
        pair.strata.listed = json.dumps(listed).encode()
        said = _as_before(pair, repr(listed), ask(MODELS))
        assert (" 502 " in said) == (listed in ({"data": None}, [], "words")), listed
    pair.strata.status = 500
    _as_before(pair, "failing", ask(MODELS))
    _as_before(pair, "with a query", ask(MODELS + "?a"))


def test_a_model_server_that_is_not_there_is_told_as_not_started(tmp_path: Path) -> None:
    with model_pair(tmp_path / "gone") as pair:
        address = pair.strata.address
    said: list[str] = []
    config = ModelConfig(base_url=address, model="m")  # nobody listens there any more
    with serving(tmp_path / "away", model=StrataModel(config, "k")) as side:
        sign_in(side, "tester")
        steps = (
            ask(COMPLETIONS, _call("plain")),
            ask(COMPLETIONS, _call("plain", stream=True)),
            ask(MODELS),
        )
        said.extend(_alike(side.send(step(side))) for step in steps)
        assert not side.site.usage_store().calls(side.kept["tester profile"])[1:]
    held("said", said)
    assert all("Jarvis-Dispatch: not-started" in reply for reply in said[:2])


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
def _far(root: Path, *, shows: tuple[Path, Path], trusts: Path) -> Generator[Pair]:
    """A model server on another machine, as far as the settings say, over TLS."""
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(*shows)
    strata = Strata()
    with strata.serving(tls):
        config = ModelConfig(base_url=strata.address, model="far", request_timeout_s=5)
        model = StrataModel(config, "the owner's key", remote=True, tls_ca=trusts)
        with serving(root, model=model) as side:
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
        with _far(tmp_path / name, shows=shows, trusts=trusts) as pair:
            pair.strata.listed = b'{"data": [{"id": "m"}]}'
            steps = [ask(COMPLETIONS, _call("plain", stream=stream)) for stream in (True, False)]
            said = [_alike(pair.side.send(step(pair.side))) for step in (*steps, ask(MODELS))]
            assert len(pair.strata.heard) == (3 if status == 200 else 0), name
        held(name, said)
        assert f" {status} " in said[0].splitlines()[0], name


def test_a_certificate_that_is_renewed_counts_at_once(tmp_path: Path) -> None:
    made = tmp_path / "made"
    own, leaf = _certificate(made), _certificate(made, signs=False)
    trusted = made / "trusted.pem"
    trusted.write_bytes(leaf[0].read_bytes())
    step = ask(COMPLETIONS, _call("plain"))
    with _far(tmp_path / "side", shows=own, trusts=trusted) as pair:
        assert b" 503 " in pair.side.send(step(pair.side))[:20]
        trusted.write_bytes(own[0].read_bytes())
        assert b" 200 " in pair.side.send(step(pair.side))[:20]


def test_a_trusted_certificate_that_runs_out_counts_no_longer(tmp_path: Path) -> None:
    made = tmp_path / "made"
    soon = 4 / 86_400  # days
    signer = _certificate(made, days=soon)
    ends = time.time() + 4
    signed = _certificate(made, signs=False, by=signer[0].stem)
    with _far(tmp_path / "side", shows=signed, trusts=signer[0]) as pair:

        def answers(how: str) -> bytes:
            return pair.side.send(ask(COMPLETIONS, _call(how, stream=True))(pair.side))

        assert b"Hi" in answers("breaks")  # and the connection with it
        assert time.time() < ends
        time.sleep(ends + 1.1 - time.time())  # it counts whole seconds
        assert b" 503 " in answers("plain")[:20]


def test_a_model_server_elsewhere_must_be_on_a_private_network(tmp_path: Path) -> None:
    # An address of the documentation's own, which nobody has.
    config = ModelConfig(model="far", request_timeout_s=5)
    config = config.model_copy(update={"base_url": "https://192.0.2.1/v1"})
    model = StrataModel(config, "k", remote=True)
    with serving(tmp_path, model=model) as side:
        sign_in(side, "tester")
        began = time.monotonic()
        steps = (ask(COMPLETIONS, _call("plain")), ask(MODELS))
        said = [_alike(side.send(step(side))) for step in steps]
        assert time.monotonic() - began < 1.5  # nobody was called
        assert len(side.site.usage_store().calls()) == 1
    held("said", said)
    assert all(" 502 " in reply.splitlines()[0] for reply in said)


def _open(pair: Pair, step: Asked) -> socket.socket:
    client = socket.create_connection(("127.0.0.1", pair.side.port), timeout=8)
    client.sendall(step(pair.side).encode())
    return client


def asked_for(pair: Pair) -> list[str]:
    """Return what each call that reached the model server asked."""
    return [body["messages"][-1]["content"] for _, _, body in pair.strata.heard if body]


@contextmanager
def taken(pair: Pair) -> Generator[None]:
    """Have a call of the owner's take the model's only turn."""
    with _open(pair, ask(COMPLETIONS, _call("waits", stream=True), "owner")) as client:
        assert b"200 OK" in client.recv(20)
        yield


def test_one_call_at_a_time_and_one_that_is_left_ends_at_once(pair: Pair) -> None:
    waits, plain = (ask(COMPLETIONS, _call(how, stream=True)) for how in ("waits", "plain"))
    with _open(pair, waits) as client:
        assert b"200 OK" in client.recv(20)
        busy = _alike(pair.side.send(plain(pair.side)))
        assert " 409 " in busy.splitlines()[0]
        assert "Jarvis-Dispatch: not-started" in busy
    assert pair.strata.left.wait(5)  # without a word more from the model
    assert wait_until(lambda: not pair.side.is_busy())
    assert wait_until(lambda: len(calls_of(pair)) == 2)
    kind, channel, _prompt, completion, _cached, _counted = calls_of(pair)[-1]
    assert (kind, channel, completion) == ("its computer", "cli", 1)
    assert " 200 " in _alike(pair.side.send(plain(pair.side))).splitlines()[0]


@pytest.mark.parametrize("which", ["account", "computer"])
def test_a_call_ends_with_the_access_of_who_asked(pair: Pair, which: str) -> None:
    # Taken away by a command of its own: this server is told of nothing.
    with _open(pair, ask(COMPLETIONS, _call("waits", stream=True))) as client:
        assert b"200 OK" in client.recv(20)
        before = len(calls_of(pair))
        ends_access(pair.side, which)
        assert pair.strata.left.wait(5)
        assert wait_until(lambda: not pair.side.is_busy())
    # Or who signs out in time would use the model for nothing.
    assert wait_until(lambda: len(calls_of(pair)) == before + 1)
    assert calls_of(pair)[-1][3] == 1


@pytest.mark.parametrize("which", ["account", "computer"])
@pytest.mark.parametrize("stream", [True, False])
def test_a_call_that_ends_before_its_first_word_is_answered(
    pair: Pair, which: str, *, stream: bool
) -> None:
    def judge(_body: object) -> None:
        reached.set()
        pair.strata.go_on.wait(5)

    reached, step = threading.Event(), ask(COMPLETIONS, _call("plain", stream=stream))
    pair.strata.judge = judge
    before = len(calls_of(pair))
    with _open(pair, step) as client:
        assert reached.wait(5)
        ends_access(pair.side, which)
        reply = client.recv(4096).decode()
    assert len(calls_of(pair)) == before + 1  # the model server may have worked on it
    assert " 503 " in reply.splitlines()[0]
    assert "jarvis-dispatch: not-started" in reply.lower()
    again = pair.side.send(step(pair.side)).decode().splitlines()[0]
    assert " 401 " in again or " 403 " in again


@pytest.mark.parametrize(  # and what the same cost in the server that was in Python
    ("how", "stream", "most"),
    [
        ("thinks", True, (10, 1)),
        ("thinks", False, (100, 7)),
        ("slowly", True, (10, 2)),
        ("slowly", False, (10, 0)),
    ],
)
def test_leaving_costs_something_and_no_more_than_before(
    pair: Pair, how: str, *, stream: bool, most: tuple[int, int]
) -> None:
    step = ask(COMPLETIONS, _call(how, stream=stream))
    with _open(pair, step) as client:
        assert wait_until(lambda: bool(pair.strata.heard))
        if how == "slowly" and stream:
            assert b"200 OK" in client.recv(20)
    settle(0.1)
    pair.strata.go_on.set()
    assert wait_until(lambda: len(calls_of(pair)) == 2)
    _kind, _channel, prompt, completion, _cached, _counted = calls_of(pair)[-1]
    assert 0 < cast("int", prompt) <= most[0]
    assert cast("int", completion) <= most[1]


def test_leaving_before_the_model_server_is_reached_costs_nothing(tmp_path: Path) -> None:
    with socket.create_server(("127.0.0.1", 0), backlog=0) as full, contextlib.ExitStack() as held:
        for _ in range(2):  # it takes nobody, and has no room for another who waits
            waiting = held.enter_context(socket.socket())
            waiting.setblocking(False)
            waiting.connect_ex(full.getsockname())
        address = f"http://127.0.0.1:{full.getsockname()[1]}/v1"
        config = ModelConfig(base_url=address, model="m", request_timeout_s=30)
        with serving(tmp_path, model=StrataModel(config, "k")) as side:
            sign_in(side, "tester")
            step = ask(COMPLETIONS, _call("plain", stream=True))
            with socket.create_connection(("127.0.0.1", side.port)) as client:
                client.sendall(step(side).encode())
                assert wait_until(side.is_busy)
                settle(0.3)
            assert wait_until(lambda: not side.is_busy())
            settle(0.1)
            assert len(side.site.usage_store().calls()) == 1  # the seeded one


def test_the_next_call_finds_the_turn_free(pair: Pair) -> None:
    side = pair.side
    for stream in (True, False):
        step = ask(COMPLETIONS, _call("plain", stream=stream))
        assert all(b"HTTP/1.1 200 " in side.send(step(side)) for _ in range(30))


def test_a_call_left_in_line_is_never_sent(pair: Pair) -> None:
    side, step = pair.side, ask(COMPLETIONS, _call("plain", stream=True))
    with taken(pair):
        with _open(pair, step):
            assert wait_until(lambda: side.line()["waiting"] == 1)
            time.sleep(0.1)
        assert wait_until(lambda: side.line() == {"slots": 1, "running": 1, "waiting": 0})
    assert asked_for(pair) == ["waits"]


@pytest.mark.parametrize("which", ["account", "computer"])
def test_a_call_whose_access_ends_in_line_is_never_sent(pair: Pair, which: str) -> None:
    side, step = pair.side, ask(COMPLETIONS, _call("plain", stream=True))
    with taken(pair):
        waits = _open(pair, step)
        assert wait_until(lambda: side.line()["waiting"] == 1)
        ends_access(side, which)
    with waits as client:
        assert " 503 " in client.recv(4096).decode().splitlines()[0]
    assert asked_for(pair) == ["waits"]
    assert len(calls_of(pair)) == 2  # the one from before, and the one that took the turn


def test_a_call_is_logged_with_its_tokens_and_not_a_word(tmp_path: Path) -> None:
    with model_pair(tmp_path) as pair:
        for how in ("plain", "no usage", "refuses fails", "refuses too long"):
            pair.side.send(ask(COMPLETIONS, _call(how, stream=True))(pair.side))
        pair.side.send(ask(COMPLETIONS, _call("plain"))(pair.side))
    lines = [json.loads(line) for line in log_text().splitlines()]
    keys = ("outcome", "prompt_tokens", "cached_tokens", "completion_tokens")
    ended = [line for line in lines if line.get("event") == "gateway.call.ended"]
    seen = [tuple(line.get(key) for key in keys) for line in ended]
    assert all(line["waited_ms"] >= 0 and line["duration_ms"] >= 0 for line in ended)
    assert not any(words in log_text() for words in ("no usage", "the owner's key"))
    held("seen", seen)
    assert [outcome for outcome, *_ in seen] == ["ok", "ok", "failed", "failed", "ok"]
