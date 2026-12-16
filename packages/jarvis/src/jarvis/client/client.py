"""HTTP client for Jarvis's tester gateway, device grant, usage, and remote workspace (ADR 0061).

Talks only to the owner's configured web chat gateway with a computer's bearer token. Never
hardcodes a backend address, never retries HTTP 429 limit refusals, formats reset times in the
tester's local clock time, and atomically saves rotated refresh tokens on every refresh.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import platform
import re
import socket
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Final, cast, override

import httpx

from jarvis import __version__, config
from jarvis.artifacts import (
    ARTIFACTS_DIR,
    CATEGORIES,
    ArtifactEntry,
    artifact_kind,
    validate_artifact_path,
)
from jarvis.client import build_info
from jarvis.client import creds as creds_mod
from jarvis.client.exchange import CLI_ROTATIONS, Exchange, Reconnect, reading_response, wait_for_io
from jarvis.client.timestamps import format_clock
from jarvis.model import (
    DEFAULT_MAX_TOKENS,
    Delta,
    ModelCancelledError,
    ModelError,
    ModelStatus,
    Thinking,
    short_model_name,
    unbroken_json,
)
from jarvis.operations import (
    FileReference,
    Operation,
    OperationError,
    Result,
    UncertainOutcomeError,
    current_request,
    cut_inert,
    inert,
)
from jarvis.policy import Origin

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

DEVICE_GRANT: Final = "urn:ietf:params:oauth:grant-type:device_code"
REFRESH_GRANT: Final = "refresh_token"
WARNING_HEADER: Final = "X-Jarvis-Usage-Warning"
REFRESH_MARGIN_S: Final = 60.0
type Transport = httpx.BaseTransport
_BAR_WIDTH: Final = 16
_WEEK_DAYS: Final = 7
_UNIT_SCALES: Final[dict[str, tuple[tuple[int, str, str], ...]]] = {
    "bytes": ((1_000_000_000, " GB", ".2f"), (1_000_000, " MB", ".1f"), (1_000, " KB", ".1f")),
    "tokens": ((1_000_000, "M", ".2f"), (1_000, "k", ".1f")),
}


_MAX_RESPONSE = 16 * 1024 * 1024
_CONNECT_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout)


class EditorTransport(httpx.BaseTransport):
    """Only the reader can outlive cancellation. It never calls the agent or dispatches tools."""

    def __init__(self, transport: httpx.BaseTransport | None) -> None:
        """Keep the injected offline transport, or create a fresh connection per request."""
        self.transport = transport
        self.cancelled: Callable[[], bool] = lambda: False
        self.rotations = CLI_ROTATIONS

    @override
    def handle_request(self, request: httpx.Request) -> httpx.Response:
        """Wait for bounded gateway data, including while waiting for headers."""
        cancelled = self.cancelled
        active: list[httpx.Response] = []
        return self.wait(lambda: _read(self.transport, request, active, cancelled), active)

    def wait[T](self, operation: Callable[[], T], active: list[httpx.Response] | None = None) -> T:
        """Detach the prompt on cancellation. A dispatched device rotation must still finish.

        Raises:
            httpx.ReadError: cancelled or no reader available.
        """
        try:
            return wait_for_io(
                operation,
                self.cancelled,
                self.rotations if active is None else None,
                lambda: _interrupt(active[0]) if active else None,
            )
        except InterruptedError as exc:
            raise httpx.ReadError("Request stopped.") from exc


def _read(
    transport: httpx.BaseTransport | None,
    request: httpx.Request,
    active: list[httpx.Response],
    cancelled: Callable[[], bool],
) -> httpx.Response:
    with transport or httpx.HTTPTransport(trust_env=False) as client:
        if cancelled():
            raise httpx.ReadError("Request stopped.")
        response = client.handle_request(request)
        active.append(response)
        with reading_response(_CONNECT_ERRORS), contextlib.closing(response):
            data = bytearray()
            for chunk in response.iter_bytes():
                if cancelled() or len(data) + len(chunk) > _MAX_RESPONSE:
                    raise httpx.ReadError("Request stopped.")
                data.extend(chunk)
            headers = response.headers.copy()
            for name in ("content-encoding", "content-length", "transfer-encoding"):
                headers.pop(name, None)
            return httpx.Response(response.status_code, headers=headers, content=bytes(data))


def _interrupt(response: httpx.Response) -> None:
    # Closing an HTTP stream alone can leave a concurrent socket recv waiting for another byte.
    stream = response.extensions.get("network_stream")
    with contextlib.suppress(OSError, httpx.HTTPError):
        if stream and (connection := stream.get_extra_info("socket")):
            connection.shutdown(socket.SHUT_RDWR)
        response.close()


class GatewayError(ModelError):
    """The tester gateway refused a call (auth, terms, pause, limit, or network)."""

    def __init__(self, message: str, *, code: str = "", status: int = 0) -> None:
        """Store a gateway refusal message with its error code and HTTP status."""
        super().__init__(message)
        self.code = code
        self.status = status
        self.retry_after: int | None = None


@dataclass(frozen=True, slots=True)
class DeviceStart:
    """What `/device/start` returned so `jarvis login` can show the code and link."""

    device_code: str
    user_code: str
    verification_uri: str
    verification_uri_complete: str
    expires_in: int
    interval: int


def _http_client(
    server: str,
    *,
    timeout: float | httpx.Timeout = 30.0,
    bearer: str = "",
    transport: httpx.BaseTransport | None = None,
) -> httpx.Client:
    headers = {"Authorization": f"Bearer {bearer}"} if bearer else {}
    return httpx.Client(
        base_url=server, headers=headers, timeout=timeout, trust_env=False, transport=transport
    )


def format_local_reset(
    resets_at: float | None, *, now: float | None = None, time_format: config.TimeFormat = "12h"
) -> str:
    """Format a UTC Unix timestamp in the tester's local clock time."""
    if resets_at is None or resets_at <= 0:
        return ""
    current = datetime.fromtimestamp(time.time() if now is None else now).astimezone()
    target = datetime.fromtimestamp(resets_at).astimezone()
    clock = format_clock(target, time_format)
    if target.date() == current.date():
        return clock
    delta_days = (target.date() - current.date()).days
    if 0 < delta_days < _WEEK_DAYS:
        return f"{target:%a} {clock}"
    return f"{target:%Y-%m-%d} {clock}"


