"""The gateway a tester's signed-in computer reaches the model through (ADR 0061).

Signed-in devices can also request web searches and page reads.
Model routes `/gateway/v1/models` and `/gateway/v1/chat/completions` answer the
same OpenAI-compatible contract Strata does (ADR 0020), for a valid access token alone, never a
web chat cookie. The account must still be approved, have accepted the terms and not be paused,
and be under its usage limits. A call waits in the web chat's own line for a model turn, one call
an account at a time, goes to Strata with the owner's key and no pinned prefix, and is cut off
when the computer goes away. What a call said is never kept: the usage store keeps who, which
computer, when and how many tokens. A computer's conversations stay on it; the web chat's stay
in the web chat (ADR 0061, separate sessions).
"""

import contextlib
import json
import logging
import math
import re
import select
import socket
import threading
import time
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Final, Protocol
from uuid import uuid4

from jarvis import contract
from jarvis.client.research import ROUTES as WEB_ROUTES
from jarvis.jsonutil import obj
from jarvis.model import ModelError, RelayConnectError, RelayError
from jarvis_host.webchat import maintenance, weblog
from jarvis_host.webchat.chat import ChatBusyError, ChatDrainingError, ChatStoppedError
from jarvis_host.webchat.gateway_filter import Asker, request_words
from jarvis_host.webchat.gateway_research import ResearchGateway
from jarvis_host.webchat.usage import PAUSED, Spent, Usage, UsageStore

if TYPE_CHECKING:
    from collections.abc import Callable
    from email.message import Message
    from io import BufferedIOBase

    from jarvis.config import TestersConfig
    from jarvis.model import Relayed
    from jarvis_host.webchat.chat import ChatService
    from jarvis_host.webchat.device_api import Standing
    from jarvis_host.webchat.devices import Computer, DeviceStore

LOG = logging.getLogger(__name__)
MODELS = "/gateway/v1/models"
COMPLETIONS = "/gateway/v1/chat/completions"
USAGE = "/gateway/v1/usage"
TEXTS: dict[str, str] = contract.TEXTS["gateway"]
GATEWAY_ROUTES = frozenset({MODELS, COMPLETIONS, USAGE, *WEB_ROUTES})
_CALL: Final = contract.LIMITS["model_call"]
_PICTURE: Final = re.compile(rf"data:image/(?:{'|'.join(_CALL['pictures'])});base64,")
MAX_CALL_BODY: int = _CALL["bytes"]  # a conversation with its pictures
BODY_S = 60.0  # the whole body arrives within this
WRITE_S = 30.0
BUSY_RETRY_S = 2
CHARS_A_TOKEN = 4  # a guess, for a call whose computer left before Strata said what it cost
# Strata's answers a computer may see as they are: a request it refused (a prompt too long),
# and the model still loading. Anything else is the owner's server's business.
_PASSED_ON = frozenset({HTTPStatus.BAD_REQUEST, HTTPStatus.REQUEST_ENTITY_TOO_LARGE, 503})
STANDING_REFUSALS: dict[str, tuple[int, str, str]] = {
    "revoked": (
        HTTPStatus.UNAUTHORIZED,
        "invalid_token",
        TEXTS["revoked"],
    ),
    "terms": (
        HTTPStatus.FORBIDDEN,
        "terms",
        TEXTS["terms"],
    ),
    "paused": (HTTPStatus.FORBIDDEN, "paused", PAUSED),
    "maintenance": (HTTPStatus.SERVICE_UNAVAILABLE, "maintenance", maintenance.WORDS),
}
_MODEL_KEYS = ("status", "context_length")
# What a computer is told the model is called: Diagnostics names no model either.
_MODEL_ID, _MODEL_LABEL = "jarvis", "Jarvis"


type Refusal = tuple[int, dict[str, object], tuple[tuple[str, str], ...]]


