"""The web chat's device sign-in routes: the CLI's side and the page's side (ADR 0061).

The CLI's routes take no cookie and no page origin: a browser on another site cannot send them
JSON, as the server answers no preflight but the page's. Each returns the body and the status.
"""

from dataclasses import dataclass, replace
from http import HTTPStatus
from operator import itemgetter
from typing import TYPE_CHECKING, Final, Literal

from jarvis_host.webchat import maintenance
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
    from pathlib import Path

    from jarvis_host.webchat.browsers import Browser
    from jarvis_host.webchat.server import Site

type Reply = tuple[dict[str, object], int]
# Whether an account may use the gateway: gone for good, or waiting on new terms, the owner or
# the end of maintenance.
type Standing = Literal["ok", "revoked", "terms", "paused", "maintenance"]

PAGE_ROUTES: Final = frozenset(
    {"/api/devices/code", "/api/devices/allow", "/api/devices/deny", "/api/devices/revoke"}
)
STANDING_WORDS: Final[dict[str, str]] = {
    "revoked": "This account no longer has access. Ask the owner.",
    "terms": "The terms of use changed. Open the web chat and accept them, then try again.",
    "paused": "The owner paused this account. Ask the owner.",
    "maintenance": maintenance.WORDS,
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


@dataclass(frozen=True, slots=True)
class Caller:
    """The signed-in account asking, and the browser session it asks from."""

    site: Site
    profile: str
    session: str  # the hash of the session's cookie
    folder: Path  # the profile's own

    def browsers(self) -> list[Browser]:
        """The account's signed-in browsers; none in the local preview, where nobody signs in."""
        store = self.site.auth_store
        return store.browsers(self.profile) if store else []


def end_session(caller: Caller) -> None:
    """Sign one browser out: its waiting messages and its running reply end with it.

    The session closes first, so nothing it sends meanwhile outlives the sign-out.
    """
    if store := caller.site.auth_store:
        store.close_key(caller.session)
    chat = caller.site.chat
    chat.queues.drop_session(caller.folder, caller.session)
    chat.stop_session(caller.profile, caller.session)


def _revoke(caller: Caller, device: object) -> Reply:
    browser = next((b for b in caller.browsers() if b.id == device), None)
    if browser is not None:
        end_session(replace(caller, session=browser.key))
    elif not isinstance(device, str) or not caller.site.computers().revoke(device, caller.profile):
        return {"error": "That device is already signed out."}, HTTPStatus.NOT_FOUND
    return devices_payload(caller), HTTPStatus.OK


def page_reply(caller: Caller, path: str, body: dict[str, object]) -> Reply:
    """Answer one of `PAGE_ROUTES` for a signed-in account that accepted the terms."""
    if path == "/api/devices/revoke":
        return _revoke(caller, body.get("id"))
    try:
        return _decide(caller, path, body.get("code"))
    except WrongCodesError:
        return {"error": WRONG_CODES_WORDS}, HTTPStatus.TOO_MANY_REQUESTS
    except DevicesBusyError:
        return {
            "error": "This account has the most computers it may have. Sign one out first."
        }, HTTPStatus.CONFLICT


def _decide(caller: Caller, path: str, code: object) -> Reply:
    store, profile, session = caller.site.computers(), caller.profile, caller.session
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


def devices_payload(caller: Caller) -> dict[str, object]:
    """The account's signed-in browsers and computers: the asking one, then the latest used."""
    devices: list[dict[str, object]] = [
        {
            "id": browser.id,
            "kind": "browser",
            "name": browser.name,
            "system": browser.system,
            "version": "",
            "seen": browser.seen,
            "current": browser.key == caller.session,
        }
        for browser in caller.browsers()
    ]
    devices += [
        {**computer.entry(), "kind": "computer", "current": False}
        for computer in caller.site.computers().computers(caller.profile)
    ]
    devices.sort(key=itemgetter("current", "seen"), reverse=True)
    return {"devices": devices}
