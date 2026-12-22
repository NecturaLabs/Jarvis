"""Each account's Usage page and the owner's Accounts page (ADR 0061), as JSON replies.

The Accounts page is the owner's alone: anyone else gets "not found", checked on every request,
so hiding the link is not the protection. It shows tiers, use and computers, never a workspace
or a chat. Each function returns the body and the HTTP status, so the server only sends them.
"""

import time
from http import HTTPStatus
from typing import TYPE_CHECKING, Final, cast, get_args

from jarvis import contract
from jarvis_host.webchat.usage import Tier, WindowName

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis_host.webchat.auth import AuthStore, Identity
    from jarvis_host.webchat.devices import DeviceStore
    from jarvis_host.webchat.server import Site
    from jarvis_host.webchat.usage import UsageStore

type Reply = tuple[dict[str, object], int]

READS: Final = frozenset({"/api/usage", "/api/accounts"})
WRITES: Final = frozenset(
    {
        "/api/accounts/tier",
        "/api/accounts/reset",
        "/api/accounts/reset-all",
        "/api/accounts/pause",
        "/api/accounts/unlink",
    }
)
TEXTS: Final[dict[str, str]] = contract.TEXTS["accounts"]
ACTOR: Final = "owner on Jarvis web"
_NOT_FOUND: Final[Reply] = ({"error": "Page not found."}, HTTPStatus.NOT_FOUND)


def read(site: Site, user: Identity, profile: str, path: str) -> Reply:
    """Answer one of `READS` for a signed-in account that accepted the terms."""
    if path == "/api/usage":
        return usage_page(site.usage_store(), profile)
    return accounts_page(site.auth_store, user, site.usage_store(), site.computers())


def write(site: Site, user: Identity, path: str, body: dict[str, object]) -> Reply:
    """Answer one of `WRITES`: a change the owner makes to accounts, then the new page."""
    store, usage, devices = site.auth_store, site.usage_store(), site.computers()
    if store is None or not user.owner or path not in WRITES:
        return _NOT_FOUND
    profile = body.get("profile")
    known = {profile for _person, profiles in store.accounts() for profile in profiles}
    if path == "/api/accounts/reset-all":
        if body.get("confirm") is not True or set(body) != {"confirm", "window"}:
            return {"error": TEXTS["reset_confirm"]}, HTTPStatus.BAD_REQUEST
        error = _reset(known, body, usage)
    elif not isinstance(profile, str) or profile not in known:
        return {"error": "Choose an account."}, HTTPStatus.BAD_REQUEST
    elif path == "/api/accounts/reset":
        error = _reset({profile}, body, usage)
    else:
        error = _CHANGES[path](profile, body, usage, devices)
    if error:
        return {"error": error}, HTTPStatus.BAD_REQUEST
    return accounts_page(store, user, usage, devices)


def usage_page(usage: UsageStore, profile: str, extra: dict[str, object] | None = None) -> Reply:
    """The signed-in account's own tier and bars: the same counts the CLI shows."""
    return {"usage": usage.usage(profile).entry(), "now": time.time(), **(extra or {})}, 200


def accounts_page(
    store: AuthStore | None, user: Identity, usage: UsageStore, devices: DeviceStore
) -> Reply:
    """Every account with its tier, bars, last activity and computers, for the owner only."""
    if store is None or not user.owner:
        return _NOT_FOUND
    rows: list[dict[str, object]] = []
    for person, profiles in store.accounts():
        rows.extend(
            {
                "profile": profile,
                "label": person["label"] or person["id"],
                "provider": person["provider"],
                "avatar": person["avatar"],
                "owner": person["owner"],
                "usage": usage.usage(profile).entry(),
                "last_active": usage.last_active(profile),
                "computers": [computer.entry() for computer in devices.computers(profile)],
            }
            for profile in profiles
        )
    return {"accounts": rows, "changes": usage.changes(50), "now": time.time()}, HTTPStatus.OK


def _tier(profile: str, body: dict[str, object], usage: UsageStore, _devices: DeviceStore) -> str:
    tier = body.get("tier")
    if tier not in get_args(Tier):
        return "Choose a tier from T0 to T3."
    usage.set_tier(profile, cast("Tier", tier), actor=ACTOR)
    return ""


def _reset(profiles: set[str], body: dict[str, object], usage: UsageStore) -> str:
    window = body.get("window")
    if window not in get_args(WindowName):
        return TEXTS["reset_window"]
    usage.reset_many(profiles, cast("WindowName", window), actor=ACTOR)
    return ""


def _pause(profile: str, body: dict[str, object], usage: UsageStore, _devices: DeviceStore) -> str:
    paused = body.get("paused")
    if not isinstance(paused, bool):
        return TEXTS["pause_missing"]
    usage.pause(profile, paused=paused, actor=ACTOR)
    return ""


def _unlink(profile: str, body: dict[str, object], _usage: UsageStore, devices: DeviceStore) -> str:
    computer = body.get("computer")
    if computer is None:
        devices.revoke_profile(profile)
        return ""
    if not isinstance(computer, str) or not devices.revoke(computer, profile):
        return TEXTS["computer_unknown"]
    return ""


_CHANGES: Final[dict[str, Callable[[str, dict[str, object], UsageStore, DeviceStore], str]]] = {
    "/api/accounts/tier": _tier,
    "/api/accounts/pause": _pause,
    "/api/accounts/unlink": _unlink,
}