class CompletionExchange(Protocol):
    """Model input and output shared by HTTP and the native CLI socket."""

    def gone(self) -> bool:
        """Return whether the client left while waiting."""
        ...

    def read_json(self) -> dict[str, Any]:
        """Read a request body."""
        ...

    def answer(self, status: int, data: object, extra: tuple[tuple[str, str], ...] = ()) -> None:
        """Send a complete result or refusal."""
        ...

    def head(
        self,
        status: int,
        extra: tuple[tuple[str, str], ...] = (),
        *,
        length: int | None = None,
        kind: str = "application/json",
    ) -> None:
        """Begin a result with response metadata."""
        ...

    def write(self, data: bytes) -> None:
        """Send the body of a non-streaming response."""
        ...

    def chunk(self, data: bytes) -> None:
        """Send one piece of a streaming result."""
        ...

    def end(self) -> None:
        """Finish a streamed result."""
        ...


def bearer(headers: Message) -> str:
    """The access token a computer sent (`Authorization: Bearer`), or ""."""
    values = headers.get_all("Authorization") or []
    if len(values) == 1 and values[0].startswith("Bearer "):
        return values[0].removeprefix("Bearer ").strip()
    return ""


@dataclass(frozen=True, slots=True)
class Exchange:
    """One HTTP request on its socket: the gateway reads its body and writes its answer."""

    method: str
    path: str
    headers: Message
    body: BufferedIOBase
    sock: socket.socket

    def gone(self) -> bool:
        """Whether the computer closed the connection (it sends nothing more while it waits)."""
        try:
            readable, _, _ = select.select([self.sock], [], [], 0)
            return bool(readable) and not self.sock.recv(1, socket.MSG_PEEK)
        except OSError, ValueError:
            return True

    def _write(self, data: bytes) -> None:
        self.sock.settimeout(WRITE_S)
        self.sock.sendall(data)

    def head(
        self,
        status: int,
        extra: tuple[tuple[str, str], ...] = (),
        *,
        length: int | None = None,
        kind: str = "application/json",
    ) -> None:
        """Send the status line and headers: a known length, or chunks to follow."""
        lines = [
            f"HTTP/1.1 {status} {HTTPStatus(status).phrase}",
            f"Content-Type: {kind}",
            "Cache-Control: no-store",
            "X-Content-Type-Options: nosniff",
            "Connection: close",
            f"Content-Length: {length}" if length is not None else "Transfer-Encoding: chunked",
            *(f"{name}: {value}" for name, value in extra),
        ]
        self._write(("\r\n".join(lines) + "\r\n\r\n").encode())

    def answer(self, status: int, data: object, extra: tuple[tuple[str, str], ...] = ()) -> None:
        """Send a whole JSON answer."""
        payload = json.dumps(data).encode()
        self.head(status, extra, length=len(payload))
        self._write(payload)

    def write(self, data: bytes) -> None:
        """Send part of an answer whose length was given."""
        self._write(data)

    def chunk(self, data: bytes) -> None:
        """Send one piece of a streamed answer."""
        if data:
            self._write(f"{len(data):x}\r\n".encode() + data + b"\r\n")

    def end(self) -> None:
        """End a streamed answer."""
        self._write(b"0\r\n\r\n")

    def read_json(self, *, max_bytes: int = MAX_CALL_BODY) -> dict[str, Any]:
        """Read a JSON object body of at most `MAX_CALL_BODY` bytes.

        Raises:
            ValueError: there is no such body.
        """
        lengths = self.headers.get_all("Content-Length") or []
        if (
            len(lengths) != 1
            or self.headers.get("Transfer-Encoding")
            or self.headers.get_content_type() != "application/json"
            or not lengths[0].isdigit()
            or not 0 < int(lengths[0]) <= max_bytes
        ):
            raise ValueError
        self.sock.settimeout(BODY_S)
        data = self.body.read(int(lengths[0]))
        body = json.loads(data)
        if not isinstance(body, dict):
            raise ValueError  # ruff: ignore[type-check-without-type-error] - one refusal for any bad body
        return body


def error(message: str, kind: str, **more: object) -> dict[str, object]:
    """An OpenAI-shaped error answer; the log gets its `kind`."""
    weblog.refused("gateway-call", kind)
    return {"error": {"message": message, "type": kind, **more}}


def _messages(raw: object) -> list[dict[str, Any]] | None:
    """The messages of a call made anew from what each may hold, or None when one holds more.

    The model server may open a path or an address in a message by itself, on the owner's PC and
    network. So a picture is here as its own bytes, and nothing unknown goes on.
    """
    if not isinstance(raw, list) or not raw:
        return None
    messages = [known for message in raw if (known := _message(message)) is not None]
    return messages if len(messages) == len(raw) else None


