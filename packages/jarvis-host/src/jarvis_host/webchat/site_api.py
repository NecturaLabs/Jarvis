"""Owner management and public serving routes for hosted workspace sites (ADR 0061).

Owner routes (`/api/sites*`) require an admitted Jarvis web session and act only on folders in the
account's own workspace. Public routes (`/sites/<site_id>/…`) serve any visitor for public sites
and only the owner for private ones, with a sandboxed Content-Security-Policy (no
`allow-same-origin`) so hosted pages cannot access the Jarvis web origin or cookies. Each served
response is metered against the owner's download transfer limit and counted for the Sites view.
"""

from __future__ import annotations

import html
import re
from http import HTTPStatus
from typing import TYPE_CHECKING, Final
from urllib.parse import quote, unquote

from jarvis_host.webchat import workspace_api
from jarvis_host.webchat.artifact_api import ViewReply
from jarvis_host.webchat.site_store import SITE_ID, VISIBILITY, Site, SiteError
from jarvis_host.webchat.workspaces import (
    WorkspaceError,
    WorkspaceTooLargeError,
    download_file,
    list_dir,
)

if TYPE_CHECKING:
    from pathlib import Path

    from jarvis_host.webchat.auth import Identity
    from jarvis_host.webchat.server import Site as ServerSite
    from jarvis_host.webchat.site_store import SiteStore