def format_amount(value: int, *, unit: str) -> str:
    """Format a gateway token or transfer amount for text and interactive reports."""
    for scale, suffix, fmt in _UNIT_SCALES.get(unit, ()):
        if value >= scale:
            return f"{format(value / scale, fmt)}{suffix}"
    return f"{value} B" if unit == "bytes" else str(value)


def _bar(used: int, limit: int | None) -> str:
    if not limit or limit <= 0:
        return f"[{'-' * _BAR_WIDTH}] unlimited"
    ratio = min(1.0, max(0.0, used / limit))
    filled = round(ratio * _BAR_WIDTH)
    pct = round(ratio * 100)
    return f"[{'#' * filled}{'.' * (_BAR_WIDTH - filled)}] {pct:3d}%"


def _window_line(
    label: str, raw: object, *, unit: str, now: float | None, time_format: config.TimeFormat
) -> str:
    if not isinstance(raw, dict):
        return f"{label:<11} unavailable"
    used = int(raw.get("used") or 0)
    limit = raw.get("limit")
    limit_int = int(limit) if isinstance(limit, (int, float)) else None
    resets_raw = raw.get("resets", raw.get("resets_at"))
    resets_at = float(resets_raw) if isinstance(resets_raw, (int, float)) else None
    bar = _bar(used, limit_int)
    used_s = format_amount(used, unit=unit)
    amount = f"{used_s} / {format_amount(limit_int, unit=unit)}" if limit_int else used_s
    reset = (
        format_local_reset(resets_at, now=now, time_format=time_format)
        if limit_int and resets_at
        else ""
    )
    suffix = f" (resets {reset})" if reset else ""
    return f"{label:<11} {bar}  {amount}{suffix}"


def format_usage_lines(
    data: dict[str, object], *, now: float | None = None, time_format: config.TimeFormat = "12h"
) -> list[str]:
    """Render `/gateway/v1/usage` JSON into human-readable bars with local reset times."""
    tier = str(data.get("tier") or "T1")
    paused = bool(data.get("paused"))
    header = f"Tier: {tier}" + (" (paused)" if paused else "")
    lines = [header]
    for key, label, unit in (
        ("five_hours", "5-hour", "tokens"),
        ("week", "Weekly", "tokens"),
        ("upload", "Uploads/h", "bytes"),
        ("download", "Downl./h", "bytes"),
    ):
        if unit == "tokens" or key in data:
            lines.append(
                _window_line(label, data.get(key), unit=unit, now=now, time_format=time_format)
            )
    return lines


def _error_parts(payload: object) -> tuple[str, str, float | None]:
    if not isinstance(payload, dict):
        return "", "", None
    err = payload.get("error")
    code = ""
    message = ""
    resets_at: float | None = None
    if isinstance(err, dict):
        code = str(err.get("code") or err.get("type") or "")
        message = str(err.get("message") or "")
        raw_reset = err.get("resets_at")
        resets_at = float(raw_reset) if isinstance(raw_reset, (int, float)) else None
    elif isinstance(err, str):
        code = err
        message = str(payload.get("error_description") or "")
    if not message and isinstance(payload.get("message"), str):
        message = str(payload["message"])
    if resets_at is None and isinstance(payload.get("resets_at"), (int, float)):
        resets_at = float(payload["resets_at"])
    return code, message, resets_at


def _extract_error(response: httpx.Response, *, now: float | None = None) -> tuple[str, str]:
    """Parse an error payload from the gateway into `(code, human_message)`."""
    try:
        payload = response.json()
    except ValueError:
        payload = None
    code, message, resets_at = _error_parts(payload)
    if response.status_code == HTTPStatus.TOO_MANY_REQUESTS and resets_at is not None:
        # A settings error must not mask the original gateway refusal.
        try:
            mode = config.load().chat.time_format
        except config.ConfigError, OSError:
            mode = "12h"
        local = format_local_reset(resets_at, now=now, time_format=mode)
        base = message.rstrip(".") if message else "Usage limit reached"
        if local and local not in base:
            message = f"{base}. Resets at {local} local time."
    return code, message or f"Gateway returned HTTP {response.status_code}."


def start_device_login(
    server: str,
    *,
    name: str = "",
    system: str = "",
    version: str = __version__,
    transport: httpx.BaseTransport | None = None,
) -> DeviceStart:
    """Start an RFC 8628 device authorization flow at `server`.

    Raises:
        GatewayError: the gateway could not be reached or rejected the start request.
    """
    normalized = creds_mod.normalize_server_url(server)
    host_name = name or socket.gethostname() or "computer"
    sys_name = system or f"{platform.system()} {platform.release()}".strip()
    try:
        with _http_client(normalized, timeout=15.0, transport=transport) as client:
            resp = client.post(
                "/device/start",
                json={"name": host_name, "system": sys_name, "version": version},
            )
    except httpx.HTTPError as exc:
        msg = f"Could not reach {normalized}: {exc}"
        raise GatewayError(msg, code="network") from exc
    if resp.is_error:
        code, message = _extract_error(resp)
        raise GatewayError(message, code=code, status=resp.status_code)
    data = _json_object(resp)
    return DeviceStart(
        device_code=str(data["device_code"]),
        user_code=str(data["user_code"]),
        verification_uri=str(data["verification_uri"]),
        verification_uri_complete=str(data.get("verification_uri_complete") or ""),
        expires_in=int(data.get("expires_in", 600)),
        interval=int(data.get("interval", 5)),
    )


