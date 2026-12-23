"""OpenAI-compatible chat client for the Strata server, with non-generating health checks."""

import json
import logging
import math
import queue
import re
import ssl
import threading
import time
import weakref
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from functools import cache
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast
from urllib.parse import urlsplit

import httpx

from jarvis import contract, logfiles, statusbell
from jarvis.addresses import private_endpoint
from jarvis.config import STRATA_CONTEXT_MAX, STRATA_CONTEXT_MIN
from jarvis.efforts import Routing
from jarvis.jsonutil import obj, objs, unbroken_json
from jarvis.steplog import ModelCall

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator, Mapping
    from datetime import date
    from pathlib import Path

    from jarvis.config import ModelConfig


def short_model_name(name: object) -> str:
    """Return just a family and version, never a path or a build suffix."""
    if not isinstance(name, str) or not name.isprintable() or "/" in name or "\\" in name:
        return ""
    match = re.match(
        r"([A-Za-z]{2,24})[ _-]*[vV]?(\d{1,3}(?:\.\d{1,3}){0,2})(?=$|[ _-])", name.strip()
    )
    if not match:
        return ""
    family, version = match.groups()
    return f"{family[:1].upper()}{family[1:]} {version}"


class RamVerdict(Protocol):
    """Minimal memory-guard verdict interface used before loading a local model."""

    @property
    def short(self) -> bool:
        """Whether the load is refused for low free memory."""
        ...

    @property
    def text(self) -> str:
        """Human-readable refusal reason."""
        ...


log = logging.getLogger(__name__)

# What a call that failed is told as in the audit log.
_FAILED: dict[str, str] = contract.MODEL_SERVER["failed"]

# A load request waits as long as Strata may take to answer it: up to 3 engine starts of 900 s each
# (`engine_ready_s`), and a margin. A cold load from disk took about 110 s.
LOAD_TIMEOUT_S = 3 * 900.0 + 120.0
WARM_ATTEMPTS = 60
WARM_RETRY_S = 2.0
RETRY_AFTER_RANGE_S = (1.0, 30.0)  # what a server's `Retry-After` is clamped to while warming
SERVICE_UNAVAILABLE = 503
BAD_REQUEST = 400
DEFAULT_MAX_TOKENS = 400
REMOTE_CONNECT_S = 2.0
# A remote probe is one attempt of at most REMOTE_CONNECT_S + REMOTE_PROBE_READ_S, and its answer,
# good or bad, is reused for REMOTE_PROBE_CACHE_S, so a backend that is down costs a turn one wait.
REMOTE_PROBE_READ_S = 1.0
REMOTE_PROBE_CACHE_S = 5.0
REMOTE_RETRY_PAUSE_S = 0.5  # before the one retry of a dropped remote connection
_MODEL_ID = re.compile(r"[a-zA-Z0-9_./:@-]{1,160}")
_MODEL_STATES = frozenset({"loaded", "unloaded", "loading", "failed"})


def _tool_choice(*, require_tool: bool | str) -> str | dict[str, Any]:
    """Return the request's `tool_choice`: a named tool, any tool, or the model's own pick."""
    if isinstance(require_tool, str):
        return {"type": "function", "function": {"name": require_tool}}
    return "required" if require_tool else "auto"


class ModelError(Exception):
    """The model server could not answer."""

    refused = False  # it will not take this request, however often it is asked


class ModelCancelledError(ModelError):
    """The caller stopped waiting for the model."""


class ModelContextError(ModelError):
    """The request is longer than the model's context window, so the server refused it.

    `prompt_tokens` is the prompt's length as the server counted it, None when it did not say.
    """

    def __init__(self, message: str, *, prompt_tokens: int | None = None) -> None:
        """Keep the server's words and its count of the prompt."""
        super().__init__(message)
        self.prompt_tokens = prompt_tokens


# Strata's answer to a request that does not fit (OpenAI's wording; Strata never truncates).
_OVERFLOW = "exceeds the context window"
_PROMPT_COUNT = re.compile(r"prompt \((\d+) tokens\)")


def _overflow(response: httpx.Response) -> ModelContextError | None:
    """Return the error for a refusal because the request does not fit, else None."""
    if response.status_code != BAD_REQUEST:
        return None
    response.read()  # a streamed refusal has not been read yet
    if _OVERFLOW not in response.text:
        return None
    found = _PROMPT_COUNT.search(response.text)
    msg = _FAILED["answered"].format(status=response.status_code, why=response.text[:200])
    return ModelContextError(msg, prompt_tokens=int(found[1]) if found else None)


class ModelMissingError(ModelError):
    """The model server is down and its model file is not there (its drive not mounted, say)."""


class ModelOffError(ModelError):
    """The model server was turned off, so nothing will answer until somebody starts it."""


class ModelMemoryError(ModelError):
    """The model would not fit in the memory that is free, so loading it was refused."""


class RemoteModelError(ModelError):
    """The remote model server could not be reached or refused a request."""


class RelayError(ModelError):
    """A call relayed for someone else could not reach the model server, or its stream broke."""


class RelayConnectError(RelayError):
    """The gateway could not open a connection to the model."""


NOT_PRIVATE = "host resolves outside your own machine or private network"


