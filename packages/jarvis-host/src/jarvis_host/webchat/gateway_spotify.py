"""Bearer-authenticated Spotify gateway routes for the `jarvis` user CLI (ADR 0062).

Shares each account's existing Jarvis Web Spotify grant (`profile.spotify_path(root)`), so no
Spotify Client ID or refresh tokens ever leave the host server. Every request is authenticated by
a computer's Bearer token + account standing and runs strictly against that account's own token.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Final

from jarvis.config import SpotifyConfig
from jarvis.contract import CALLERS
from jarvis.operations import (
    ArgumentError,
    OperationError,
    Result,
    UncertainOutcomeError,
    validate_args,
)
from jarvis.policy import Origin
from jarvis_host.spotify.auth import authorize_callback, make_pkce
from jarvis_host.spotify.errors import SpotifyError, say
from jarvis_host.spotify.rustspotify import save_callback, spotify_ops
from jarvis_host.webchat import gateway_workspace, workspace_api
from jarvis_host.webchat.auth import FLOW_AGE, MAX_OAUTH_CODE, TOKEN, AuthError
from jarvis_host.webchat.profile import NOT_DISCONNECTED, SpotifyLink, spotify_path

if TYPE_CHECKING:
    from collections.abc import Callable
    from email.message import Message
    from pathlib import Path

    from jarvis_host.webchat.device_api import Standing
    from jarvis_host.webchat.devices import DeviceStore

STATUS_ROUTE: Final = "/gateway/v1/spotify/status"
CONNECT_ROUTE: Final = "/gateway/v1/spotify/connect"
DISCONNECT_ROUTE: Final = "/gateway/v1/spotify/disconnect"
ACTION_ROUTE: Final = "/gateway/v1/spotify/action"
GET_ROUTES: Final = frozenset({STATUS_ROUTE})
POST_ROUTES: Final = frozenset({CONNECT_ROUTE, DISCONNECT_ROUTE, ACTION_ROUTE})
ROUTES: Final = GET_ROUTES | POST_ROUTES
CLI_START_ROUTE: Final = "/spotify/cli"
MAX_BODY: Final = 32_768
_TICKET_PREFIX: Final = "cli-spotify-ticket:"
_FLOW_PREFIX: Final = "cli-spotify-flow:"
_UNCONFIGURED_MSG: Final = say("account", "unconfigured")
_UNLINKED_MSG: Final = say("account", "unlinked")


def begin_cli_ticket(link: SpotifyLink, profile: str) -> str:
    """Issue a single-use short-lived ticket authorizing a browser Spotify connect for `profile`."""
    ticket = secrets.token_urlsafe(32)
    link.store.begin(f"{_TICKET_PREFIX}{ticket}", profile)
    return ticket


def start_cli_oauth(link: SpotifyLink, ticket: str, callback: str) -> tuple[str, str] | None:
    """Consume `ticket` once and return `(spotify_authorize_url, state)` bound to its profile."""
    if not ticket or not TOKEN.fullmatch(ticket):
        return None
    profile = link.store.take(f"{_TICKET_PREFIX}{ticket}")
    if not profile:
        return None
    state = secrets.token_urlsafe(32)
    verifier, challenge = make_pkce()
    digest = hashlib.sha256(state.encode()).hexdigest()
    link.store.begin(f"{_FLOW_PREFIX}{state}", f"{profile}:{digest}:{verifier}")
    return authorize_callback(link.client_id, callback, challenge, state), state


def finish_cli_oauth(  # ruff: ignore[too-many-parameters] - OAuth callback and binding fields
    link: SpotifyLink,
    site_root: Path,
    *,
    callback: str,
    browser_state: str,
    state: str,
    code: str,
) -> bool:
    """Complete a CLI-initiated Spotify OAuth callback without a Jarvis Web session cookie.

    Returns True when a matching CLI OAuth flow was consumed and saved, False when `state` does
    not belong to a CLI flow.

    Raises:
        AuthError: The callback does not match the browser or the stored flow, or the account may
            no longer use Jarvis.
    """
    if (
        not code
        or len(code) > MAX_OAUTH_CODE
        or not TOKEN.fullmatch(state)
        or not browser_state
        or not hmac.compare_digest(state, browser_state)
    ):
        return False
    packed = link.store.take(f"{_FLOW_PREFIX}{state}")
    if not packed:
        return False
    parts = packed.split(":", 2)
    if len(parts) != 3:  # ruff: ignore[magic-value-comparison] - profile:digest:verifier
        raise AuthError
    profile, digest, verifier = parts
    if (
        not profile
        or not verifier
        or not hmac.compare_digest(digest, hashlib.sha256(state.encode()).hexdigest())
    ):
        raise AuthError
    if not (link.store.approved(profile) or link.store.is_owner(profile)):
        raise AuthError  # revoked since it began
    root = site_root / "profiles" / profile
    save_callback(
        link.tools,
        link.client_id,
        spotify_path(root),
        callback=callback,
        code=code,
        verifier=verifier,
    )
    return True


def _tell(*, ok: bool, text: str, origin: Origin = Origin.TOOL_STATUS) -> workspace_api.Answer:
    body: dict[str, object] = {"ok": ok, "text": text, "origin": origin.value}
    return workspace_api.Answer(HTTPStatus.OK, body)


def _perform(link: SpotifyLink, root: Path, op_name: str, raw_args: object) -> Result:
    """Do one operation with this account's login. What it fails with comes through as it is.

    Raises:
        ArgumentError: there is no such operation, or it does not take these arguments.
    """
    ops = spotify_ops(link.client_id, spotify_path(root), SpotifyConfig(), link.tools)
    if (held := link.held(root)) is not None:
        ops.api.hold(held[0], quota=held[1])
    op = {op.name: op for op in ops.operations()}.get(op_name)
    if op is None:
        raise ArgumentError(say("account", "unknown", name=repr(op_name)))
    validated: dict[str, Any] = validate_args(op, raw_args)
    try:
        if op.prepare is not None:
            validated = op.prepare(dict(validated))
        return op.run(validated)
    finally:
        if (held := ops.api.held()) is not None:
            link.hold(root, held[0], quota=held[1])


def _failed(exc: ArgumentError | OperationError | UncertainOutcomeError) -> workspace_api.Answer:
    if isinstance(exc, ArgumentError):
        return workspace_api.Answer.error(HTTPStatus.BAD_REQUEST, str(exc))
    origin = exc.origin if isinstance(exc, OperationError) else Origin.TOOL_STATUS
    return _tell(ok=False, text=str(exc), origin=origin)


def _run_spotify_op(
    link: SpotifyLink, root: Path, op_name: str, raw_args: object
) -> workspace_api.Answer:
    if not link.linked(root):
        return workspace_api.Answer.error(HTTPStatus.PRECONDITION_REQUIRED, _UNLINKED_MSG)
    try:
        result = _perform(link, root, op_name, raw_args)
    except (ArgumentError, OperationError, UncertainOutcomeError) as exc:
        return _failed(exc)
    return _tell(ok=result.ok, text=result.text, origin=result.origin)


def _run_for_callers(
    link: SpotifyLink, root: Path, op_name: str, raw_args: object
) -> workspace_api.Answer:
    """Do one operation for the people in a call (ADR 0078).

    How the user's account, player and queue stand is not theirs to know. A failure of Spotify's or
    of the sign-in is one sentence, and so is all that a request to the queue did.
    """
    if not _callers_may(op_name, raw_args):
        return _tell(ok=False, text=CALLERS["refusal"])
    if not link.linked(root):
        return _tell(ok=False, text=CALLERS["failed"])
    try:
        result = _perform(link, root, op_name, raw_args)
    except SpotifyError, UncertainOutcomeError:
        return _tell(ok=False, text=CALLERS["failed"])
    except (ArgumentError, OperationError) as exc:
        return _failed(exc)
    if result.ok and op_name in CALLERS["done"]:
        return _tell(ok=True, text=CALLERS["done"][op_name])
    return _tell(ok=result.ok, text=result.text, origin=result.origin)


@dataclass(frozen=True, slots=True)
class SpotifyGateway:
    """Serves `/gateway/v1/spotify/*` routes for signed-in `jarvis` CLI computers."""

    devices: DeviceStore
    root: Path
    spotify: SpotifyLink | None
    origin: str

    def serve_get(
        self, headers: Message, path: str, standing: Callable[[str], Standing]
    ) -> workspace_api.Answer:
        """Answer `GET /gateway/v1/spotify/status` for a signed-in computer."""
        auth = gateway_workspace.authenticate(self.devices, headers, standing)
        if isinstance(auth, workspace_api.Answer):
            return auth
        if path != STATUS_ROUTE:
            return workspace_api.Answer.error(HTTPStatus.NOT_FOUND, "No such route.")
        root = self.root / "profiles" / auth
        configured = self.spotify is not None
        linked = bool(self.spotify and self.spotify.linked(root))
        return workspace_api.Answer(HTTPStatus.OK, {"configured": configured, "linked": linked})

    def serve_post(
        self,
        headers: Message,
        path: str,
        read_body: Callable[[int], bytes],
        standing: Callable[[str], Standing],
    ) -> workspace_api.Answer:
        """Answer `POST /gateway/v1/spotify/{connect,disconnect,action}`."""
        auth = gateway_workspace.authenticate(self.devices, headers, standing)
        if isinstance(auth, workspace_api.Answer):
            return auth
        if self.spotify is None:
            return workspace_api.Answer.error(HTTPStatus.SERVICE_UNAVAILABLE, _UNCONFIGURED_MSG)
        root = self.root / "profiles" / auth
        if path == CONNECT_ROUTE:
            ticket = begin_cli_ticket(self.spotify, auth)
            url = f"{self.origin.rstrip('/')}{CLI_START_ROUTE}?ticket={ticket}"
            return workspace_api.Answer(HTTPStatus.OK, {"url": url, "expires_in": FLOW_AGE})
        if path == DISCONNECT_ROUTE:
            return _disconnect(self.spotify, root)
        if path == ACTION_ROUTE:
            return _action(self.spotify, root, read_body)
        return workspace_api.Answer.error(HTTPStatus.NOT_FOUND, "No such route.")


def _callers_may(op: str, args: object) -> bool:
    """Whether the people in a call may have `op` done with `args` (ADR 0078).

    The client keeps to the same list, and this holds where its check fails. A client that does
    not say that callers ask acts for the user who signed it in.
    """
    rules: dict[str, bool | list[object]] | None = CALLERS["tools"].get(op)
    if rules is None or not isinstance(args, dict):
        return False
    return all(
        rule is True or (isinstance(rule, list) and isinstance(value, str) and value in rule)
        for rule, value in ((rules.get(name, False), value) for name, value in args.items())
    )


def _disconnect(link: SpotifyLink, root: Path) -> workspace_api.Answer:
    try:
        link.disconnect(root)
    except OSError:
        return workspace_api.Answer.error(HTTPStatus.INTERNAL_SERVER_ERROR, NOT_DISCONNECTED)
    return workspace_api.Answer(HTTPStatus.OK, {"disconnected": True, "linked": False})


def _action(
    link: SpotifyLink, root: Path, read_body: Callable[[int], bytes]
) -> workspace_api.Answer:
    try:
        body = json.loads(read_body(MAX_BODY))
    except ValueError, TimeoutError:
        return workspace_api.Answer.error(HTTPStatus.BAD_REQUEST, "Invalid request.")
    if not isinstance(body, dict) or not isinstance(body.get("op"), str):
        return workspace_api.Answer.error(HTTPStatus.BAD_REQUEST, "Invalid request.")
    args = body.get("args") or {}
    # Anything but a plain false is a request of callers: what is unclear gets the short list.
    run = _run_spotify_op if body.get("callers", False) is False else _run_for_callers
    return run(link, root, body["op"], args)