def poll_device_token(
    server: str,
    start: DeviceStart,
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.time,
    transport: httpx.BaseTransport | None = None,
) -> creds_mod.Credentials:
    """Poll `/device/token` until approved, denied, or expired.

    Raises:
        GatewayError: sign-in was denied, expired, or the gateway failed.
    """
    normalized = creds_mod.normalize_server_url(server)
    deadline = clock() + max(1, start.expires_in)
    interval = max(1, start.interval)
    with _http_client(normalized, timeout=15.0, transport=transport) as client:
        while clock() < deadline:
            try:
                resp = client.post(
                    "/device/token",
                    json={"grant_type": DEVICE_GRANT, "device_code": start.device_code},
                )
            except httpx.HTTPError as exc:
                msg = f"Could not reach {normalized}: {exc}"
                raise GatewayError(msg, code="network") from exc
            if resp.status_code == HTTPStatus.OK:
                body = _json_object(resp)
                return creds_mod.Credentials(
                    server=normalized,
                    access_token=str(body["access_token"]),
                    refresh_token=str(body["refresh_token"]),
                    expires_at=clock() + float(body.get("expires_in", 3600)),
                )
            code, message = _extract_error(resp)
            if code == "authorization_pending":
                sleep(interval)
                continue
            if code == "slow_down":
                interval += 5
                sleep(interval)
                continue
            if code == "access_denied":
                raise GatewayError(
                    message or "Sign-in was denied in the browser.",
                    code=code,
                    status=resp.status_code,
                )
            if code == "expired_token":
                raise GatewayError(
                    "Sign-in code expired. Run `jarvis login` again.",
                    code=code,
                    status=resp.status_code,
                )
            raise GatewayError(message, code=code, status=resp.status_code)
    msg = "Sign-in code expired before it was approved. Run `jarvis login` again."
    raise GatewayError(msg, code="expired_token")


def refresh_credentials(
    creds: creds_mod.Credentials,
    *,
    state_dir: Path | None = None,
    clock: Callable[[], float] = time.time,
    transport: httpx.BaseTransport | None = None,
    check_login: bool = False,
) -> creds_mod.Credentials:
    """Exchange `creds.refresh_token` for a fresh pair and save atomically.

    Raises:
        GatewayError: the refresh token was revoked, terms changed, account paused, or offline.
    """
    if check_login and not creds_mod.writable_login(state_dir):
        raise GatewayError("Saved sign-in is read-only. Restore write access.", code="storage")
    try:
        with _http_client(creds.server, timeout=15.0, transport=transport) as client:
            resp = client.post(
                "/device/token",
                json={"grant_type": REFRESH_GRANT, "refresh_token": creds.refresh_token},
            )
    except httpx.HTTPError as exc:
        msg = f"Could not reach {creds.server} to refresh sign-in: {exc}"
        raise GatewayError(msg, code="network") from exc
    if resp.is_error:
        code, message = _extract_error(resp)
        if code in {"invalid_grant", "invalid_token"}:
            message = "This computer's sign-in is no longer valid. Run `jarvis login` again."
        raise GatewayError(message, code=code, status=resp.status_code)
    body = _json_object(resp)
    updated = creds_mod.Credentials(
        server=creds.server,
        login_id=creds.scope,
        access_token=str(body["access_token"]),
        refresh_token=str(body["refresh_token"]),
        expires_at=clock() + float(body.get("expires_in", 3600)),
    )
    try:
        creds_mod.save(updated, state_dir, previous=creds if check_login else None)
    except ValueError as exc:
        raise GatewayError("The sign-in changed.", code="invalid_token") from exc
    return updated


def logout_device(
    creds: creds_mod.Credentials,
    *,
    transport: httpx.BaseTransport | None = None,
) -> bool:
    """Tell the gateway to revoke this computer's tokens; return whether the server acknowledged."""
    try:
        with _http_client(
            creds.server, timeout=10.0, bearer=creds.access_token, transport=transport
        ) as client:
            resp = client.post("/device/logout", json={"refresh_token": creds.refresh_token})
            return not resp.is_error
    except httpx.HTTPError:
        return False