@dataclass(frozen=True, slots=True)
class Relayed:
    """The model server's answer to a call relayed for someone else (the gateway, ADR 0061)."""

    response: httpx.Response

    @property
    def status(self) -> int:
        """The answer's HTTP status."""
        return self.response.status_code

    @property
    def failed(self) -> bool:
        """Whether the server refused or failed the call."""
        return self.response.is_error

    def header(self, name: str) -> str:
        """Return one header of the answer, "" when it has none."""
        return self.response.headers.get(name, "")

    def content(self) -> bytes:
        """Return the whole body, reading the rest of a stream first.

        Raises:
            RelayError: the stream broke.
        """
        try:
            return self.response.read()
        except httpx.HTTPError as exc:
            raise RelayError(str(exc)) from exc

    def lines(self) -> Iterator[str]:
        """Yield the streamed body line by line as it comes.

        Raises:
            RelayError: the stream broke.
        """
        try:
            yield from _lines(self.response.iter_text())
        except httpx.HTTPError as exc:
            raise RelayError(str(exc)) from exc

    def close(self) -> None:
        """Abort an in-flight streamed response immediately (e.g. on in-band client cancel)."""
        with suppress(httpx.HTTPError, OSError, RuntimeError):
            self.response.close()


@dataclass(frozen=True, slots=True, kw_only=True)
class ModelStatus:
    """A non-generating observation; absent metadata is kept distinct from an explicit value."""

    reachable: bool
    latency_ms: int
    state: str | None = None
    name: str | None = None
    context: int | None = None
    pictures: bool | None = None
    issue: str = ""

    def report(self, name: str, label: str = "remote model server") -> str:
        """Describe the probe without exposing the URL, key or a response body."""
        if not self.reachable:
            return f"{label} {self.issue or 'unreachable'} ({self.latency_ms} ms)"
        state = self.state or "state unknown"
        return f"{label} reachable, {self.name or name} ({state}, {self.latency_ms} ms)"


def _model_status(listed: object, latency_ms: int) -> ModelStatus:
    if listed == []:
        return ModelStatus(reachable=True, latency_ms=latency_ms, state="unloaded")
    data = objs(listed)
    if not data:
        return ModelStatus(
            reachable=False, latency_ms=latency_ms, issue="returned an invalid model list"
        )
    entry = data[0]
    state = obj(entry.get("status")).get("value")
    name = entry.get("id")
    context = entry.get("context_length")
    pictures = entry.get("vision")
    return ModelStatus(
        reachable=True,
        latency_ms=latency_ms,
        state=state if isinstance(state, str) and state in _MODEL_STATES else None,
        name=name if isinstance(name, str) and _MODEL_ID.fullmatch(name) else None,
        context=context
        if type(context) is int and STRATA_CONTEXT_MIN <= context <= STRATA_CONTEXT_MAX
        else None,
        pictures=pictures if isinstance(pictures, bool) else None,
    )


def tls_context(ca_file: Path) -> ssl.SSLContext:
    """Trust a specific CA or self-signed server certificate, with hostname verification."""
    return ssl.create_default_context(cafile=str(ca_file))


@cache
def _public_tls() -> ssl.SSLContext:
    """Trust the public CAs. Reading them takes milliseconds, which each new client would spend."""
    return httpx.create_ssl_context()


@dataclass(frozen=True, slots=True)
class Delta:
    """One piece of an answer as it is written: reply text, part of a tool call, or thinking.

    `call` is the tool call's position in the answer (None for reply text); `name` comes with a
    call's first piece and `arguments` is the next stretch of its JSON text. A `thinking` piece
    carries no words: it says the model is still thinking, so a stop need not wait for the answer.
    """

    text: str = ""
    call: int | None = None
    name: str = ""
    arguments: str = ""
    thinking: bool = False
    thought: int = 0  # characters of thinking this piece stands for (never shown)


@dataclass(frozen=True, slots=True)
class Thinking:
    """How much the model thinks before it answers: Strata's `reasoning_effort` and a cap.

    Strata closes the thinking once it reaches `tokens` and lets the model answer; the thinking
    is streamed apart from the answer (`reasoning_content`), so it is never spoken or taken for
    the reply; only the web chat shows it, beside the steps (`Hooks.thought`).
    """

    effort: Literal["low", "medium", "high"]
    tokens: int


class ChatModel(Protocol):
    """What the agent needs from a model."""

    def chat(  # ruff: ignore[too-many-parameters] - one call's settings, all keyword-only
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        require_tool: bool | str = False,
        timeout_s: float | None = None,
        on_delta: Callable[[Delta], None] | None = None,
        max_tokens: int | None = None,
        load_s: float = 0.0,
        thinking: Thinking | None = None,
    ) -> dict[str, Any]:
        """Return the assistant message; with `require_tool`, the model must call a tool.

        `require_tool` may instead name the one tool the model must call; the tool list is still
        sent whole, so the prompt the server pinned stays the same.

        `timeout_s` caps how long this one call may wait (the time the request has left);
        `load_s` is how much longer than one answer it may take, as the model must load first.
        With `on_delta`, the answer is streamed and each piece is passed to it as it arrives; an
        exception it raises ends the call and is raised from here. `max_tokens` caps the answer.
        With `thinking`, the model thinks first, within its cap; without, it answers at once.
        The message also carries `finish_reason` ("length" when the cap cut it) and `usage`
        (the server's token counts) when the server sent them.
        """
        ...

    def is_loaded(self) -> bool | None:
        """Return whether the model is in memory (None when unknown); never generates."""
        ...


def _refused(response: httpx.Response) -> bool:
    """Return whether the same request can only be refused again."""
    passing = {HTTPStatus.REQUEST_TIMEOUT, HTTPStatus.TOO_EARLY, HTTPStatus.TOO_MANY_REQUESTS}
    return response.is_client_error and response.status_code not in passing


