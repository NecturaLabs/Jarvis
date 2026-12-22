"""Owner management and public serving routes for hosted workspace sites (ADR 0061).

Owner routes (`/api/sites*`) require an admitted Jarvis web session and act only on folders in the
account's own workspace. Public routes (`/sites/<site_id>/…`) serve any visitor for public sites
and only the owner for private ones, with a sandboxed Content-Security-Policy (no
`allow-same-origin`) so hosted pages cannot access the Jarvis web origin or cookies. Each served
response is metered against the owner's download transfer limit and counted for the Sites view.
"""

from __future__ import annotations

import os
import re
from dataclasses import replace
from http import HTTPStatus
from typing import TYPE_CHECKING, Final
from urllib.parse import quote, unquote

from jarvis import contract
from jarvis_host.webchat import workspace_api
from jarvis_host.webchat.artifact_api import ViewReply
from jarvis_host.webchat.site_build import collect, fingerprint
from jarvis_host.webchat.site_store import (
    DEFAULT_TTL_HOURS,
    SITE_ID,
    VISIBILITY,
    Site,
    SiteConflictError,
    SiteError,
    validate_ttl_hours,
)
from jarvis_host.webchat.workspaces import (
    WorkspaceError,
    list_dir,
)

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Callable

    from jarvis_host.webchat.server import Site as ServerSite
from jarvis_host.webchat.auth import Identity
from jarvis_host.webchat.site_store import SiteStore

PUBLIC_PREFIX: Final = "/sites/"
OWNER_READS: Final = frozenset({"/api/sites"})
OWNER_WRITES: Final = frozenset({"/api/sites/create", "/api/sites/update", "/api/sites/delete"})
_SITE_ID: Final = re.compile(SITE_ID)
_TITLE_MAX: Final[int] = contract.LIMITS["site"]["title_characters"]
_TEXT: Final = "text/plain; charset=utf-8"
_HTML: Final = "text/html; charset=utf-8"
_CONTENT_TYPES: Final[dict[str, str]] = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/plain; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".pdf": "application/pdf",
    ".xml": "application/xml; charset=utf-8",
}


def store_for(site: ServerSite) -> SiteStore:
    """The site store for this site, created beside the artifact store on first use."""
    return site.site_store()