def _message(raw: object) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    message = {name: raw[name] for name in _CALL["message_fields"] if name in raw}
    for name, value in message.items():
        parts = {"content": _is_part, "tool_calls": _is_object}.get(name)
        if isinstance(value, list) and parts is not None:
            if not all(map(parts, value)):
                return None
        elif not (value is None or (isinstance(value, str) and name != "tool_calls")):
            return None
    return message


def _is_object(value: object) -> bool:
    return isinstance(value, dict)


def _is_word(value: object) -> bool:
    return isinstance(value, str)


def _is_integer(value: object) -> bool:
    return type(value) is int and -(2**63) <= value < 2**63


# What each field of a call may be. A model server may take another type for something else: it
# streams for `"stream": 1`, which this server would not count as a stream.
_IS: Final[dict[str, Callable[[Any], bool]]] = {
    "messages": lambda value: isinstance(value, list),
    "yes_no": lambda value: isinstance(value, bool),
    "integer": _is_integer,
    "number": lambda value: isinstance(value, float) or _is_integer(value),
    "word": _is_word,
    "words": lambda value: (
        _is_word(value) or (isinstance(value, list) and all(map(_is_word, value)))
    ),
    "choice": lambda value: _is_word(value) or _is_object(value),
    "object": _is_object,
    "objects": lambda value: isinstance(value, list) and all(map(_is_object, value)),
}
_FIELDS: Final = {name: _IS[kind] for kind, names in _CALL["fields"].items() for name in names}


def _can_be_sent(call: dict[str, Any]) -> bool:
    """Whether each number of it is finite and each letter whole."""
    try:
        json.dumps(call, ensure_ascii=False, allow_nan=False).encode()
    except ValueError:
        return False
    return True


def _is_part(part: object) -> bool:
    """Whether it is a text, or a picture that is here itself."""
    match part:
        case {"type": "text", "text": str(), **more}:
            return not more
        case {"type": "image_url", "image_url": {"url": str(url), **beside}, **more}:
            return bool(_PICTURE.match(url)) and not beside and not more
        case _:
            return False


def _counted_guess(body: dict[str, Any], pieces: int) -> Spent:
    """What a call cost when its computer left before Strata said: the body's size, the pieces."""
    size = len(json.dumps(body.get("messages", [])))
    return Spent(prompt=math.ceil(size / CHARS_A_TOKEN), completion=pieces)


