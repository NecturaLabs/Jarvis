"""The owner's pages in the web chat: who may enter (the whitelist), as JSON replies.

Each function returns the body and the HTTP status, so the server only sends them.
"""

from http import HTTPStatus
from typing import TYPE_CHECKING, Final

from jarvis import contract

if TYPE_CHECKING:
    from jarvis_host.webchat.auth import AuthStore, Identity

type Reply = tuple[dict[str, object], int]

TEXTS: Final[dict[str, str]] = contract.TEXTS["accounts"]


def _owner_store(store: AuthStore | None, user: Identity) -> AuthStore | Reply:
    if store is None:
        return {"error": "Access management is unavailable in local preview."}, HTTPStatus.NOT_FOUND
    if not user.owner:
        return {"error": TEXTS["owner_only"]}, HTTPStatus.FORBIDDEN
    return store


def _payload(store: AuthStore, providers: dict[str, bool]) -> dict[str, object]:
    return {"entries": store.list_access(), "providers": providers}


def read_access(store: AuthStore | None, user: Identity, providers: dict[str, bool]) -> Reply:
    """The whitelist, for the owner only."""
    owned = _owner_store(store, user)
    if isinstance(owned, tuple):
        return owned
    return _payload(owned, providers), HTTPStatus.OK


def allow_access(
    store: AuthStore | None, user: Identity, body: dict[str, object], providers: dict[str, bool]
) -> Reply:
    """Approve an account by its provider and address or ID."""
    owned = _owner_store(store, user)
    if isinstance(owned, tuple):
        return owned
    provider, account = body.get("provider"), body.get("account")
    if not isinstance(provider, str) or not isinstance(account, str):
        return {"error": TEXTS["allow_missing"]}, HTTPStatus.BAD_REQUEST
    try:
        entry_id, already_approved = owned.approve_entry_with_status(provider, account)
    except ValueError:
        hint = (
            contract.TEXTS["account"]["google"]
            if provider == "google"
            else contract.TEXTS["account"]["discord"]
            if provider == "discord"
            else "Choose Google or Discord."
        )
        return {"error": hint}, HTTPStatus.BAD_REQUEST
    return {
        "id": entry_id,
        "already_approved": already_approved,
        **_payload(owned, providers),
    }, HTTPStatus.OK


def revoke_access(
    store: AuthStore | None, user: Identity, body: dict[str, object], providers: dict[str, bool]
) -> tuple[Reply, list[str]]:
    """Revoke an account; also return the profiles whose runs and computers must stop."""
    owned = _owner_store(store, user)
    if isinstance(owned, tuple):
        return owned, []
    provider = body.get("provider")
    target = body.get("id") if isinstance(body.get("id"), str) else body.get("account")
    if not isinstance(provider, str) or not isinstance(target, str):
        return ({"error": "Choose an account to revoke."}, HTTPStatus.BAD_REQUEST), []
    try:
        profiles = owned.revoke_entry(provider, target, caller_profile=user.profile)
    except ValueError:
        return ({"error": TEXTS["revoke_invalid"]}, HTTPStatus.BAD_REQUEST), []
    except LookupError as exc:
        return ({"error": str(exc)}, HTTPStatus.NOT_FOUND), []
    except PermissionError as exc:
        return ({"error": str(exc)}, HTTPStatus.BAD_REQUEST), []
    return (_payload(owned, providers), HTTPStatus.OK), profiles