def _message(response: httpx.Response) -> dict[str, Any]:
    """Return the assistant message of a chat completion answer.

    Raises:
        ModelError: the server refused or the answer holds no message object.
    """
    if response.is_error:  # httpx: status 400 to 599
        too_long = _overflow(response)
        if too_long is not None:
            raise too_long
        msg = _FAILED["answered"].format(status=response.status_code, why=response.text[:200])
        refusal = ModelError(msg)
        refusal.refused = _refused(response)
        raise refusal
    try:
        data = obj(response.json())
        choices = objs(data.get("choices"))
    except ValueError as exc:
        msg = _FAILED["unread"].format(why=exc)
        raise ModelError(msg) from exc
    message = choices[0].get("message") if choices else None
    if not isinstance(message, dict):
        msg = _FAILED["no_message"]
        raise ModelError(msg)
    answer = dict(cast("dict[str, Any]", message))
    finish = choices[0].get("finish_reason")
    if isinstance(finish, str):
        answer["finish_reason"] = finish
    usage = data.get("usage")
    if isinstance(usage, dict):
        answer["usage"] = usage
    timings = data.get("timings")
    if isinstance(timings, dict):
        answer["timings"] = timings
    return answer


_LINE_ENDS = re.compile(r"\r\n|\r|\n")


def _lines(texts: Iterator[str]) -> Iterator[str]:
    """Yield the lines of a stream of events, which only a line feed or a carriage return ends.

    httpx also ends one at letters that a text may hold, such as U+2028, and so tears an event.
    A line feed right after a carriage return ends the same line, also when it comes on its own.
    """
    begun: list[str] = []
    after_return = False
    for text in texts:
        *ended, rest = _LINE_ENDS.split(text.removeprefix("\n") if after_return else text)
        after_return = text.endswith("\r")
        for line in ended:
            yield "".join((*begun, line))
            begun.clear()
        begun.append(rest)
    if last := "".join(begun):
        yield last


def _events(lines: Iterator[str]) -> Iterator[dict[str, Any]]:
    """Yield the JSON events of a server-sent event stream until `[DONE]`.

    Raises:
        ModelError: an event is not a JSON object.
    """
    for line in lines:
        if not line.startswith("data:"):
            continue
        data = line.removeprefix("data:").strip()
        if data == "[DONE]":
            return
        try:
            yield obj(json.loads(data))
        except ValueError as exc:
            msg = _FAILED["unread"].format(why=exc)
            raise ModelError(msg) from exc


@dataclass(slots=True)
class _Assembly:
    """An answer put together from its streamed pieces, in the shape of a whole answer."""

    content: str = ""
    thinking: str = ""  # the model's thinking: kept for the transcript, never spoken
    calls: dict[int, dict[str, Any]] = field(default_factory=dict[int, dict[str, Any]])
    finish_reason: str = ""
    usage: dict[str, Any] = field(default_factory=dict[str, Any])
    timings: dict[str, Any] = field(default_factory=dict[str, Any])

    def add(self, delta: dict[str, Any]) -> list[Delta]:
        pieces: list[Delta] = []
        thought = delta.get("reasoning_content")
        if isinstance(thought, str) and thought:
            self.thinking += thought
            pieces.append(Delta(thinking=True, thought=len(thought)))
        text = delta.get("content")
        if isinstance(text, str) and text:
            self.content += text
            pieces.append(Delta(text=text))
        for part in objs(delta.get("tool_calls")):
            index = part.get("index")
            if not isinstance(index, int) or isinstance(index, bool):
                msg = _FAILED["no_position"]
                raise ModelError(msg)
            call = self.calls.setdefault(
                index, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}}
            )
            if isinstance(part.get("id"), str):
                call["id"] = part["id"]
            function = obj(part.get("function"))
            name = function.get("name")
            arguments = function.get("arguments")
            name = name if isinstance(name, str) else ""
            arguments = arguments if isinstance(arguments, str) else ""
            call["function"]["name"] += name
            call["function"]["arguments"] += arguments
            pieces.append(Delta(call=index, name=name, arguments=arguments))
        return pieces

    def message(self) -> dict[str, Any]:
        message: dict[str, Any] = {"role": "assistant", "content": self.content}
        if self.thinking:
            message["reasoning_content"] = self.thinking
        if self.calls:
            message["tool_calls"] = [self.calls[i] for i in sorted(self.calls)]
        if self.finish_reason:
            message["finish_reason"] = self.finish_reason
        if self.usage:
            message["usage"] = self.usage
        if self.timings:
            message["timings"] = self.timings
        return message


def _retry_after(response: httpx.Response) -> float | None:
    """Return the seconds a `Retry-After` header asks for, clamped; None without one we read."""
    try:
        asked = float(response.headers["Retry-After"])
    except KeyError, ValueError:
        return None  # absent, or an HTTP date (Strata sends seconds)
    if math.isnan(asked):
        return None
    low, high = RETRY_AFTER_RANGE_S
    return min(max(asked, low), high)


@dataclass(slots=True)
class _Loads:
    """The model loads Jarvis asked for whose answer has not come yet.

    Strata reports a model only as `loaded` or `unloaded`, also while it loads one, and answers a
    load request once the load has ended, so a load counts while its request waits.
    """

    _lock: threading.Lock = field(default_factory=threading.Lock)
    _asking: int = 0

    @contextmanager
    def asking(self) -> Generator[None]:
        """Count a load request while it waits for its answer."""
        with self._lock:
            self._asking += 1
        statusbell.ring()
        try:
            yield
        finally:
            with self._lock:
                self._asking -= 1
            statusbell.ring()

    @contextmanager
    def asking_alone(self) -> Generator[bool]:
        """Count a load request, unless one is waiting already: then yield False and count none."""
        with self._lock:
            alone = self._asking == 0
            self._asking += alone
        if alone:
            statusbell.ring()
        try:
            yield alone
        finally:
            with self._lock:
                self._asking -= alone
            if alone:
                statusbell.ring()

    def pending(self) -> bool:
        """Return whether a load request is waiting for its answer."""
        with self._lock:
            return self._asking > 0