class TokenSession:
    """Thread-safe holder for tester credentials with automatic one-shot refresh."""

    def __init__(
        self,
        creds: creds_mod.Credentials,
        *,
        state_dir: Path | None = None,
        clock: Callable[[], float] = time.time,
        transport: httpx.BaseTransport | None = None,
        persisted: bool = False,
    ) -> None:
        """Create a token session initialized with `creds`."""
        self._creds = creds
        self._state_dir = creds_mod.auth_path(state_dir).parent
        saved = creds_mod.load(self._state_dir)
        self._persisted = persisted or isinstance(transport, EditorTransport) or saved == creds
        self._clock = clock
        self.transport = transport
        self._lock = threading.Lock()

    @property
    def server(self) -> str:
        """Gateway origin URL."""
        return self._creds.server

    def _active_login(self, expected: creds_mod.Credentials) -> creds_mod.Credentials:
        try:
            active = creds_mod.read_saved(self._state_dir)
        except OSError as exc:
            raise GatewayError("Cannot read the saved sign-in.", code="storage") from exc
        except ValueError as exc:
            msg = "Saved sign-in data is invalid. Run jarvis login."
            raise GatewayError(msg, code="invalid_token") from exc
        if active is None:
            raise GatewayError("This device is signed out. Run jarvis login.", code="invalid_token")
        if (active.server, active.scope) != (expected.server, expected.scope):
            raise GatewayError("The sign-in changed. Start a new session.", code="invalid_token")
        return active

    def _check_login(self) -> None:
        if self._persisted:
            self._creds = self._active_login(self._creds)

    def _rotate(
        self,
        previous: creds_mod.Credentials,
        transport: Transport | None,
        cancelled: Callable[[], bool],
    ) -> creds_mod.Credentials:
        # Only one process may spend a refresh token. A replay revokes the device grant.
        state = self._state_dir
        with creds_mod.locked(creds_mod.auth_path(state).with_suffix(".rotate")):
            active = self._active_login(previous)
            if active != previous:
                return active
            if cancelled():
                raise ModelCancelledError("Request cancelled.")
            return refresh_credentials(
                previous, state_dir=state, clock=self._clock, transport=transport, check_login=True
            )

    def _turn_transport(self, deadline: float) -> Transport | None:
        transport = self.transport
        if (turn := current_request()) and not isinstance(transport, EditorTransport):
            # Tool calls can stall between bytes just like a model stream.
            transport = EditorTransport(transport)
            transport.cancelled = lambda: (
                turn.cancelled() or turn.time_left() <= 0 or time.monotonic() >= deadline
            )
        return transport

    def _refresh(self, deadline: float) -> creds_mod.Credentials:
        previous = self._creds
        transport = self._turn_transport(deadline) if self._persisted else self.transport
        if isinstance(transport, EditorTransport):
            cancelled = transport.cancelled
            try:
                self._creds = transport.wait(
                    lambda: self._rotate(previous, transport.transport, cancelled)
                )
            except httpx.HTTPError as exc:
                raise GatewayError("Sign-in interrupted.", code="network") from exc
        elif self._persisted:
            self._creds = self._rotate(previous, transport, lambda: False)
        else:
            self._creds = refresh_credentials(
                previous, state_dir=self._state_dir, clock=self._clock, transport=transport
            )
        return self._creds

    def editor_model(self) -> tuple[str, str] | None:
        """Get display metadata without refreshing a grant on the editor input thread."""
        try:
            models = self._editor_models()
        except GatewayError, httpx.HTTPError, OSError, RecursionError:
            return None
        if not isinstance(models, list) or not models or not isinstance(models[0], dict):
            return None
        entry = models[0]
        name = entry.get("id")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", name):
            return None
        label = short_model_name(entry.get("display_name")) or short_model_name(name)
        return name, label or name[0].upper() + name[1:]

    def _editor_models(self) -> object:
        with self._lock:
            self._check_login()
            cred = self._creds
            if cred.expires_at <= self._clock():
                return None
        with _http_client(
            cred.server, timeout=2.0, bearer=cred.access_token, transport=self.transport
        ) as client:
            response = client.get("/gateway/v1/models")
        return None if response.is_error else _json_object(response).get("data")

    def current(self, *, deadline: float = math.inf) -> creds_mod.Credentials:
        """Return valid credentials, refreshing proactively when close to expiry."""
        with self._lock:
            self._check_login()
            if self._creds.expires_at - REFRESH_MARGIN_S <= self._clock():
                return self._refresh(deadline)
            return self._creds

    def refresh_after_401(
        self, failed_access: str, *, deadline: float = math.inf
    ) -> creds_mod.Credentials:
        """Refresh once after an HTTP 401, deduplicating concurrent callers."""
        with self._lock:
            self._check_login()
            if self._creds.access_token != failed_access:
                return self._creds
            return self._refresh(deadline)

    def request(
        self,
        method: str,
        path: str,
        *,
        json_body: object | None = None,
        params: dict[str, str] | None = None,
        timeout: float = 30.0,
    ) -> httpx.Response:
        """Send an authenticated request, refreshing once on HTTP 401 (never retrying 429).

        Raises:
            GatewayError: network failure or authentication refused after refresh.
        """
        deadline = time.monotonic() + timeout
        transport = self._turn_transport(deadline)
        cred = self.current(deadline=deadline)
        for attempt in (1, 2):
            try:
                with _http_client(
                    cred.server,
                    timeout=timeout,
                    bearer=cred.access_token,
                    transport=transport,
                ) as client:
                    resp = client.request(method, path, json=json_body, params=params)
            except httpx.HTTPError as exc:
                msg = f"Could not reach {cred.server}: {exc}"
                raise GatewayError(msg, code="network") from exc
            if resp.status_code == HTTPStatus.UNAUTHORIZED and attempt == 1:
                cred = self.refresh_after_401(cred.access_token, deadline=deadline)
                continue
            return resp
        msg = "Authentication failed."
        raise GatewayError(msg, code="invalid_token", status=HTTPStatus.UNAUTHORIZED)


def get_usage(session: TokenSession) -> dict[str, object]:
    """Fetch `/gateway/v1/usage` for the signed-in account.

    Raises:
        GatewayError: the gateway refused or returned a malformed response.
    """
    resp = session.request("GET", "/gateway/v1/usage", timeout=15.0)
    if resp.is_error:
        code, message = _extract_error(resp)
        raise GatewayError(message, code=code, status=resp.status_code)
    return _json_object(resp)


def _json_object(resp: httpx.Response) -> dict[str, Any]:
    try:
        data = resp.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        msg = "Gateway returned an unexpected response."
        raise GatewayError(msg)
    return cast("dict[str, Any]", data)


def _tool_choice(*, require_tool: bool | str) -> str | dict[str, Any]:
    if isinstance(require_tool, str):
        return {"type": "function", "function": {"name": require_tool}}
    return "required" if require_tool else "auto"