@dataclass(frozen=True, slots=True)
class Gateway:
    """Who may call, how much, and through which line and model."""

    devices: DeviceStore
    usage: UsageStore
    chat: ChatService
    limits: TestersConfig
    clock: Callable[[], float] = time.time
    research: ResearchGateway = field(default_factory=ResearchGateway)

    def serve(self, exchange: Exchange, standing: Callable[[str], Standing]) -> None:
        """Answer one gateway request on its socket; a computer that left is let go quietly."""
        with contextlib.suppress(OSError):
            self._serve(exchange, standing)

    def _serve(self, exchange: Exchange, standing: Callable[[str], Standing]) -> None:
        wanted = "GET" if exchange.path in {MODELS, USAGE} else "POST"
        if exchange.path not in GATEWAY_ROUTES or wanted != exchange.method:
            exchange.answer(HTTPStatus.NOT_FOUND, error("No such route.", "not_found"))
            return
        computer = self.authorize(bearer(exchange.headers), standing)
        if isinstance(computer, tuple):
            exchange.answer(*computer)
            return
        used = self.usage.usage(computer.profile)
        if exchange.path == USAGE:
            exchange.answer(HTTPStatus.OK, {**used.entry(), "warn_at": self.limits.warn_at})
        elif exchange.path == MODELS:
            self._models(exchange)
        elif refused := self._refusal(used):
            exchange.answer(*refused)
        else:
            self._dispatch(exchange, computer, used)

    def authorize(self, access: str, standing: Callable[[str], Standing]) -> Computer | Refusal:
        """Apply the same device and account gate to each HTTP or socket request."""
        computer = self.devices.check(access)
        if computer is None:
            return (
                HTTPStatus.UNAUTHORIZED,
                error(TEXTS["sign_in"], "invalid_token"),
                (("WWW-Authenticate", 'Bearer error="invalid_token"'),),
            )
        state = standing(computer.profile)
        if state == "ok":
            return computer
        if state == "revoked":
            self.devices.revoke(computer.id)
        status, kind, words = STANDING_REFUSALS[state]
        return status, error(words, kind), ()

    def complete_socket(
        self, exchange: CompletionExchange, access: str, standing: Callable[[str], Standing]
    ) -> None:
        """Revalidate identity and quota before using the ordinary completion path."""
        computer = self.authorize(access, standing)
        if isinstance(computer, tuple):
            exchange.answer(*computer)
            return
        used = self.usage.usage(computer.profile)
        if refused := self._refusal(used):
            exchange.answer(*refused)
            return
        self._complete(exchange, computer, used)

    def _dispatch(self, exchange: Exchange, computer: Computer, used: Usage) -> None:
        if exchange.path in WEB_ROUTES:
            owner = self.usage.owner(computer.profile)
            asker = Asker(computer.id, computer.profile, owner, self.chat, exchange.gone)
            self.research.serve(exchange, asker)
        else:
            self._complete(exchange, computer, used)

    def _refusal(self, used: Usage) -> Refusal | None:
        blocking = used.blocking()
        if blocking is None:
            return None
        window, resets = blocking
        now = self.clock()
        words = used.refusal(now)
        wait = str(max(1, math.ceil(resets - now)))
        body = error(words, "usage_limit", window=window, resets_at=resets)
        return HTTPStatus.TOO_MANY_REQUESTS, body, (("Retry-After", wait),)

    def _models(self, exchange: Exchange) -> None:
        """List the served model as Strata does, without its name or what only the server needs."""
        model = self.chat.model
        try:
            with model.relay("GET", "/models") as answer:
                listed = None if answer.failed else json.loads(answer.content()).get("data", [])
        except ModelError, ValueError, AttributeError, OSError:
            listed = None
        if listed is None:
            exchange.answer(HTTPStatus.BAD_GATEWAY, error(TEXTS["model_silent"], "upstream"))
            return
        data = []
        if isinstance(listed, list) and listed and isinstance(listed[0], dict):
            first = listed[0]
            reads = obj(first.get("architecture")).get("input_modalities")
            data = [
                {
                    "id": _MODEL_ID,
                    "object": "model",
                    "display_name": _MODEL_LABEL,
                    **{key: first[key] for key in _MODEL_KEYS if key in first},
                    # The CLI sends pictures and its own page checks only to a model that sees.
                    "vision": isinstance(reads, list) and "image" in reads,
                }
            ]
        exchange.answer(HTTPStatus.OK, {"object": "list", "data": data})

    def prepared(self, body: dict[str, Any]) -> dict[str, Any] | None:
        """The call as it goes to Strata: the owner's model, nothing set of Strata, a capped reply.

        None when it is no chat completion at all, or holds what the model server might open or
        take for something else.
        """
        sent = {name: body[name] for name in _FIELDS if body.get(name) is not None}
        messages = _messages(sent.get("messages"))
        if messages is None or not all(_FIELDS[name](value) for name, value in sent.items()):
            return None
        sent["messages"] = messages
        if (known := sent.get("chat_template_kwargs")) is not None:
            fields = _CALL["template_fields"]
            sent["chat_template_kwargs"] = {
                name: known[name] for name in fields if isinstance(known.get(name), bool)
            }
        model = self.chat.model
        sent["model"] = model.config.model
        if isinstance(effort := sent.get("reasoning_effort"), str):
            sent["reasoning_effort"] = model.route_effort(effort)
        cap = self.limits.reply_tokens
        for key in ("max_tokens", "max_completion_tokens"):
            asked = sent.get(key)
            if type(asked) is int and 0 < asked < cap:
                continue
            if key == "max_tokens" or key in sent:
                sent[key] = cap
        if sent.get("stream") is True:
            sent["stream_options"] = {"include_usage": True}
        return sent if _can_be_sent(sent) else None

    def _complete(self, exchange: CompletionExchange, computer: Computer, used: Usage) -> None:
        try:
            body = self.prepared(exchange.read_json())
        except ValueError, TimeoutError, RecursionError:
            body = None
        if body is None:
            exchange.answer(HTTPStatus.BAD_REQUEST, error(TEXTS["no_call"], "invalid_request"))
            return
        self.research.filter.recent.said(computer.id, request_words(body["messages"]))
        line_key = f"{computer.profile}:cli"
        if self.chat.holds(line_key):
            exchange.answer(
                HTTPStatus.CONFLICT,
                error(TEXTS["running"], "busy"),
                (("Retry-After", str(BUSY_RETRY_S)), ("Jarvis-Dispatch", "not-started")),
            )
            return
        extra = (
            (("X-Jarvis-Usage-Warning", warning),)
            if (warning := used.warning(self.limits.warn_at))
            else ()
        )
        stop = threading.Event()

        call = weblog.GatewayCall()

        def count(spent: Spent) -> None:  # before the answer ends, so no call outruns its count
            call.spent = spent
            self.usage.record(computer.profile, spent, device=computer.id, channel="cli")

        try:
            with self.chat.claim(line_key, uuid4().hex, stop, lambda _place: exchange.gone()):
                call.begins()
                self._forward(exchange, body, extra, count)
        except ChatBusyError, ChatDrainingError:
            call.busy = True
            exchange.answer(
                HTTPStatus.SERVICE_UNAVAILABLE,
                error(TEXTS["busy"], "busy"),
                (("Retry-After", str(BUSY_RETRY_S)), ("Jarvis-Dispatch", "not-started")),
            )
            return
        except ChatStoppedError:  # the computer left while it waited: nothing was sent on
            return
        finally:
            call.ended(exchange.gone)

    def _forward(
        self,
        exchange: CompletionExchange,
        body: dict[str, Any],
        extra: tuple[tuple[str, str], ...],
        count: Callable[[Spent], None],
    ) -> None:
        """Send the call to Strata and its answer back, counting what it cost as it ends."""
        model = self.chat.model
        try:
            streamed = body.get("stream") is True
            with model.relay("POST", "/chat/completions", body, stream=streamed) as answer:
                if streamed:
                    self._relay_stream(exchange, body, answer, extra, count)
                    return
                content = answer.content()
        except RelayConnectError:
            exchange.answer(
                HTTPStatus.SERVICE_UNAVAILABLE,
                error(TEXTS["model_unreached"], "upstream"),
                (("Retry-After", str(BUSY_RETRY_S)), ("Jarvis-Dispatch", "not-started")),
            )
            return
        except (ModelError, OSError) as exc:
            LOG.warning("a gateway call could not reach the model server")
            if isinstance(exc, RelayError):  # it was sent, and may have been worked on
                count(_counted_guess(body, 0))
            exchange.answer(HTTPStatus.BAD_GATEWAY, error(TEXTS["model_silent"], "upstream"))
            return
        if not self._passed(exchange, answer):
            return
        reply = _parse_event(content)
        usage = None if reply is None else reply.get("usage")
        count(Spent.from_usage(usage) if usage is not None else _counted_guess(body, 0))
        if reply is None:  # nobody knows what it says, such as the model's real name
            LOG.warning("the model server answered a gateway call with no answer of a model")
            exchange.answer(HTTPStatus.BAD_GATEWAY, error(TEXTS["model_failed"], "upstream"))
            return
        content = _unnamed(reply).encode()
        exchange.head(answer.status, extra, length=len(content))
        exchange.write(content)

    @staticmethod
    def _passed(exchange: CompletionExchange, answer: Relayed) -> bool:
        """Answer for Strata when it refused; return whether the answer is a success to relay."""
        if not answer.failed:
            return True
        content = answer.content()
        if answer.status in _PASSED_ON:
            retry = answer.header("Retry-After")
            extra = (("Retry-After", retry),) if retry.isdigit() else ()
            exchange.head(answer.status, extra, length=len(content))
            exchange.write(content)
        else:
            LOG.warning("the model server answered a gateway call with %s", answer.status)
            exchange.answer(HTTPStatus.BAD_GATEWAY, error(TEXTS["model_failed"], "upstream"))
        return False

    def _relay_stream(
        self,
        exchange: CompletionExchange,
        body: dict[str, Any],
        answer: Relayed,
        extra: tuple[tuple[str, str], ...],
        count: Callable[[Spent], None],
    ) -> None:
        """Pass the streamed answer on as it comes; leaving it closes Strata's stream too.

        Its cost is counted as Strata reports it, before that line goes on; when Strata never
        reports it (the computer left, the stream broke), a guess is counted instead.
        """
        if not self._passed(exchange, answer):
            return
        tally = _Tally(count, [], [0])
        watch = getattr(exchange, "watch_cancel", None)
        guard = watch(answer.close) if callable(watch) else contextlib.nullcontext()
        try:
            with guard:
                exchange.head(answer.status, extra, kind="text/event-stream")
                _pass_on(exchange, answer, tally)
            # Nobody listens for a cancel now: the next message may be the next call.
            tally.finish(body)
            exchange.end()
        except OSError:  # the computer left: closing the stream stops the reply on Strata's side
            LOG.info("a computer left during its gateway call")
        except RelayError:
            if exchange.gone():
                LOG.info("a computer left during its gateway call")
            else:
                LOG.warning("the model server's stream broke during a gateway call")
        tally.finish(body)