@dataclass(slots=True)
class _Probes:
    """The last remote probe and when it was made, shared by every thread that asks."""

    _lock: threading.Lock = field(default_factory=threading.Lock)
    _status: ModelStatus | None = None
    _at: float = 0.0

    def recent(self, now: float) -> ModelStatus | None:
        """Return the last probe when it is younger than the cache time."""
        with self._lock:
            fresh = self._status is not None and 0.0 <= now - self._at < REMOTE_PROBE_CACHE_S
            return self._status if fresh else None

    def keep(self, status: ModelStatus, now: float) -> None:
        """Remember a probe made at `now`."""
        with self._lock:
            self._status, self._at = status, now


TODAY = "\nToday is "  # how the date line after the fixed prompt begins (`date_line`)
_DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_MONTHS = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)  # fmt: skip


def date_line(day: date) -> str:
    """Return the line that ends the system prompt: today's date, in English whatever the locale."""
    return f"{TODAY}{_DAYS[day.weekday()]}, {day.day} {_MONTHS[day.month - 1]} {day.year}."


# A later style or memory note may also contain the words "Today is".
_DATE_LINE = re.compile(
    rf"{TODAY}(?:{'|'.join(_DAYS)}), [0-9]{{1,2}} (?:{'|'.join(_MONTHS)}) [0-9]{{1,4}}\."
)


def _pinned(system: Mapping[str, Any]) -> dict[str, int]:
    """Return the `strata_prefix` mark: the tools and the fixed system prompt, up to its date line.

    The date changes daily, so the pin ends just before it, and a new day reads only that line
    again rather than the whole prompt and every tool schema (Strata 0.1.70: a mark it cannot
    place is logged and ignored, never refused).
    """
    text = system.get("content")
    line = _DATE_LINE.search(text) if isinstance(text, str) else None
    cut = line.start() if line else 0
    return {"message": 0, "chars": cut} if cut > 0 else {"messages": 1}


@dataclass(slots=True)
class _Unbiased:
    """The model files whose engine refused `logit_bias`; their requests go without it."""

    _lock: threading.Lock = field(default_factory=threading.Lock)
    _files: set[Path | None] = field(default_factory=set)

    def refused(self, file: Path | None) -> bool:
        """Whether the engine serving `file` refused a token bias."""
        with self._lock:
            return file in self._files

    def note(self, file: Path | None) -> None:
        """Remember that the engine serving `file` refuses token biases."""
        with self._lock:
            self._files.add(file)


# Strata's answer from an engine that takes no `logit_bias` (its Inkling engine, 0.1.72).
_NO_BIAS = "does not support token biases"