@dataclass(slots=True)
class _StreamState:
    deadline: float
    on_delta: Callable[[Delta], None]
    content: str = ""
    thinking: str = ""
    calls: dict[int, dict[str, Any]] = field(default_factory=dict)
    finish_reason: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    timings: dict[str, Any] = field(default_factory=dict)

    def deliver(self, delta: Delta) -> None:
        _time_left(self.deadline)
        self.on_delta(delta)

    def _feed_tool_calls(self, tcalls: list[object]) -> None:
        for piece in tcalls:
            if not isinstance(piece, dict):
                continue
            idx = int(piece.get("index", 0))
            slot = self.calls.setdefault(
                idx,
                {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
            )
            if isinstance(piece.get("id"), str) and piece["id"]:
                slot["id"] = piece["id"]
            fn = piece.get("function")
            if not isinstance(fn, dict):
                continue
            name = fn.get("name") if isinstance(fn.get("name"), str) else ""
            args = fn.get("arguments") if isinstance(fn.get("arguments"), str) else ""
            if name:
                slot["function"]["name"] += name
            if args:
                slot["function"]["arguments"] += args
            self.deliver(Delta(call=idx, name=name, arguments=args))

    def feed(self, event: dict[str, Any]) -> None:
        if isinstance(event.get("usage"), dict):
            self.usage = event["usage"]
        if isinstance(event.get("timings"), dict):
            self.timings = event["timings"]
        choices = event.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            return
        choice = choices[0]
        if isinstance(choice.get("finish_reason"), str):
            self.finish_reason = choice["finish_reason"]
        delta = choice.get("delta")
        if not isinstance(delta, dict):
            return
        thought = delta.get("reasoning_content")
        if isinstance(thought, str) and thought:
            self.thinking += thought
            self.deliver(Delta(thinking=True, thought=len(thought)))
        text = delta.get("content")
        if isinstance(text, str) and text:
            self.content += text
            self.deliver(Delta(text=text))
        tcalls = delta.get("tool_calls")
        if isinstance(tcalls, list):
            self._feed_tool_calls(tcalls)

    def message(self) -> dict[str, Any]:
        out: dict[str, Any] = {"role": "assistant", "content": self.content}
        if self.thinking:
            out["reasoning_content"] = self.thinking
        if self.calls:
            out["tool_calls"] = [self.calls[i] for i in sorted(self.calls)]
        if self.finish_reason:
            out["finish_reason"] = self.finish_reason
        if self.usage:
            out["usage"] = self.usage
        if self.timings:
            out["timings"] = self.timings
        return out


def _listed_model(name: str, item: dict[str, Any], latency: int) -> ModelStatus:
    status = item.get("status")
    state = status.get("value") if isinstance(status, dict) else None
    ctx = item.get("context_length")
    vision = item.get("vision")
    return ModelStatus(
        reachable=True,
        latency_ms=latency,
        state=state if isinstance(state, str) else None,
        name=name,
        context=ctx if type(ctx) is int else None,
        pictures=vision if isinstance(vision, bool) else None,
    )


def _cancelled() -> None:
    request = current_request()
    if request and request.cancelled():
        raise ModelCancelledError("Request cancelled.")


def _generation_error(response: httpx.Response, now: float) -> GatewayError:
    code, message = _extract_error(response, now=now)
    error = GatewayError(message, code=code, status=response.status_code)
    delay = response.headers.get("Retry-After", "")
    before_dispatch = response.status_code == HTTPStatus.CONFLICT and code == "busy"
    if response.status_code == HTTPStatus.SERVICE_UNAVAILABLE and code in {"busy", "upstream"}:
        before_dispatch = response.headers.get("Jarvis-Dispatch") == "not-started"
    if before_dispatch and re.fullmatch(r"[0-9]{1,5}", delay):
        error.retry_after = int(delay)
    return error


def _time_left(deadline: float) -> float:
    _cancelled()
    if (remaining := deadline - time.monotonic()) <= 0:
        raise GatewayError("The request deadline passed. Check progress.", code="timeout")
    return remaining


class GatewayModel:
    """`ChatModel` backed by the owner's Jarvis web gateway (`/gateway/v1/`)."""

    def __init__(
        self,
        session: TokenSession,
        *,
        request_timeout_s: float = 180.0,
        temperature: float | None = None,
        on_warning: Callable[[str], None] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """Create a gateway-backed model client using `session`."""
        self.session = session
        self.temperature = temperature
        self.request_timeout_s = request_timeout_s
        self.on_phase: Callable[[str], None] = lambda _: None
        self._on_warning = on_warning
        self._clock = clock
        self._warned: set[str] = set()
        self._selected: str | None = None
        self.on_failure: Callable[[GatewayError], None] | None = None
        self.on_context_window: Callable[[int], None] | None = None

    def _note_warning(self, response: httpx.Response) -> None:
        raw = (response.headers.get(WARNING_HEADER) or "").strip()
        if not raw or raw in self._warned:
            return
        self._warned.add(raw)
        if self._on_warning is not None:
            with contextlib.suppress(OSError, ValueError):
                self._on_warning(f"Usage warning: {raw}")

    def available_models(self) -> dict[str, ModelStatus]:
        """Read only public model IDs and their advertised capabilities.

        Raises:
            GatewayError: the list could not be retrieved or decoded.
        """
        started = time.monotonic()
        resp = self.session.request("GET", "/gateway/v1/models", timeout=10.0)
        latency = round((time.monotonic() - started) * 1000)
        if resp.is_error:
            code, message = _extract_error(resp, now=self._clock())
            raise GatewayError(message, code=code, status=resp.status_code)
        listed = _json_object(resp).get("data")
        if not isinstance(listed, list):
            msg = "Invalid model list"
            raise GatewayError(msg)
        models: dict[str, ModelStatus] = {}
        for item in listed:
            if not isinstance(item, dict):
                continue
            name = item.get("id")
            if not isinstance(name, str) or not name.strip() or not name.isprintable():
                continue
            models.setdefault(name, _listed_model(name, item, latency))
        if listed and not models:
            msg = "No valid model names"
            raise GatewayError(msg)
        return models

    def select_model(self, model: ModelStatus) -> None:
        """Use the chosen entry for subsequent turns of this client."""
        self._selected = model.name
        self._update_window(model)

    def _update_window(self, model: ModelStatus) -> None:
        if model.context and model.context > 0 and self.on_context_window:
            self.on_context_window(model.context)

    def probe(self) -> ModelStatus:
        """Query the selected model without generating any tokens."""
        started = time.monotonic()
        try:
            models = self.available_models()
        except GatewayError as exc:
            return ModelStatus(
                reachable=False,
                latency_ms=round((time.monotonic() - started) * 1000),
                issue=str(exc),
            )
        if not models:
            return ModelStatus(
                reachable=True,
                latency_ms=round((time.monotonic() - started) * 1000),
                state="unloaded",
            )
        if self._selected and self._selected not in models:
            self._selected = None
        current = models[self._selected] if self._selected else next(iter(models.values()))
        self._update_window(current)
        return current

    def is_loaded(self) -> bool | None:
        """Return whether the remote served model is loaded (None if unknown)."""
        status = self.probe()
        if not status.reachable:
            return False
        if status.state is None:
            return None
        return status.state == "loaded"

    def chat(  # ruff: ignore[too-many-parameters] - matches ChatModel protocol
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
        """Send one gateway generation. Quota refusals are final.

        Raises:
            GatewayError: the gateway refused or interrupted the generation.
        """
        cap = self.request_timeout_s + load_s
        deadline = time.monotonic() + (cap if timeout_s is None else min(cap, timeout_s))
        body: dict[str, Any] = {
            "messages": messages,
            "max_tokens": max_tokens or DEFAULT_MAX_TOKENS,
        }
        if self._selected:
            body["model"] = self._selected
        if self.temperature is not None:
            body["temperature"] = self.temperature
        if thinking is None:
            body["reasoning_effort"] = "none"
            body["chat_template_kwargs"] = {"enable_thinking": False}
        else:
            body["reasoning_effort"] = thinking.effort
            body["reasoning_budget_tokens"] = thinking.tokens
            body["max_tokens"] += thinking.tokens
        if tools:
            body["tools"] = tools
            body["tool_choice"] = _tool_choice(require_tool=require_tool)
        if on_delta is not None:
            body["stream"] = True
        payload = cast("dict[str, Any]", unbroken_json(body))
        try:
            answer = self._generate(payload, deadline, on_delta)
            _time_left(deadline)
        except GatewayError as exc:
            if self.on_failure is None:
                raise
            self.on_failure(exc)
            raise GatewayError("Gateway generation failed.") from None
        return answer

    def _generate(
        self, payload: dict[str, Any], deadline: float, on_delta: Callable[[Delta], None] | None
    ) -> dict[str, Any]:
        refreshed = False
        retry = Reconnect(deadline, self.on_phase)
        self.on_phase("Connecting to Jarvis")
        while True:
            _time_left(deadline)
            cred = self.session.current(deadline=deadline)
            try:
                return self._receive(cred, payload, deadline, on_delta)
            except _CONNECT_ERRORS as exc:
                if not retry.wait(0, _cancelled):
                    raise GatewayError("Could not connect to Jarvis.", code="network") from exc
            except (httpx.HTTPError, OSError) as exc:
                msg = "Lost connection to Jarvis. The request may have started, so I did not retry."
                raise GatewayError(msg, code="network") from exc
            except GatewayError as exc:
                if exc.status == HTTPStatus.UNAUTHORIZED and not refreshed:
                    refreshed = True
                    self.session.refresh_after_401(cred.access_token, deadline=deadline)
                    continue
                if not retry.wait(exc.retry_after, _cancelled):
                    raise

    def _receive(
        self,
        cred: creds_mod.Credentials,
        payload: dict[str, Any],
        deadline: float,
        on_delta: Callable[[Delta], None] | None,
    ) -> dict[str, Any]:
        @contextlib.contextmanager
        def send() -> Generator[httpx.Response]:
            left = _time_left(deadline)
            timeout = httpx.Timeout(left, connect=min(4.0, left))
            with (
                _http_client(
                    cred.server,
                    timeout=timeout,
                    bearer=cred.access_token,
                    transport=self.session.transport,
                ) as client,
                client.stream("POST", "/gateway/v1/chat/completions", json=payload) as response,
            ):
                yield response

        exchange = Exchange(send, lambda: _time_left(deadline), _interrupt)
        with exchange as source, reading_response(_CONNECT_ERRORS):
            headers = source.headers.copy()
            headers.pop("content-encoding", None)
            resp = httpx.Response(source.status_code, headers=headers, content=exchange.body())
            if source.is_error:
                resp.read()
                raise _generation_error(resp, self._clock())
            self.on_phase("Waiting for model output")
            if on_delta is None:
                resp.read()
                self._note_warning(source)
                return self._whole(resp)
            state = _StreamState(deadline, on_delta)
            self._consume_sse(resp, state)
            if self.on_failure and state.finish_reason not in {"stop", "tool_calls", "length"}:
                raise GatewayError("Incomplete gateway reply.")
            self._note_warning(source)
            return state.message()

    @staticmethod
    def _whole(resp: httpx.Response) -> dict[str, Any]:
        try:
            data = resp.json()
            choice = data["choices"][0]
            answer = dict(choice["message"])
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            msg = f"Gateway sent an unexpected completion: {exc}"
            raise GatewayError(msg) from exc
        if isinstance(choice.get("finish_reason"), str):
            answer["finish_reason"] = choice["finish_reason"]
        if isinstance(data.get("usage"), dict):
            answer["usage"] = data["usage"]
        if isinstance(data.get("timings"), dict):
            answer["timings"] = data["timings"]
        return answer

    @staticmethod
    def _consume_sse(resp: httpx.Response, state: _StreamState) -> None:
        for line in resp.iter_lines():
            _time_left(state.deadline)
            if not line.startswith("data:"):
                continue
            chunk = line.removeprefix("data:").strip()
            if chunk == "[DONE]":
                return
            try:
                event = json.loads(chunk)
            except ValueError as exc:
                msg = f"Gateway sent an unexpected stream event: {exc}"
                raise GatewayError(msg) from exc
            if not isinstance(event, dict) or "error" in event:
                raise GatewayError("Gateway reported an invalid or failed stream.")
            state.feed(event)
        msg = "Gateway closed the stream before the answer finished."
        raise GatewayError(msg)


class RemoteWorkspaceClient:
    """CRUD client for the tester's own remote workspace + `ArtifactBackend` adapter."""

    def __init__(self, session: TokenSession) -> None:
        """Create a remote workspace client bound to `session`."""
        self.session = session
        self.observed: dict[str, tuple[str, bool]] = {}
        self.budget = 20000

    def _consume(self, path: str, *, deleting: bool = False) -> str:
        request = current_request()
        if request and request.remote_reads.get(path, -1) >= request.message:
            raise GatewayError(
                "Inspect the remote read in a separate step first.", code="review_read"
            )
        revision, conditional = self.observed.pop(path, ("", False))
        if not revision:
            raise GatewayError("Read the complete remote file with workspace_read first.")
        if deleting and not conditional:
            raise GatewayError(
                "The server does not advertise conditional deletion. No file deleted."
            )
        return revision

    def _call(
        self,
        method: str,
        path: str,
        *,
        json_body: object | None = None,
        params: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        try:
            resp = self.session.request(
                method, path, json_body=json_body, params=params, timeout=30.0
            )
        except GatewayError as exc:
            if method == "POST":
                raise UncertainOutcomeError("Check the remote file before continuing.") from exc
            raise
        if method == "POST" and resp.status_code >= HTTPStatus.INTERNAL_SERVER_ERROR:
            raise UncertainOutcomeError("The server could not confirm the remote change.")
        if resp.is_error:
            code, message = _extract_error(resp)
            raise GatewayError(message, code=code, status=resp.status_code)
        if method != "POST" or path.endswith("/rename"):
            return _json_object(resp)
        return self._receipt(resp, path, json_body)

    @staticmethod
    def _receipt(resp: httpx.Response, path: str, json_body: object) -> dict[str, Any]:
        if isinstance(json_body, dict) and resp.is_success:
            try:
                receipt = _json_object(resp)
            except GatewayError as exc:
                raise UncertainOutcomeError("Inspect the remote file. Invalid receipt.") from exc
            if path.endswith("/delete-if-current"):
                if receipt.get("deleted") == json_body["path"]:
                    return receipt
            elif (
                receipt.get("path") == json_body["path"]
                and type(receipt.get("size")) is int
                and receipt["size"] == len(json_body["content"].encode())
            ):
                return receipt
        raise UncertainOutcomeError("Inspect the remote file. No matching receipt.")

    def list_dir(self, path: str = "") -> dict[str, Any]:
        """List one directory inside the tester's remote workspace."""
        params = {"path": path} if path else None
        return self._call("GET", "/gateway/v1/workspace/files", params=params)

    def read_file(self, path: str) -> dict[str, Any]:
        """Read one text file preview and revision from the remote workspace."""
        return self._call("GET", "/gateway/v1/workspace/file", params={"path": path})

    def create_file(self, path: str, content: str, *, overwrite: bool = False) -> dict[str, Any]:
        """Create a file in the remote workspace. Replacement always uses the update route."""
        if overwrite:
            return self.update_file(path, content)
        self.observed.pop(path, None)
        return self._call(
            "POST",
            "/gateway/v1/workspace/create",
            json_body={"path": path, "content": content, "overwrite": overwrite},
        )

    def update_file(self, path: str, content: str, *, revision: str = "") -> dict[str, Any]:
        """Update an existing file in the remote workspace.

        Raises:
            GatewayError: no matching revision has been observed.
        """
        observed = self._consume(path)
        if revision and revision != observed:
            raise GatewayError("Revision changed. Read the remote file again.")
        body: dict[str, object] = {"path": path, "content": content, "revision": observed}
        return self._call("POST", "/gateway/v1/workspace/update", json_body=body)

    def rename_file(self, path: str, new_name: str) -> dict[str, Any]:
        """Rename a file in the remote workspace."""
        revision = self.read_file(path)["revision"]
        return self._call(
            "POST",
            "/gateway/v1/workspace/rename",
            json_body={"path": path, "name": new_name, "revision": revision},
        )

    def delete_file(self, path: str) -> dict[str, Any]:
        """Delete a file from the remote workspace."""
        return self._call(
            "POST",
            "/gateway/v1/workspace/delete-if-current",
            json_body={"path": path, "revision": self._consume(path, deleting=True)},
        )

    # --- ArtifactBackend implementation ---

    def create(self, rel: str, data: bytes, *, overwrite: bool) -> ArtifactEntry:
        """Create a remote workspace artifact under `artifacts/<category>/<name>`.

        Raises:
            OperationError: the path is invalid, already exists, or the gateway rejected it.
        """
        category, name = validate_artifact_path(rel)
        try:
            res = self.create_file(rel, data.decode("utf-8"), overwrite=overwrite)
        except (GatewayError, UnicodeDecodeError) as exc:
            raise OperationError(str(exc)) from exc
        return ArtifactEntry(
            path=str(res.get("path") or rel),
            category=category,
            name=name,
            kind=artifact_kind(rel),
            size=int(res.get("size") or len(data)),
        )

    def update(self, rel: str, data: bytes) -> ArtifactEntry:
        """Overwrite an existing remote workspace artifact.

        Raises:
            OperationError: the artifact does not exist or the gateway rejected the update.
        """
        category, name = validate_artifact_path(rel)
        try:
            res = self.update_file(rel, data.decode("utf-8"))
        except (GatewayError, UnicodeDecodeError) as exc:
            raise OperationError(str(exc)) from exc
        return ArtifactEntry(
            path=rel,
            category=category,
            name=name,
            kind=artifact_kind(rel),
            size=int(res.get("size") or len(data)),
        )

    def list_all(self, category: str | None = None) -> list[ArtifactEntry]:
        """List saved artifacts under `artifacts/` in the tester's remote workspace.

        Raises:
            OperationError: a directory could not be listed.
        """
        cats = (category,) if category else CATEGORIES
        items: list[ArtifactEntry] = []
        for cat in cats:
            try:
                listing = self.list_dir(f"{ARTIFACTS_DIR}/{cat}")
            except GatewayError as exc:
                if exc.status == HTTPStatus.NOT_FOUND:
                    continue
                raise OperationError(str(exc)) from exc
            entries = listing.get("entries")
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict) or entry.get("kind") != "file":
                    continue
                rel = str(entry["path"])
                items.append(
                    ArtifactEntry(
                        path=rel,
                        category=cat,
                        name=str(entry.get("name") or rel.rsplit("/", 1)[-1]),
                        kind=artifact_kind(rel),
                        size=int(entry.get("size") or 0),
                    )
                )
        return items

    def delete(self, rel: str) -> str:
        """Delete an existing remote workspace artifact.

        Raises:
            OperationError: the artifact does not exist or the gateway rejected the deletion.
        """
        validate_artifact_path(rel)
        try:
            self.delete_file(rel)
        except GatewayError as exc:
            raise OperationError(str(exc)) from exc
        return rel

    def _op_list(self, args: dict[str, Any]) -> Result:
        try:
            data = self.list_dir(str(args.get("path") or ""))
        except GatewayError as exc:
            return Result(str(exc), ok=False)
        entries = data.get("entries") or []
        lines = [
            f"{e['kind']:4} {e['path']} ({e['size']} B)" for e in entries if isinstance(e, dict)
        ]
        listing = "\n".join(lines) if lines else "Workspace folder is empty."
        shown = cut_inert(listing, self.budget - 150)
        partial = bool(data.get("truncated")) or shown != listing
        entries_seen = tuple(
            FileReference(str(e["path"]), "", "workspace_list", "remote")
            for e, line in zip((e for e in entries if isinstance(e, dict)), lines, strict=True)
            if line in shown.splitlines() and str(e["path"]).isprintable()
        )
        return Result(
            shown,
            origin=Origin.FILE,
            entries=entries_seen,
            truncated=partial,
            note="Remote listing truncated." if partial else "Remote listing complete.",
        )

    def _op_read(self, args: dict[str, Any]) -> Result:
        path = str(args["path"])
        self.observed.pop(path, None)
        try:
            data = self.read_file(path)
        except GatewayError as exc:
            return Result(str(exc), ok=False)
        if data.get("binary"):
            return Result(f"{args['path']} is a binary file ({data.get('size', 0)} B).", ok=False)
        content = str(data.get("content") or "")
        text = cut_inert(content, self.budget - 200)
        revision = str(data.get("revision", ""))
        if not re.fullmatch(r"[0-9a-f]{64}", revision) or data.get("path") != path:
            revision = ""
        partial = (
            data.get("truncated") is not False
            or text != content
            or not isinstance(data.get("content"), str)
        )

        def remember(body: str) -> None:
            if (
                not partial
                and revision
                and body.startswith(f'<data origin="file">{inert(text)}</data>')
            ):
                self.observed[path] = (revision, data.get("conditional_delete") is True)
                if request := current_request():
                    request.remote_reads[path] = request.message

        if current_request() is None:
            remember(f'<data origin="file">{inert(text)}</data>')
        note = (
            "Remote revision "
            + (revision or "unavailable")
            + ". "
            + ("Truncated or incomplete. No update." if partial else "Complete.")
        )
        return Result(text, origin=Origin.FILE, truncated=partial, note=note, delivered=remember)

    def _op_write(self, args: dict[str, Any]) -> Result:
        rel = str(args["path"])
        content = str(args["content"])
        overwrite = bool(args.get("overwrite"))
        try:
            data = self.create_file(rel, content, overwrite=overwrite)
        except GatewayError as exc:
            if exc.status == HTTPStatus.CONFLICT:
                return Result(
                    "Remote conflict. Read the file and reconcile changes.",
                    ok=False,
                    category="stale",
                    dispatched=True,
                )
            category = "stale" if exc.code == "review_read" else "blocked"
            return Result(str(exc), ok=False, category=category, dispatched=bool(exc.status))
        return Result(
            f"Saved remote {data.get('path', rel)} ({data.get('size', 0)} B).", acted=True
        )

    def _op_delete(self, args: dict[str, Any]) -> Result:
        rel = str(args["path"])
        try:
            self.delete_file(rel)
        except GatewayError as exc:
            if exc.status == HTTPStatus.CONFLICT:
                return Result(
                    "Remote conflict. Read the file again before deleting.",
                    ok=False,
                    category="stale",
                    dispatched=True,
                )
            category = "stale" if exc.code == "review_read" else "blocked"
            return Result(str(exc), ok=False, category=category, dispatched=bool(exc.status))
        return Result(f"Deleted remote {rel}.", acted=True)

    def workspace_operations(self) -> list[Operation]:
        """Return typed operations for the tester's own remote workspace files."""
        return [
            Operation(
                name="workspace_list",
                description="List files in your own remote Jarvis workspace.",
                parameters={
                    "type": "object",
                    "properties": {"path": {"type": "string", "maxLength": 200}},
                    "additionalProperties": False,
                },
                run=self._op_list,
                audit_text=False,
                side_effect=False,
                contained=True,
            ),
            Operation(
                name="workspace_read",
                description="Read a text file from your own remote Jarvis workspace.",
                parameters={
                    "type": "object",
                    "properties": {"path": {"type": "string", "minLength": 1, "maxLength": 200}},
                    "required": ["path"],
                    "additionalProperties": False,
                },
                run=self._op_read,
                audit_text=False,
                side_effect=False,
                contained=True,
            ),
            Operation(
                name="workspace_write",
                description=(
                    "Create a remote file. For updates read the complete file with "
                    "workspace_read then set overwrite=true."
                ),
                hashed=frozenset({"content"}),
                verbatim=frozenset({"content"}),
                targets=("path",),
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "minLength": 1, "maxLength": 200},
                        "content": {"type": "string", "maxLength": 262_144},
                        "overwrite": {"type": "boolean"},
                    },
                    "required": ["path", "content"],
                    "additionalProperties": False,
                },
                run=self._op_write,
                audit_text=False,
                side_effect=True,
                contained=True,
            ),
            Operation(
                name="workspace_delete",
                description="Read the complete remote file with workspace_read before deleting it.",
                parameters={
                    "type": "object",
                    "properties": {"path": {"type": "string", "minLength": 1, "maxLength": 200}},
                    "required": ["path"],
                    "additionalProperties": False,
                },
                run=self._op_delete,
                audit_text=False,
                side_effect=True,
                contained=True,
            ),
        ]