@dataclass(frozen=True, slots=True)
class _Tally:
    """What a streamed call has cost so far: its count, once Strata reports it, and its pieces."""

    count: Callable[[Spent], None]
    noted: list[Spent]
    pieces: list[int]

    def finish(self, body: dict[str, Any]) -> None:
        """Charge a partial reply once when Strata did not report usage."""
        if not self.noted:
            self.count(_counted_guess(body, self.pieces[0]))
            self.noted.append(Spent())


def _pass_on(exchange: CompletionExchange, answer: Relayed, tally: _Tally) -> None:
    """Send each line of Strata's stream on, counting its cost before the line that reports it.

    Raises:
        OSError: the client left, cancelled, or the upstream model emitted a malformed event.
    """
    send_raw = getattr(exchange, "send_delta_raw", None)
    mark_done = getattr(exchange, "mark_done", None)
    if callable(send_raw) and callable(mark_done):
        for line in answer.lines():
            if not line.startswith("data:"):
                continue
            data = line.removeprefix("data:").strip()
            if data == "[DONE]":
                mark_done()
                continue
            event = _parse_event(data)
            if event is None:
                raise OSError("Invalid model event.")
            usage, piece = _cost(event)
            tally.pieces[0] += piece
            if usage is not None and not tally.noted:
                tally.count(usage)
                tally.noted.append(usage)
            send_raw(_unnamed(event))
        return
    for line in answer.lines():
        usage, piece, shown = _event(line)
        tally.pieces[0] += piece
        if usage is not None and not tally.noted:
            tally.count(usage)
            tally.noted.append(usage)
        if shown is not None:
            exchange.chunk(shown.encode() + b"\n")