MAX_SITE_BYTES: Final = 20 * 1024 * 1024
PUBLIC_PREFIX: Final = "/sites/"
OWNER_READS: Final = frozenset({"/api/sites"})
OWNER_WRITES: Final = frozenset({"/api/sites/create", "/api/sites/update", "/api/sites/delete"})
_SITE_ID: Final = re.compile(SITE_ID)
_TITLE_MAX: Final = 200
_TEXT: Final = "text/plain; charset=utf-8"
_HTML: Final = "text/html; charset=utf-8"
_LISTING_CSP: Final = (
    "sandbox; default-src 'none'; style-src 'unsafe-inline'; "
    "object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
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
        f"script-src 'unsafe-inline' {source}; "
        f"style-src 'unsafe-inline' {source}; "
        f"img-src data: blob: {source}; "
        f"font-src {source}; "
        f"media-src blob: {source}; "
        f"connect-src {source}; "
        "object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    )


def _entry(site: ServerSite, record: Site) -> dict[str, object]:
    """One site record as the web chat's Sites list entry."""
    store = store_for(site)
    return {
        "id": record.site_id,
        "title": record.title,
        "path": record.rel,
        "visibility": record.visibility,
        "url": f"{PUBLIC_PREFIX}{record.site_id}/",
        "views_today": store.views_today(record.site_id),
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
    if not rel:
        return _error(HTTPStatus.BAD_REQUEST, "A path is required.")
    return rel


def _visibility(body: dict[str, object]) -> str | workspace_api.Answer:
    """The requested visibility, or the error reply when it is not a known one."""
    visibility = body.get("visibility", "public")
    if not isinstance(visibility, str) or visibility not in VISIBILITY:
        return _error(HTTPStatus.BAD_REQUEST, f"Visibility must be one of {sorted(VISIBILITY)}.")
    return visibility


def list_sites(site: ServerSite, profile: str) -> workspace_api.Answer:
    """All sites the caller hosts, oldest first."""
    rows = store_for(site).list_for(profile)
    return workspace_api.Answer(HTTPStatus.OK, {"sites": [_entry(site, row) for row in rows]})


def create_site(site: ServerSite, profile: str, body: dict[str, object]) -> workspace_api.Answer:
    """Host a workspace folder at an unguessable link."""
    rel = _host_rel(body)
    if isinstance(rel, workspace_api.Answer):
        return rel
    if not _folder_exists(site, profile, rel):
        return _error(HTTPStatus.NOT_FOUND, "That folder is not in the workspace.")
    title = body.get("title")
    if not isinstance(title, str) or not title.strip():
        title = rel
    visibility = _visibility(body)
    if isinstance(visibility, workspace_api.Answer):
        return visibility
    try:
        record = store_for(site).create(
            profile=profile,
            rel=rel,
            title=title.strip()[:_TITLE_MAX],
            visibility=visibility,
        )
    except SiteError as exc:
        return _error(HTTPStatus.BAD_REQUEST, str(exc))
    return workspace_api.Answer(HTTPStatus.OK, {"site": _entry(site, record)})


def update_site(site: ServerSite, profile: str, body: dict[str, object]) -> workspace_api.Answer:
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
    try:
        record = store_for(site).update(owned.site_id, title=title, visibility=visibility)
    except SiteError as exc:
        return _error(HTTPStatus.BAD_REQUEST, str(exc))
    return workspace_api.Answer(HTTPStatus.OK, {"site": _entry(site, record)})


def delete_site(site: ServerSite, profile: str, body: dict[str, object]) -> workspace_api.Answer:
    """Stop hosting a site; the workspace folder itself is untouched."""
    owned = _owned(site, profile, body.get("id"))
    if isinstance(owned, workspace_api.Answer):
        return owned
    store_for(site).delete(owned.site_id)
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
    if record is None:
        return _view(HTTPStatus.NOT_FOUND, "Site not found.")
    if record.visibility == "private" and (web_user is None or web_user.profile != record.profile):
        return _view(HTTPStatus.NOT_FOUND, "Site not found.")
    if not sep:
        return _redirect(f"{PUBLIC_PREFIX}{site_id}/")
    reply = _serve_file(site, record, site_id, rest)
    if reply.status == HTTPStatus.OK:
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


def _serve_bytes(site: ServerSite, profile: str, mime: str, data: bytes, csp: str) -> ViewReply:
    """Charge `data` against the owner's quota and return it under `csp`."""
    if refused := _charge(site, profile, len(data)):
        return refused
    return ViewReply(HTTPStatus.OK, mime, data, extra=(("Content-Security-Policy", csp),))


def _serve_directory(
    site: ServerSite, record: Site, mount: Path, clean: str, rest: str
) -> ViewReply:
    """Serve a hosted directory: redirect without trailing slash, index.html, or a listing."""
    rel = record.rel.strip("/")
    target = f"{rel}/{clean}" if clean else rel
    try:
        listing = list_dir(mount, target)
    except ValueError, OSError, WorkspaceError:
        return _view(HTTPStatus.NOT_FOUND, "Site not found.")
    if clean and not rest.endswith("/"):
        return _redirect(f"{PUBLIC_PREFIX}{record.site_id}/{quote(clean, safe='/')}/")
    try:
        name, data = download_file(mount, f"{target}/index.html", max_bytes=MAX_SITE_BYTES)
    except ValueError, OSError, WorkspaceTooLargeError:
        body = _listing_html(record.title, listing).encode("utf-8")
        return _serve_bytes(site, record.profile, _HTML, body, _LISTING_CSP)
    return _serve_bytes(
        site, record.profile, _mime_for(name), data, _site_csp(site, record.site_id)
    )


def _serve_file(site: ServerSite, record: Site, site_id: str, rest: str) -> ViewReply:
    """Read one file from the hosted folder, falling back to index.html or a listing."""
    if site.chat.sandbox is None:
        return _view(HTTPStatus.NOT_FOUND, workspace_api.UNAVAILABLE)
    try:
        mount = site.chat.sandbox.workspaces.mount(record.profile)
    except WorkspaceError:
        return _view(HTTPStatus.SERVICE_UNAVAILABLE, workspace_api.NOT_MOUNTED)
    rel = record.rel.strip("/")
    clean = unquote(rest).strip("/")
    target = f"{rel}/{clean}" if clean else rel
    if clean and not rest.endswith("/"):
        try:
            name, data = download_file(mount, target, max_bytes=MAX_SITE_BYTES)
        except ValueError, OSError, WorkspaceTooLargeError:
            pass
        else:
            return _serve_bytes(
                site, record.profile, _mime_for(name), data, _site_csp(site, site_id)
            )
    return _serve_directory(site, record, mount, clean, rest)


def _redirect(location: str) -> ViewReply:
    """A permanent redirect that keeps relative links inside the hosted folder working."""
    return ViewReply(HTTPStatus.MOVED_PERMANENTLY, _TEXT, b"", extra=(("Location", location),))


def _listing_html(title: str, listing: dict[str, object]) -> str:
    """A minimal, escaped directory listing for a folder without an index page."""
    entries = listing.get("entries")
    if not isinstance(entries, list):
        entries = []
    items: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            continue
        label = str(entry["name"]) + ("/" if entry.get("kind") == "dir" else "")
        items.append(f'<li><a href="{quote(label)}">{html.escape(label)}</a></li>')
    return (
        "<!doctype html><meta charset=utf-8><title>"
        + html.escape(title)
        + "</title><h1>"
        + html.escape(title)
        + "</h1><ul>"
        + "".join(items)
        + "</ul>"
    )