@dataclass(frozen=True)
class CliUpdate:
    """A checked, in-memory wheel for the next launch."""

    version: str
    wheel: bytes
    build: int = 0


_STABLE = re.compile(r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}")


def _release_asset(http: httpx.Client, url: str, limit: int) -> bytes:
    with http.stream("GET", url) as response:
        response.raise_for_status()
        body = bytearray()
        for chunk in response.iter_bytes():
            if len(body) + len(chunk) > limit:
                raise GatewayError("The update download is too large.")
            body.extend(chunk)
        return bytes(body)


def check_cli_update(
    available: Callable[[str], None], *, transport: Transport | None = None
) -> CliUpdate | None:
    """Check the installer site without sending gateway credentials.

    Raises:
        GatewayError: the release could not be fetched or verified.
    """
    source = build_info.UPDATE_SOURCE
    if not source or not _STABLE.fullmatch(__version__):
        return None
    base = f"{source}/cli"
    try:
        with httpx.Client(
            timeout=10,
            transport=transport,
            trust_env=False,
            headers={"Accept-Encoding": "identity", "Cache-Control": "no-cache"},
        ) as http:
            return _download_update(http, base, available)
    except (
        httpx.HTTPError,
        httpx.InvalidURL,
        ValueError,
        TypeError,
        KeyError,
        RecursionError,
        OSError,
    ) as exc:
        raise GatewayError("Could not check for a Jarvis update. Try again later.") from exc


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _download_update(
    http: httpx.Client, base: str, available: Callable[[str], None]
) -> CliUpdate | None:
    manifest = json.loads(_release_asset(http, f"{base}/latest.json", 4096))
    if not isinstance(manifest, dict):
        raise GatewayError("Invalid Jarvis release information.")
    version, digest = manifest["version"], manifest["sha256"]
    if not _STABLE.fullmatch(version) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise GatewayError("Invalid Jarvis release information.")
    build = manifest.get("build", 0)
    if type(build) is not int or not 0 <= build < 10**10:
        raise GatewayError("Invalid Jarvis release information.")
    if (_version_key(version), build) <= (_version_key(__version__), build_info.BUILD_NUMBER):
        return None
    available(f"b{build}" if build else version)
    folder = f"{base}/{digest[:16]}"
    url = f"{folder}/jarvis-{version}-py3-none-any.whl"
    wheel = _release_asset(http, url, 16 * 1024 * 1024)
    if wheel and hashlib.sha256(wheel).hexdigest() == digest:
        return CliUpdate(version, wheel, build)
    raise GatewayError("Jarvis update failed verification. Nothing was installed.")