def _parse_event(data: str | bytes) -> dict[str, Any] | None:
    """Read one JSON object of the model server; None when it is none."""
    try:
        event = json.loads(data)
    except ValueError, RecursionError:
        return None
    return event if isinstance(event, dict) else None


def _cost(event: dict[str, Any]) -> tuple[Spent | None, int]:
    """The usage an event carries, if any, and whether it is a piece of the reply."""
    usage = event.get("usage")
    return Spent.from_usage(usage) if isinstance(usage, dict) else None, int(
        bool(event.get("choices"))
    )


def _unnamed(event: dict[str, Any]) -> str:
    """The event or answer as a computer gets it: Strata's own, without the model's real name."""
    if "model" in event:
        event = {**event, "model": _MODEL_ID}
    return json.dumps(event, separators=(",", ":"))  # escapes: half an emoji cannot be encoded


def _event(line: str) -> tuple[Spent | None, int, str | None]:
    """Read one server-sent line: its usage, whether it is a piece, and the line to pass on.

    None for a line nobody knows: it could say anything, such as the model's real name.
    """
    if not line or line.startswith(":"):  # the end of an event, or a sign of life
        return None, 0, line[:1]
    if not line.startswith("data:"):
        return None, 0, None
    data = line.removeprefix("data:").strip()
    if data == "[DONE]":
        return None, 0, f"data: {data}"
    event = _parse_event(data)
    if event is None:
        return None, 0, None
    return *_cost(event), f"data: {_unnamed(event)}"