@dataclass(frozen=True, slots=True, weakref_slot=True)
class StrataModel:
    """Talks to `strata serve` over its OpenAI API."""

    config: ModelConfig
    api_key: str = field(repr=False)
    transport: httpx.BaseTransport | None = None  # tests answer in place of the server
    sleep: Callable[[float], None] = time.sleep  # tests wait without waiting
    clock: Callable[[], float] = time.monotonic  # tests move time with their sleep
    model_file: Path | None = None  # what the server loads (the run config's `--native`)
    # ... as it is now, where what the server loads changes while this client lives (a mode)
    file_of: Callable[[], Path | None] | None = None
    # Strata's `logit_bias` for every request (token ID to bias), from the served model's own
    # tokenizer (`replyguard.opener_bias`), and as it is now where the model changes (a mode)
    logit_bias: Mapping[str, float] = field(default_factory=dict[str, float])
    bias_of: Callable[[], Mapping[str, float]] | None = None
    # Which of the served model's thinking efforts each of Jarvis's is sent as (#158), from its
    # chat template, and as it is now where the model changes (a mode)
    efforts: Routing = field(default_factory=Routing)
    efforts_of: Callable[[], Routing] | None = None
    # Says whether the model fits in the memory free now, for the file the server loads; asked
    # before any load, and by a local server's request that must load it or finds it down.
    ram_guard: Callable[[Path | None], RamVerdict] | None = None
    # Says whether a local server that is down was turned off: then nothing is waited for.
    server_off: Callable[[], bool] | None = None
    remote: bool = False
    tls_ca: Path | None = None
    resolve: Callable[[str], list[str]] | None = None  # tests answer name lookups in place of DNS
    # Mark the system prompt and tools as Strata's pinned prefix (`strata_prefix`). Strata never
    # evicts a parked conversation that holds one, so a client with many conversations (the web
    # chat) leaves it off and its conversations stay evictable, least recently used first.
    pin_prefix: bool = True
    # Told of each answer `chat` returns, its `usage` with it: the web chat counts its tokens.
    on_answer: Callable[[dict[str, Any]], None] | None = None
    _loads: _Loads = field(default_factory=_Loads, init=False, repr=False, compare=False)
    _probes: _Probes = field(default_factory=_Probes, init=False, repr=False, compare=False)
    _unbiased: _Unbiased = field(default_factory=_Unbiased, init=False, repr=False, compare=False)
    _relay_lock: threading.Lock = field(
        default_factory=threading.Lock, init=False, repr=False, compare=False
    )
    _relay_pool: list[httpx.Client] = field(
        default_factory=list, init=False, repr=False, compare=False
    )

    def route_effort(self, level: str) -> str:
        """Map a Jarvis effort to the current model for both host and gateway calls."""
        routing = self.efforts if self.efforts_of is None else self.efforts_of()
        return routing.route(level)

    def bias(self) -> Mapping[str, float]:
        """Return the `logit_bias` of a request now, empty for an engine that refused one."""
        bias = self.logit_bias if self.bias_of is None else self.bias_of()
        return bias if bias and not self._unbiased.refused(self.served_file()) else {}

    def with_mode_settings(self, cfg: ModelConfig) -> StrataModel:
        """Return a copy of this client with `cfg`'s sampling and request timeout applied."""
        updated = self.config.model_copy(
            update={
                "temperature": cfg.temperature,
                "thinking_temperature": cfg.thinking_temperature,
                "request_timeout_s": cfg.request_timeout_s,
            }
        )
        return self if updated == self.config else replace(self, config=updated)

    def file_missing(self) -> bool:
        """Return whether the server's model file is known and not there."""
        file = self.served_file()
        return file is not None and not file.is_file()

    def served_file(self) -> Path | None:
        """Return the model file the server loads now, when known."""
        return self.model_file if self.file_of is None else self.file_of()

    def _no_room(self) -> str:
        """Return why the model must not load now, or "" (also for a remote server's).

        Nothing is refused while a load of this client waits for its answer, or while the server
        has the model: its memory is no longer in what is available, so it would look too big.
        """
        if self.remote or self.ram_guard is None or self._loads.pending():
            return ""
        verdict = self.ram_guard(self.served_file())
        if not verdict.short or self._listing()[1] in {"loaded", "loading"}:
            return ""
        record = getattr(verdict, "record_refusal", None)
        if callable(record):
            return str(record("model load"))
        return verdict.text

    def _load_refused(self) -> bool:
        """Return whether a load must not be asked for now, saying why in the log."""
        why = self._no_room()
        if why:
            log.warning("the model was not loaded: %s", why)
        return bool(why)

    def _client(self, timeout: float, *, connect: float | None = None) -> httpx.Client:
        """Return a client for one request; a remote one first checks where its host leads.

        Raises:
            RemoteModelError: the remote host's name does not resolve to private addresses only.
        """
        if self.remote:
            host = urlsplit(self.config.base_url).hostname or ""
            if not private_endpoint(host, self.resolve):
                msg = _FAILED["elsewhere"]
                raise RemoteModelError(msg)
        return httpx.Client(
            base_url=self.config.base_url,
            headers={"Authorization": f"Bearer {self.api_key}"},
            timeout=httpx.Timeout(
                timeout, connect=min(timeout, REMOTE_CONNECT_S) if connect is None else connect
            )
            if self.remote
            else timeout,
            verify=_public_tls() if self.tls_ca is None else tls_context(self.tls_ca),
            trust_env=False,
            transport=self.transport,
        )

    def _local_relay_client(self) -> httpx.Client:
        with self._relay_lock:
            if not self._relay_pool:
                client = self._client(self.config.request_timeout_s)
                weakref.finalize(self, client.close)
                self._relay_pool.append(client)
            return self._relay_pool[0]

    @contextmanager
    def _relay_client(self) -> Generator[httpx.Client]:
        if not self.remote and self.transport is None:
            yield self._local_relay_client()
            return
        with self._client(self.config.request_timeout_s) as client:
            yield client

    @contextmanager
    def relay(
        self, method: str, path: str, body: dict[str, Any] | None = None, *, stream: bool = False
    ) -> Generator[Relayed]:
        """Send someone else's call (the web chat's gateway, ADR 0061) and hold its answer open.

        It goes with the key, trust and address checks the model's own calls use. Leaving the
        block closes the answer, which stops a streamed reply on the server's side.

        Raises:
            RelayConnectError: connection setup failed before sending the request.
            RelayError: the server could not be reached, or its stream broke.
        """
        opened = False
        try:
            with (
                self._relay_client() as client,
                client.stream(
                    method, path, json=body, timeout=self.config.request_timeout_s
                ) as response,
            ):
                opened = True
                if not stream:
                    response.read()
                yield Relayed(response)
        except httpx.HTTPError as exc:
            if not opened and isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout):
                raise RelayConnectError("Model connection failed.") from exc
            raise RelayError(str(exc)) from exc

    def probe(self) -> ModelStatus:
        """Read /models with a short timeout; a remote server gets one attempt and a cached answer.

        A remote answer, also a failure, is kept for `REMOTE_PROBE_CACHE_S`, so a turn, a status
        and the voice loop do not each wait out a backend that is down.
        """
        if not self.remote:
            return self._probe_once()
        if (recent := self._probes.recent(self.clock())) is not None:
            return recent
        status = self._probe_once()
        self._probes.keep(status, self.clock())
        return status

    def local_metrics(self) -> dict[str, Any]:
        """Read the local monitor without loading the model. Never log its raw response."""
        if self.remote:
            return {}
        try:
            with self._client(REMOTE_CONNECT_S) as client:
                response = client.get(client.base_url.copy_with(path="/metrics"))
                response.raise_for_status()
                return obj(response.json())
        except httpx.HTTPError, ValueError, RecursionError:
            return {}

    def _probe_once(self) -> ModelStatus:
        began = self.clock()
        issue = "unreachable"
        try:
            with (
                self._client(REMOTE_PROBE_READ_S, connect=REMOTE_CONNECT_S)
                if self.remote
                else self._client(REMOTE_CONNECT_S)
            ) as client:
                response = client.get("/models")
                response.raise_for_status()
                return _model_status(obj(response.json()).get("data"), self._latency(began))
        except httpx.HTTPStatusError as exc:
            issue = f"returned HTTP {exc.response.status_code}"
        except httpx.TransportError:
            pass
        except ValueError:
            issue = "returned an invalid model list"
        except RemoteModelError:
            issue = NOT_PRIVATE
        except OSError:
            issue = "could not read the TLS CA"
        return ModelStatus(reachable=False, latency_ms=self._latency(began), issue=issue)

    def _latency(self, began: float) -> int:
        return round((self.clock() - began) * 1000)

    def _listing(self) -> tuple[bool, str | None]:
        """Return whether the server answered, and the state of the model it lists, if any.

        Strata lists no model while its engine is down or restarting: the model is not in memory.
        """
        if self.remote:
            probe = self.probe()
            return probe.reachable, probe.state
        try:
            with self._client(5.0) as client:
                response = client.get("/models")
                response.raise_for_status()
                listed = obj(response.json()).get("data")
        except httpx.HTTPError, ValueError:
            return False, None
        if listed == []:
            return True, "unloaded"
        data = objs(listed)
        value = obj(data[0].get("status")).get("value") if data else None
        return True, (str(value) if value is not None else None)

    def status(self) -> str | None:
        """Return the model's state (`loaded`, `unloaded`...) without generating.

        While a load Jarvis asked for is under way it is `loading`, whatever the server says
        (Strata says only `loaded` or `unloaded`); a server that cannot be reached is None.
        """
        was_loading = self._loads.pending()  # the server's answer may be from before the load ended
        answered, state = self._listing()
        if not answered:
            return None
        loading = was_loading or self._loads.pending()
        return "loading" if state != "loaded" and loading else state

    def is_loaded(self) -> bool | None:
        """Return whether the model is in memory (None when the server is unreachable)."""
        state = self.status()
        return None if state is None else state == "loaded"

    def load(self) -> bool:
        """Ask the server to load the model now (ahead of a request); return whether it accepted.

        The request waits for the load, as long as Strata lets an engine start; a load still
        going after that carries on in the server. While a load Jarvis asked for is under way,
        this one joins it instead of queueing a second behind it.
        """
        if self.remote or self._load_refused():
            return False
        try:
            with self._loads.asking_alone() as alone:
                if not alone:
                    return True
                with self._client(LOAD_TIMEOUT_S) as client:
                    response = client.post("/load", json={})
        except httpx.ReadTimeout:
            return True
        except httpx.HTTPError:
            return False
        return response.is_success

    def warm(
        self, attempts: int = WARM_ATTEMPTS, *, keep_going: Callable[[], bool] = lambda: True
    ) -> bool:
        """Load the model once the server is up (at service start); return whether it loaded.

        The server may still be starting (unreachable, or answering 409 while busy), so this
        waits and tries again, up to `attempts` times; a 503 that says `Retry-After` is waited
        out for that long (1 to 30 seconds) instead of the usual two. A load reads the whole model
        and can take minutes when it is not in the page cache, so the request waits for it. Each
        attempt first asks `keep_going`, so a load nobody wants any more (a pause came) stops, and
        checks the free memory again, so a load is never sent into memory taken during a wait.
        """
        if self.remote or self._load_refused():
            return False
        for _ in range(attempts):
            if not keep_going():
                return False
            wait = WARM_RETRY_S
            # Answering, even with no model listed while it restarts; still wanted after the check.
            if self._listing()[0] and keep_going():
                # Memory may have been taken since the last attempt (a game started meanwhile).
                if self._load_refused():
                    return False
                over, asked = self._ask_load()
                if over:
                    return True
                wait = asked or wait
            self.sleep(wait)
        return False

    def _ask_load(self) -> tuple[bool, float | None]:
        """Send one load for `warm`; return whether it is over and the wait a 503 asked for."""
        try:
            with self._loads.asking(), self._client(LOAD_TIMEOUT_S) as client:
                response = client.post("/load", json={})
        except httpx.ReadTimeout:
            return True, None  # still loading on the server's side
        except httpx.HTTPError:
            return False, None
        if response.is_success:
            return True, None
        return False, _retry_after(
            response
        ) if response.status_code == SERVICE_UNAVAILABLE else None

    def unload(self) -> bool:
        """Ask the server to free the model now; return whether it did."""
        if self.remote:
            return False
        try:
            with self._client(30.0) as client:
                response = client.post("/unload", json={})
        except httpx.HTTPError:
            return False
        finally:
            statusbell.ring()
        return response.is_success

    def chat(  # ruff: ignore[too-many-parameters] - one call's settings, all keyword-only
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        require_tool: bool | str = False,
        timeout_s: float | None = None,
        on_delta: Callable[[Delta], None] | None = None,
        max_tokens: int | None = None,
        load_s: float = 0.0,
        thinking: Thinking | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        """Send one chat completion; retry once after a dropped connection.

        The call waits at most `timeout_s` (when given) and never longer than the configured
        request timeout, plus `load_s` when the model must load first. With `on_delta` the
        answer is streamed (see `ChatModel.chat`); a connection that drops after a piece was
        passed on is not retried, since that piece may already have been spoken.
        Without `thinking`, thinking is switched off. With it, the server's `max_tokens` (which
        counts the thinking too) is the answer's cap plus the thinking's, so the answer keeps all of
        its room.

        `cancelled` is checked while waiting for output, and raises ModelCancelledError.
        A failed request raises ModelError. A local server that is down with its model file
        missing raises ModelMissingError, and one that was turned off ModelOffError.

        Raises:
            ModelMemoryError: the request must load the model (`load_s`) and the memory that is
                free would not hold it: the server would load it all the same, and the kernel
                would take memory from a running program.
        """
        if load_s > 0 and (why := self._no_room()):
            raise ModelMemoryError(why)
        body: dict[str, Any] = {
            "model": self.config.model,
            "messages": messages,
            "max_tokens": max_tokens or DEFAULT_MAX_TOKENS,
        }
        temperature = (
            self.config.temperature if thinking is None else self.config.thinking_temperature
        )
        if temperature is not None and temperature != "model":
            body["temperature"] = temperature
        if bias := self.bias():
            body["logit_bias"] = dict(bias)
        if thinking is None:
            body["reasoning_effort"] = "none"
            body["chat_template_kwargs"] = {"enable_thinking": False}
        else:
            body["reasoning_effort"] = self.route_effort(thinking.effort)
            body["reasoning_budget_tokens"] = thinking.tokens
            body["max_tokens"] += thinking.tokens
        if tools:
            body["tools"] = tools
            body["tool_choice"] = _tool_choice(require_tool=require_tool)
            if self.pin_prefix and len(messages) > 1 and messages[0].get("role") == "system":
                # Strata keeps the system prompt and tools read once, pinned, so a request reads
                # only its own words (an engine without pin support ignores the mark).
                body["strata_prefix"] = _pinned(messages[0])
        limit = self.config.request_timeout_s + load_s
        if timeout_s is not None:
            limit = min(limit, timeout_s)
        call = ModelCall()
        try:
            answer = self._complete(body, self.clock() + limit, call.hearing(on_delta), cancelled)
        except BaseException as exc:
            call.failed(exc, "stopped" if isinstance(exc, ModelCancelledError) else "failed")
            raise
        call.ended(answer)
        if self.on_answer is not None:
            self.on_answer(answer)
        return answer

    def _complete(
        self,
        body: dict[str, Any],
        deadline: float,
        on_delta: Callable[[Delta], None] | None,
        cancelled: Callable[[], bool] | None,
    ) -> dict[str, Any]:
        passed_on: list[Delta] = []
        body = cast("dict[str, Any]", unbroken_json(body))  # httpx sends UTF-8: no lone surrogate
        for attempt in (1, 2):
            try:
                return self._with_or_without_bias(body, deadline, on_delta, passed_on, cancelled)
            except httpx.TransportError as exc:
                retry = attempt == 1 and not passed_on and not isinstance(exc, httpx.ReadTimeout)
                self._recover_connection(exc, deadline, retry=retry)
            except OSError as exc:
                if not self.remote:
                    raise
                msg = _FAILED["untrusted"]
                raise RemoteModelError(msg) from exc
        msg = "unreachable"
        raise ModelError(msg)

    def _with_or_without_bias(
        self,
        body: dict[str, Any],
        deadline: float,
        on_delta: Callable[[Delta], None] | None,
        passed_on: list[Delta],
        cancelled: Callable[[], bool] | None,
    ) -> dict[str, Any]:
        """Make one request, and once more without `logit_bias` when the engine refuses that.

        The bias is only a nudge against stock openers (`replyguard`), so it is taken out of
        `body` and never sent to that engine again.

        Raises:
            ModelError: there is no answer, for another reason.
        """
        try:
            return self._exchange(body, deadline, on_delta, passed_on, cancelled)
        except ModelError as exc:
            if "logit_bias" not in body or _NO_BIAS not in str(exc) or passed_on:
                raise
        self._unbiased.note(self.served_file())
        log.info("the model's engine takes no token biases: asking without them")
        del body["logit_bias"]
        return self._exchange(body, deadline, on_delta, passed_on, cancelled)

    def _exchange(
        self,
        body: dict[str, Any],
        deadline: float,
        on_delta: Callable[[Delta], None] | None,
        passed_on: list[Delta],
        cancelled: Callable[[], bool] | None,
    ) -> dict[str, Any]:
        """Make one request on a thread of its own and wait for its answer until `deadline`.

        httpx's timeouts restart with every byte, so a server that is slow to connect, or sends
        its headers or a whole answer a byte at a time, would otherwise hold the call past its
        time; the streamed lines have their own check besides (`_lines_until`). The pieces of a
        streamed answer are passed on here, on the caller's thread. A call given up on (its time
        ran out, or the listener raised) closes its response and client at once, so its thread
        ends at the server's next byte, or at httpx's read timeout if none comes.
        """
        out: queue.Queue[tuple[str, Any]] = queue.Queue()
        stop = threading.Event()
        ended = threading.Event()  # the thread has its answer or its error
        held: list[httpx.Client | httpx.Response] = []  # what to close when the call is given up

        def piece(delta: Delta) -> None:
            if stop.is_set():
                msg = "the call was given up"
                raise ModelError(msg)
            out.put(("piece", delta))

        def run() -> None:
            try:
                answer = self._request(
                    body, deadline, piece if on_delta else None, passed_on, held.append
                )
            except BaseException as exc:  # ruff: ignore[catch-exception-or-base-exception] - raised on the caller's thread
                ended.set()
                out.put(("error", exc))
            else:
                ended.set()
                out.put(("done", answer))

        threading.Thread(
            target=logfiles.carrying(run), name="jarvis-model-call", daemon=True
        ).start()
        try:
            return self._awaited(out, deadline, on_delta, cancelled)
        finally:
            stop.set()
            if not ended.is_set():
                for thing in reversed(held):  # the response first, then its client
                    with suppress(Exception):
                        thing.close()

    def _request(
        self,
        body: dict[str, Any],
        deadline: float,
        piece: Callable[[Delta], None] | None,
        passed_on: list[Delta],
        hold: Callable[[httpx.Client | httpx.Response], None],
    ) -> dict[str, Any]:
        """Send one request and read its answer, streamed to `piece` when given.

        `hold` is told of the client and the response, so a call given up on can close them.
        """
        with self._client(max(1.0, deadline - self.clock())) as client:
            hold(client)
            if piece is None:
                return self._answer(client.post("/chat/completions", json=body))
            body["stream"] = True
            body["stream_options"] = {"include_usage": True}
            with client.stream("POST", "/chat/completions", json=body) as response:
                hold(response)
                return self._streamed(response, deadline, piece, passed_on)

    def _awaited(
        self,
        out: queue.Queue[tuple[str, Any]],
        deadline: float,
        on_delta: Callable[[Delta], None] | None,
        cancelled: Callable[[], bool] | None,
    ) -> dict[str, Any]:
        """Pass on each piece `out` brings and return the answer, or raise, by `deadline`.

        Raises:
            ModelCancelledError: the caller cancelled the request.
            ModelError: the time ran out.
        """
        late = _FAILED["late"]
        while True:
            if cancelled is not None and cancelled():
                raise ModelCancelledError
            left = max(0.0, deadline - self.clock())
            try:
                kind, value = out.get(timeout=left if cancelled is None else min(0.25, left))
            except queue.Empty:
                if cancelled is not None and self.clock() < deadline:
                    continue
                raise ModelError(late) from None
            if kind == "error":
                raise value
            if self.clock() > deadline:
                raise ModelError(late)
            if kind == "done":
                return value
            if on_delta is not None:
                on_delta(value)

    def _recover_connection(
        self, error: httpx.TransportError, deadline: float, *, retry: bool
    ) -> None:
        if self.remote:
            # A probe that just failed already waited out this server: no second wait for it.
            down = self._probes.recent(self.clock())
            if retry and self.clock() < deadline and (down is None or down.reachable):
                self.sleep(min(REMOTE_RETRY_PAUSE_S, max(0.0, deadline - self.clock())))
                return
            msg = _FAILED["remote_unreached"]
            raise RemoteModelError(msg) from error
        if self.file_missing():  # systemd skips Strata then: nothing to wait for
            msg = _FAILED["missing"].format(file=self.served_file())
            raise ModelMissingError(msg) from error
        if why := self._no_room():  # its unit's own check refused the start
            raise ModelMemoryError(why) from error
        if self.server_off is not None and self.server_off():
            msg = _FAILED["off"]
            raise ModelOffError(msg) from error
        if not retry:
            msg = _FAILED["unreached"].format(why=error)
            raise ModelError(msg) from error
        self._wait_ready(min(30.0, max(0.0, deadline - self.clock())))

    def _answer(self, response: httpx.Response) -> dict[str, Any]:
        if self.remote and not response.is_success:
            too_long = _overflow(response)
            if too_long is not None:
                raise too_long
            msg = _FAILED["remote_answered"].format(status=response.status_code)
            refusal = RemoteModelError(msg)
            refusal.refused = _refused(response)
            raise refusal
        return _message(response)

    def _streamed(
        self,
        response: httpx.Response,
        deadline: float,
        on_delta: Callable[[Delta], None],
        passed_on: list[Delta],
    ) -> dict[str, Any]:
        """Read a streamed answer, passing on each piece; return the whole message.

        Raises:
            ModelError: the server refused, sent something unreadable or ran out of time.
        """
        if self.remote and not response.is_success:
            return self._answer(response)
        if response.is_error:  # httpx: status 400 to 599
            response.read()
            return _message(response)
        answer = _Assembly()
        finished = False
        for event in _events(self._lines_until(response, deadline)):
            usage = event.get("usage")
            if isinstance(usage, dict):
                answer.usage = cast("dict[str, Any]", usage)
            timings = event.get("timings")
            if isinstance(timings, dict):
                answer.timings = cast("dict[str, Any]", timings)
            choices = objs(event.get("choices"))
            if not choices:
                continue
            for piece in answer.add(obj(choices[0].get("delta"))):
                passed_on.append(piece)
                on_delta(piece)
            reason = choices[0].get("finish_reason")
            if isinstance(reason, str):
                answer.finish_reason = reason
                finished = True
        if not finished:  # cut off: what arrived is not the whole answer
            msg = _FAILED["cut_off"]
            raise ModelError(msg)
        return answer.message()

    def _lines_until(self, response: httpx.Response, deadline: float) -> Iterator[str]:
        """Yield the response's lines, read on a thread of their own, until `deadline` on `clock`.

        The read timeout restarts with every byte, so a stream that stalls, or trickles, would
        otherwise run on past its time; here it ends at it, whether a line comes or not. Leaving
        `client.stream` closes the response, which ends the reader.

        Raises:
            ModelError: the time ran out.
        """
        lines: queue.Queue[str | Exception | None] = queue.Queue()

        def read() -> None:
            try:
                for line in _lines(response.iter_text()):
                    lines.put(line)
            except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - raised on the caller's thread
                lines.put(exc)
            else:
                lines.put(None)

        threading.Thread(target=read, name="jarvis-model-stream", daemon=True).start()
        late = _FAILED["late"]
        while True:
            try:
                line = lines.get(timeout=max(0.0, deadline - self.clock()))
            except queue.Empty:
                raise ModelError(late) from None
            if self.clock() > deadline:
                raise ModelError(late)
            if line is None:
                return
            if isinstance(line, Exception):
                raise line
            yield line

    def _wait_ready(self, seconds: float) -> None:
        deadline = self.clock() + seconds
        while self.clock() < deadline:
            if self.status() is not None:
                return
            self.sleep(1.0)