def _site_csp(site: ServerSite, site_id: str) -> str:
    """Sandboxed CSP for a hosted site: opaque origin, assets scoped to this site only."""
    origin = (site.origin or "").rstrip("/")
    source = f"{origin}{PUBLIC_PREFIX}{site_id}/" if origin else "'none'"
    return (
        "sandbox allow-scripts allow-popups allow-downloads; "
        "default-src 'none'; "
        f"script-src 'unsafe-inline' data: {source}; "
        f"style-src 'unsafe-inline' data: {source}; "
        f"img-src data: blob: {source}; "
        f"font-src data: {source}; "
        f"media-src data: blob: {source}; "
        f"connect-src {source}; "
        "object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    )


def _entry(site: ServerSite, record: Site, views: int | None = None) -> dict[str, object]:
    """One site record as the web chat's Sites list entry."""
    store = store_for(site)
    expired = record.expired()
    return {
        "id": record.site_id,
        "title": record.title,
        "path": record.rel,
        "visibility": record.visibility,
        "url": f"{PUBLIC_PREFIX}{record.site_id}/",
        "views_today": store.views_today(record.site_id) if views is None else views,
        "revision": record.revision,
        "version": record.version,
        "rollback": bool(record.previous),
        "updated_at": record.updated,
        "live": bool(record.version) and not expired,
        "expired": expired,
        "expires_at": record.expires,
        "created_at": record.created,
    }


def _error(status: HTTPStatus, message: str) -> workspace_api.Answer:
    return workspace_api.Answer.error(status, message)


def _folder_exists(site: ServerSite, profile: str, rel: str) -> bool:
    """True when `rel` names a folder inside the profile's workspace."""
    if site.chat.sandbox is None:
        return False
    try:
        mount = site.chat.sandbox.workspaces.mount(profile)
        list_dir(mount, rel)
    except WorkspaceError, OSError, ValueError:
        return False
    return True


def _host_rel(body: dict[str, object]) -> str | workspace_api.Answer:
    """The requested workspace folder, cleaned, or the error reply when it is missing."""
    rel = body.get("path")
    if not isinstance(rel, str) or not rel.strip():
        return _error(HTTPStatus.BAD_REQUEST, "A path is required.")
    rel = "/".join(part for part in rel.strip().split("/") if part not in {"", "."})
    if not rel or any(part.startswith(".") for part in rel.split("/")):
        return _error(HTTPStatus.BAD_REQUEST, "A path is required.")
    return rel


def _ttl_hours(
    body: dict[str, object], *, default: float | None = DEFAULT_TTL_HOURS
) -> float | workspace_api.Answer | None:
    if "ttl_hours" not in body or body["ttl_hours"] is None:
        return default
    try:
        return validate_ttl_hours(body["ttl_hours"])
    except SiteError as exc:
        return _error(HTTPStatus.BAD_REQUEST, str(exc))


def _visibility(body: dict[str, object]) -> str | workspace_api.Answer:
    """The requested visibility, or the error reply when it is not a known one."""
    visibility = body.get("visibility", "private")
    if not isinstance(visibility, str) or visibility not in VISIBILITY:
        return _error(HTTPStatus.BAD_REQUEST, f"Visibility must be one of {sorted(VISIBILITY)}.")
    return visibility


def inventory(site: ServerSite, profile: str) -> list[dict[str, object]]:
    """Account-bound starting snapshot shared by the worker and the management page."""
    store = store_for(site)
    counts = store.counts(profile)
    return [_entry(site, row, counts.get(row.site_id, 0)) for row in store.list_for(profile)]


def list_sites(site: ServerSite, profile: str) -> workspace_api.Answer:
    """All sites the caller hosts, oldest first."""
    download = site.usage_store().usage(profile).download
    return workspace_api.Answer(
        HTTPStatus.OK,
        {
            "sites": inventory(site, profile),
            "download": {
                "remaining": None
                if download.limit is None
                else max(0, download.limit - download.used),
                "resets": download.resets,
            },
        },
    )


class TransferLimitError(SiteError):
    """The account cannot serve even one complete page."""


def _releases(site: ServerSite) -> SiteStore:
    def verify(record: Site, data: bytes, db: sqlite3.Connection) -> None:
        # Called with the candidate head selected inside the transaction. A failure rolls
        # back both the pointer and all writes before a concurrent reader can see them.
        remaining = site.usage_store().usage(record.profile).download
        if remaining.limit is not None and remaining.limit - remaining.used < len(data):
            raise TransferLimitError("This page exceeds the remaining hourly transfer allowance.")
        probe = replace(site, sites=replace(store_for(site), probe=db))
        path = f"{PUBLIC_PREFIX}{record.site_id}/"
        owner = Identity("", "", linked_profile=record.profile)
        response = public_get(probe, path, web_user=owner)
        guest = public_get(probe, path, web_user=None)
        audience = HTTPStatus.OK if record.visibility == "public" else HTTPStatus.NOT_FOUND
        if (
            not response
            or response.status != HTTPStatus.OK
            or response.mime != _HTML
            or response.data != data
        ):
            raise SiteError("The hosted page failed verification.")
        if not guest or guest.status != audience:
            raise SiteError("The hosted audience could not be verified.")

    return replace(store_for(site), verify=verify)


def _candidate(
    site: ServerSite, profile: str, rel: str, body: dict[str, object]
) -> dict[str, bytes]:
    if os.getenv("JARVIS_DISABLE_SITE_RELEASES") or site.chat.sandbox is None:
        raise SiteError("New releases are disabled.")
    root = site.chat.sandbox.workspaces.mount(profile)
    files = collect(root, rel)
    if "build" in body and body["build"] != fingerprint(files):
        raise SiteConflictError("The build changed since verification.")
    return files


def _parse_create(
    site: ServerSite, profile: str, body: dict[str, object]
) -> tuple[str, str, str, float | None] | workspace_api.Answer:
    rel = _host_rel(body)
    if isinstance(rel, workspace_api.Answer):
        return rel
    if not _folder_exists(site, profile, rel):
        return _error(HTTPStatus.NOT_FOUND, "That folder is not in the workspace.")
    visibility = _visibility(body)
    if isinstance(visibility, workspace_api.Answer):
        return visibility
    ttl = _ttl_hours(body)
    if isinstance(ttl, workspace_api.Answer):
        return ttl
    raw_title = body.get("title")
    title = (
        raw_title.strip()[:_TITLE_MAX] if isinstance(raw_title, str) and raw_title.strip() else rel
    )
    return rel, title, visibility, ttl


def create_site(
    site: ServerSite,
    profile: str,
    body: dict[str, object],
    *,
    cancelled: Callable[[], bool] | None = None,
) -> workspace_api.Answer:
    """Host a workspace folder at an unguessable link."""
    parsed = _parse_create(site, profile, body)
    if isinstance(parsed, workspace_api.Answer):
        return parsed
    rel, title, visibility, ttl = parsed
    try:
        files = _candidate(site, profile, rel, body)
        record = _releases(site).create(
            profile=profile,
            rel=rel,
            title=title,
            visibility=visibility,
            files=files,
            cancelled=cancelled,
            new_only="build" in body,
            ttl_hours=ttl,
        )
    except (SiteConflictError, TransferLimitError) as exc:
        status = (
            HTTPStatus.CONFLICT
            if isinstance(exc, SiteConflictError)
            else HTTPStatus.TOO_MANY_REQUESTS
        )
        return _error(status, str(exc))
    except (SiteError, WorkspaceError, OSError, ValueError) as exc:
        return _error(
            HTTPStatus.BAD_REQUEST, str(exc) if isinstance(exc, SiteError) else "Build unavailable."
        )
    return workspace_api.Answer(HTTPStatus.OK, {"site": _entry(site, record)})


def update_site(
    site: ServerSite,
    profile: str,
    body: dict[str, object],
    *,
    cancelled: Callable[[], bool] | None = None,
) -> workspace_api.Answer:
    """Change a hosted site's title or visibility."""
    owned = _owned(site, profile, body.get("id"))
    if isinstance(owned, workspace_api.Answer):
        return owned
    title = owned.title
    visibility = owned.visibility
    if "title" in body:
        if not isinstance(body["title"], str) or not body["title"].strip():
            return _error(HTTPStatus.BAD_REQUEST, "Title cannot be blank.")
        title = body["title"].strip()[:_TITLE_MAX]
    if "visibility" in body:
        if not isinstance(body["visibility"], str) or body["visibility"] not in VISIBILITY:
            return _error(
                HTTPStatus.BAD_REQUEST,
                f"Visibility must be one of {sorted(VISIBILITY)}.",
            )
        visibility = body["visibility"]
    if (
        visibility == "public"
        and visibility != owned.visibility
        and (os.getenv("JARVIS_DISABLE_SITE_RELEASES") or not owned.version or owned.expired())
    ):
        return _error(
            HTTPStatus.BAD_REQUEST,
            "Put the site online again before you make it public."
            if owned.expired()
            else "Public sharing requires an enabled, verified release.",
        )
    return _apply(site, owned, body, title, visibility, cancelled=cancelled)


def _parse_apply(
    owned: Site, body: dict[str, object], title: str, visibility: str
) -> tuple[str, float | None] | workspace_api.Answer:
    action = body.get("action", "edit")
    if not isinstance(action, str) or action not in {"edit", "release", "rollback", "resume"}:
        return _error(HTTPStatus.BAD_REQUEST, "Unknown action.")
    if body.get("revision", owned.revision) != owned.revision:
        return _error(HTTPStatus.CONFLICT, "This site changed. Refresh before updating.")
    if action != "edit" and (visibility != owned.visibility or title != owned.title):
        return _error(HTTPStatus.BAD_REQUEST, "Change visibility or title separately.")
    ttl = _ttl_hours(body, default=DEFAULT_TTL_HOURS if action == "resume" else None)
    if isinstance(ttl, workspace_api.Answer):
        return ttl
    if action == "resume" and os.getenv("JARVIS_DISABLE_SITE_RELEASES"):
        return _error(HTTPStatus.BAD_REQUEST, "New releases are disabled.")
    return action, ttl


def _apply(  # ruff: ignore[too-many-parameters] - guarded update and cancellation
    site: ServerSite,
    owned: Site,
    body: dict[str, object],
    title: str,
    visibility: str,
    *,
    cancelled: Callable[[], bool] | None,
) -> workspace_api.Answer:
    parsed = _parse_apply(owned, body, title, visibility)
    if isinstance(parsed, workspace_api.Answer):
        return parsed
    action, ttl = parsed
    profile = owned.profile
    try:
        files = _candidate(site, profile, owned.rel, body) if action == "release" else None
        record = _releases(site).update(
            owned.site_id,
            title=title,
            visibility=visibility,
            expected=owned.revision,
            files=files,
            rollback=action == "rollback",
            resume=action == "resume",
            ttl_hours=ttl,
            cancelled=cancelled,
        )
    except (SiteConflictError, TransferLimitError) as exc:
        status = (
            HTTPStatus.CONFLICT
            if isinstance(exc, SiteConflictError)
            else HTTPStatus.TOO_MANY_REQUESTS
        )
        return _error(status, str(exc))
    except (SiteError, WorkspaceError, OSError, ValueError) as exc:
        return _error(
            HTTPStatus.BAD_REQUEST, str(exc) if isinstance(exc, SiteError) else "Build unavailable."
        )
    return workspace_api.Answer(HTTPStatus.OK, {"site": _entry(site, record)})


def delete_site(
    site: ServerSite,
    profile: str,
    body: dict[str, object],
    *,
    cancelled: Callable[[], bool] | None = None,
) -> workspace_api.Answer:
    """Stop hosting a site; the workspace folder itself is untouched."""
    owned = _owned(site, profile, body.get("id"))
    if isinstance(owned, workspace_api.Answer):
        return owned
    if body.get("revision", owned.revision) != owned.revision:
        return _error(HTTPStatus.CONFLICT, "This site changed. Refresh before stopping.")
    try:
        store_for(site).delete(owned.site_id, expected=owned.revision, cancelled=cancelled)
    except SiteConflictError as exc:
        return _error(HTTPStatus.CONFLICT, str(exc))
    return workspace_api.Answer(HTTPStatus.OK, {"deleted": True})


def _owned(site: ServerSite, profile: str, site_id: object) -> Site | workspace_api.Answer:
    """The caller's own site record, or a 400/404 reply."""
    if not isinstance(site_id, str) or not _SITE_ID.fullmatch(site_id):
        return _error(HTTPStatus.BAD_REQUEST, "An id is required.")
    try:
        return store_for(site).owner(profile, site_id)
    except SiteError:
        return _error(HTTPStatus.NOT_FOUND, "Site not found.")


def owner_read(site: ServerSite, profile: str, path: str) -> workspace_api.Answer:
    """Dispatch one of `OWNER_READS` for the signed-in owner."""
    if path == "/api/sites":
        return list_sites(site, profile)
    return workspace_api.Answer.error(HTTPStatus.NOT_FOUND, "Unknown site route.")


def owner_write(
    site: ServerSite, profile: str, path: str, body: dict[str, object]
) -> workspace_api.Answer:
    """Dispatch one of `OWNER_WRITES` for the signed-in owner."""
    if path == "/api/sites/create":
        return create_site(site, profile, body)
    if path == "/api/sites/update":
        return update_site(site, profile, body)
    if path == "/api/sites/delete":
        return delete_site(site, profile, body)
    return workspace_api.Answer.error(HTTPStatus.NOT_FOUND, "Unknown site route.")


def public_get(site: ServerSite, path: str, *, web_user: Identity | None) -> ViewReply | None:
    """Serve one hosted site request, or None when the path is not a site."""
    if not path.startswith(PUBLIC_PREFIX):
        return None
    remainder = path[len(PUBLIC_PREFIX) :]
    site_id, sep, rest = remainder.partition("/")
    if not _SITE_ID.fullmatch(site_id):
        return _view(HTTPStatus.NOT_FOUND, "Site not found.")
    record = store_for(site).get(site_id)
    if record is None or not record.version or record.expired() or not site.shows(record.profile):
        return _view(HTTPStatus.NOT_FOUND, "Site not found.")
    if record.visibility == "private" and (web_user is None or web_user.profile != record.profile):
        return _view(HTTPStatus.NOT_FOUND, "Site not found.")
    if not sep:
        return _redirect(f"{PUBLIC_PREFIX}{site_id}/")
    reply = _serve_file(site, record, site_id, rest)
    if reply.status == HTTPStatus.OK and reply.mime == _HTML and store_for(site).probe is None:
        store_for(site).note_view(record.site_id)
    return reply


def _view(status: HTTPStatus, message: str) -> ViewReply:
    return ViewReply(status, _TEXT, message.encode("utf-8"))


def _mime_for(name: str) -> str:
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return _CONTENT_TYPES.get(f".{ext}", "application/octet-stream")


def _charge(site: ServerSite, profile: str, size: int) -> ViewReply | None:
    """Charge `size` bytes against the owner's hourly download quota."""
    refused = workspace_api.Meter(site.usage_store(), source="web").charge(
        profile, "download", size
    )
    if refused is None:
        return None
    msg = str((refused.body or {}).get("error", "Site unavailable.")).encode("utf-8")
    return ViewReply(refused.status, _TEXT, msg, extra=refused.extra)


def _page(
    site: ServerSite, record: Site, path: str, data: bytes, *, probe: bool = False
) -> ViewReply:
    """Use the same path, MIME and serving policy for the transaction probe and the live URL."""
    if not probe and (refused := _charge(site, record.profile, len(data))):
        return refused
    csp = _site_csp(site, record.site_id)
    return ViewReply(
        HTTPStatus.OK, _mime_for(path), data, extra=(("Content-Security-Policy", csp),)
    )


def _serve_file(site: ServerSite, record: Site, site_id: str, rest: str) -> ViewReply:
    store = store_for(site)
    path = unquote(rest)
    if not path or path.endswith("/"):
        path += "index.html"
    data = store.asset(record, path)
    if data is None:
        if store.asset(record, path + "/index.html") is not None:
            return _redirect(f"{PUBLIC_PREFIX}{site_id}/{quote(path)}/")
        return _view(HTTPStatus.NOT_FOUND, "File not found.")
    return _page(site, record, path, data, probe=store.probe is not None)


def _redirect(location: str) -> ViewReply:
    """A permanent redirect that keeps relative links inside the hosted folder working."""
    return ViewReply(HTTPStatus.MOVED_PERMANENTLY, _TEXT, b"", extra=(("Location", location),))


def finish_chat(  # ruff: ignore[too-many-parameters] - immutable turn snapshot and output
    site: ServerSite,
    profile: str,
    rows: list[dict[str, object]],
    plan: dict[str, object],
    cancelled: Callable[[], bool],
    *,
    delivery: dict[str, object] | None = None,
) -> str:
    """Apply a single completed turn's proposal using server-owned identity and revisions."""
    if cancelled():
        return ""
    action = plan.get("action")
    key = plan.get("id")
    row = next((r for r in rows if r["id"] == key), None)
    conflict = "Sites could not apply the update. Refresh Sites to check the current release."
    if not isinstance(action, str) or (
        key is not None and (not row or row["revision"] != plan.get("revision"))
    ):
        return conflict
    if action != "build" and not row:
        return conflict
    if row and action == "build" and row["path"] != plan.get("path"):
        return conflict
    answer = _chat_action(site, profile, plan, cancelled)
    if action == "stop" and answer.status == HTTPStatus.OK:
        return "Hosting stopped. The source files are still in Files."
    return _receipt(site, profile, answer, delivery)


def _chat_action(
    site: ServerSite, profile: str, plan: dict[str, object], cancelled: Callable[[], bool]
) -> workspace_api.Answer:
    key = plan.get("id")
    action = plan.get("action")
    target = {"id": key, "revision": plan.get("revision")}
    if action == "build" and isinstance(plan.get("build"), str):
        if not key:
            return create_site(site, profile, plan, cancelled=cancelled)
        target.update(action="release", build=plan["build"])
        if "ttl_hours" in plan:
            target["ttl_hours"] = plan["ttl_hours"]
    elif action == "resume":
        target["action"] = "resume"
        if "ttl_hours" in plan:
            target["ttl_hours"] = plan["ttl_hours"]
    elif action == "stop":
        return delete_site(site, profile, target, cancelled=cancelled)
    elif action == "rename":
        target["title"] = plan.get("title")
    elif action == "rollback":
        target["action"] = "rollback"
    elif isinstance(action, str) and action in contract.CHOICES["site_visibility"]:
        target["visibility"] = action
    else:
        return _error(HTTPStatus.BAD_REQUEST, "Invalid Sites action.")
    return update_site(site, profile, target, cancelled=cancelled)


def _receipt(
    site: ServerSite, profile: str, answer: workspace_api.Answer, delivery: dict[str, object] | None
) -> str:
    conflict = "Refresh Sites to check the current release."
    body = answer.body or {}
    item = body.get("site")
    if not isinstance(item, dict):
        return f"Sites made no change. {body.get('error', conflict)}"
    try:
        live = store_for(site).owner(profile, item["id"])
    except SiteError:
        return conflict
    if live.revision != item["revision"] or not store_for(site).asset(live, "index.html"):
        return conflict
    if delivery is not None:
        delivery.update(url=item["url"], visibility=live.visibility, revision=live.revision)
    url = site.origin.rstrip("/") + str(item["url"])
    return f"[Open site]({url}) · {live.visibility} · revision {live.revision}"
