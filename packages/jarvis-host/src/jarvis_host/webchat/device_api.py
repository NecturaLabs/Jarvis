"""The web chat's device sign-in routes: the CLI's side and the page's side (ADR 0061).

The CLI's routes take no cookie and no page origin: a browser on another site cannot send them
JSON, as the server answers no preflight but the page's. Each returns the body and the status.
"""

from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, Final, Literal

from jarvis_host.webchat.devices import (
    CODE_SECONDS,
    DEVICE_GRANT,
    POLL_SECONDS,
    REFRESH_GRANT,
    DevicesBusyError,
    DeviceStore,
    WrongCodesError,
)

if TYPE_CHECKING:
    from collections.abc import Callable

type Reply = tuple[dict[str, object], int]
# Whether an account may use the gateway: gone for good, or waiting on new terms or the owner.
type Standing = Literal["ok", "revoked", "terms", "paused"]

PAGE_ROUTES: Final = frozenset(
    {"/api/devices/code", "/api/devices/allow", "/api/devices/deny", "/api/devices/revoke"}
)
STANDING_WORDS: Final[dict[str, str]] = {
    "revoked": "This account no longer has access. Ask the owner.",
    "terms": "The terms of use changed. Open the web chat and accept them, then try again.",
    "paused": "The owner paused this account. Ask the owner.",
}
WRONG_CODES_WORDS: Final = (
    "Too many wrong codes. Sign out of the web chat and in again to try more."
)


def _error(code: str, words: str = "", status: int = HTTPStatus.BAD_REQUEST) -> Reply:
    body: dict[str, object] = {"error": code}
    if words:
        body["error_description"] = words
    return body, status


@dataclass(frozen=True, slots=True)
class CliCall:
    """One call from `jarvis login` or `jarvis logout`, with what the server knows of it."""

    body: dict[str, object]
    link: str  # the page's `/device` address
    standing: Callable[[str], Standing]
    bearer: str = ""


def _start(store: DeviceStore, call: CliCall) -> Reply:
    body = call.body
    try:
        device, code = store.start(body.get("name"), body.get("system"), body.get("version"))
    except DevicesBusyError:
        return _error("slow_down", "Too many sign-ins are waiting. Try again in a minute.", 429)
    return {
        "device_code": device,
        "user_code": code,
        "verification_uri": call.link,
        "verification_uri_complete": f"{call.link}?code={code}",
        "expires_in": CODE_SECONDS,
        "interval": POLL_SECONDS,
    }, HTTPStatus.OK


def _logout(store: DeviceStore, call: CliCall) -> Reply:
    store.sign_out(call.bearer or call.body.get("refresh_token"))
    return {}, HTTPStatus.OK


def _refresh(store: DeviceStore, call: CliCall) -> Reply:
    token = call.body.get("refresh_token")
    if held := store.holder(token):
        computer, profile = held
        state = call.standing(profile)
        if state == "revoked":
            store.revoke(computer)
            return _error("invalid_grant", STANDING_WORDS[state])
        if state != "ok":
            return _error("access_denied", STANDING_WORDS[state], HTTPStatus.FORBIDDEN)
    answer = store.refresh(token)
    return _error(answer) if isinstance(answer, str) else (answer.reply(), HTTPStatus.OK)


def _token(store: DeviceStore, call: CliCall) -> Reply:
    grant = call.body.get("grant_type")
    if grant == REFRESH_GRANT:
        return _refresh(store, call)
    if grant != DEVICE_GRANT:
        return _error("unsupported_grant_type")
    result = store.poll(call.body.get("device_code"))
    return _error(result) if isinstance(result, str) else (result.reply(), HTTPStatus.OK)


_CLI: Final[dict[str, Callable[[DeviceStore, CliCall], Reply]]] = {
    "/device/start": _start,
    "/device/token": _token,
    "/device/logout": _logout,
}
CLI_ROUTES: Final = frozenset(_CLI)


def cli_reply(store: DeviceStore, path: str, call: CliCall) -> Reply:
    """Answer one of `CLI_ROUTES`."""
    return _CLI[path](store, call)


def page_reply(
    store: DeviceStore, path: str, body: dict[str, object], *, profile: str, session: str
) -> Reply:
    """Answer one of `PAGE_ROUTES` for a signed-in account that accepted the terms."""
    if path == "/api/devices/revoke":
        computer = body.get("id")
        if not isinstance(computer, str) or not store.revoke(computer, profile):
            return {"error": "That computer is not signed in."}, HTTPStatus.NOT_FOUND
        return devices_payload(store, profile), HTTPStatus.OK
    try:
        return _decide(store, path, body.get("code"), profile=profile, session=session)
    except WrongCodesError:
        return {"error": WRONG_CODES_WORDS}, HTTPStatus.TOO_MANY_REQUESTS
    except DevicesBusyError:
        return {
            "error": "This account has the most computers it may have. Sign one out first."
        }, HTTPStatus.CONFLICT


def _decide(store: DeviceStore, path: str, code: object, *, profile: str, session: str) -> Reply:
    missing: Reply = {"error": "No sign-in is waiting for that code."}, HTTPStatus.NOT_FOUND
    if path == "/api/devices/code":
        waiting = store.waiting(code, session)
        if waiting is None:
            return missing
        return {
            "name": waiting.name,
            "system": waiting.system,
            "version": waiting.version,
            "expires": waiting.expires,
        }, HTTPStatus.OK
    allow = path == "/api/devices/allow"
    if not store.decide(code, session, profile, allow=allow):
        return missing
    return {"allowed": allow}, HTTPStatus.OK


def devices_payload(store: DeviceStore, profile: str) -> dict[str, object]:
    """The account's signed-in computers, as the Devices list shows them."""
    return {"devices": [computer.entry() for computer in store.computers(profile)]}
