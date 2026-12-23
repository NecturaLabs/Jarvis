"""Owner management and shared read-only routes for workspace artifacts (ADR 0061).

Owner routes (`/api/artifacts*`) require an admitted Jarvis web session and act only on the
account's own workspace under `artifacts/`. Shared viewer routes (`/a/<id>`, `/a/<id>/document`,
`/api/shared/artifact`) check `ArtifactStore.can_view` using either a public link, a view-only
`jarvis-viewer` cookie, or an admitted session, and enforce the owner's hourly download transfer
limit.
"""

from __future__ import annotations

import functools
import hashlib
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, Final
from urllib.parse import parse_qs

from jarvis import config, contract
from jarvis.artifacts import (
    ARTIFACTS_DIR,
    CATEGORIES,
    MAX_ARTIFACT_BYTES,
    TYPED,
    artifact_extension,
    artifact_kind,
    as_shown,
    slugify,
    validate_artifact_path,
)
from jarvis.operations import OperationError
from jarvis_host.reports import BuiltReports
from jarvis_host.webchat import artifact_document, workspace_api
from jarvis_host.webchat.artifact_store import (
    ARTIFACT_ID,
    ArtifactShare,
    ArtifactStore,
    Publication,
    ViewerIdentity,
    can_view,
    normalize_target,
)
from jarvis_host.webchat.artifact_view import (
    document_address,
    render_artifact_page,
    render_signin_gate,
)
from jarvis_host.webchat.pagefiles import CSP
from jarvis_host.webchat.workspaces import (
    WorkspaceError,
    WorkspaceStaleError,
    WorkspaceTooLargeError,
    changed_at,
    download_file,
    list_dir,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from jarvis.artifacts import Reports
    from jarvis_host.webchat.auth import AuthStore, Identity
    from jarvis_host.webchat.chat import ChatService
    from jarvis_host.webchat.server import Site
    from jarvis_host.webchat.usage import UsageStore

TEXTS = contract.TEXTS["artifacts"]
# A file's own time may lag behind the clock by a moment.
_CLOCK_SECONDS: Final = 1
OWNER_READS: Final = frozenset({"/api/artifacts", "/api/artifact"})
OWNER_WRITES: Final = frozenset(
    {
        "/api/artifacts/create",
        "/api/artifacts/save",
        "/api/artifacts/delete",
        "/api/artifacts/share",
    }
)


@dataclass(frozen=True, slots=True)
class ViewReply:
    """An HTML or JSON response for a shared viewer request."""

    status: int
    mime: str
    data: bytes
    extra: tuple[tuple[str, str], ...] = ()


def _discord_id(user: Identity | None) -> str:
    if user is None or user.provider != "discord":
        return ""
    return user.principal.removeprefix("discord:")


def _mount(chat: ChatService, profile: str) -> Path | workspace_api.Answer:
    if chat.sandbox is None:
        return workspace_api.Answer.error(HTTPStatus.NOT_FOUND, workspace_api.UNAVAILABLE)
    try:
        return chat.sandbox.workspaces.mount(profile)
    except WorkspaceError:
        return workspace_api.Answer.error(HTTPStatus.SERVICE_UNAVAILABLE, workspace_api.NOT_MOUNTED)


def _query_one(query: str, name: str) -> str:
    try:
        values = parse_qs(query, max_num_fields=4).get(name, [])
    except ValueError:
        return ""
    return values[0] if len(values) == 1 else ""


def builder() -> Reports:
    """Return what writes the pages of reports and plans."""
    return BuiltReports.of(config.load().tools)


def _as_shown(store: ArtifactStore, mount: Path, rel: str, text: str) -> tuple[str, str]:
    """Return what the artifact `rel` is and what is sent of it, for the `text` just read there."""
    if (kind := artifact_kind(rel)) != "html":
        return kind, text
    # Its time is taken after its text: a file put there in between is later, never earlier.
    earlier = changed_at(mount, rel) < store.since()
    return as_shown(rel, text, builder(), earlier=earlier)


def _opened(  # ruff: ignore[too-many-parameters] - what it has to be, keyword-only
    store: ArtifactStore,
    mount: Path,
    rel: str,
    *,
    share: ArtifactShare | None = None,
    revision: str | None = None,
    refuse: Callable[[int], workspace_api.Answer | None] = lambda _size: None,
) -> tuple[str, str, int] | workspace_api.Answer | None:
    """Read an artifact: what it is, what is sent of it and what that counts, None without one.

    The larger counts, its file or what is sent: a page is built anew from what the file holds.

    It has to be what was approved for `share`, and still the `revision`, when those are given.
    `refuse` is asked with the size of a page before that is built.
    """
    try:
        _, raw = download_file(mount, rel, max_bytes=MAX_ARTIFACT_BYTES, revision=revision)
        if share and share.mode != "private" and not store.matches_content(share, raw):
            return None
        text = raw.decode("utf-8")
        if artifact_kind(rel) == "html" and (refused := refuse(len(raw))):
            return refused
        kind, shown = _as_shown(store, mount, rel, text)
        return kind, shown, max(len(raw), len(shown.encode("utf-8")))
    except WorkspaceStaleError:
        status, words = HTTPStatus.CONFLICT, "changed"
    except UnicodeDecodeError:
        status, words = HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "no_text"
    except OperationError:  # what builds pages is not there
        status, words = HTTPStatus.SERVICE_UNAVAILABLE, "unbuilt"
    except WorkspaceTooLargeError, ValueError, OSError:
        return None
    return workspace_api.Answer.error(status, TEXTS[words])


def _kind(store: ArtifactStore, mount: Path, rel: str) -> str:
    """Return what the artifact `rel` is, or by its name alone when nothing can tell."""
    kind = artifact_kind(rel)
    if kind != "html":
        return kind
    found = _opened(store, mount, rel)
    if isinstance(found, tuple):
        return found[0]
    return kind if found and found.status == HTTPStatus.SERVICE_UNAVAILABLE else "code"


def list_artifacts(chat: ChatService, store: ArtifactStore, profile: str) -> workspace_api.Answer:
    """List every saved file under `artifacts/<category>/` with its sharing metadata."""
    mount = _mount(chat, profile)
    if isinstance(mount, workspace_api.Answer):
        return mount
    shares = store.for_profile(profile)
    items: list[dict[str, object]] = []
    for category in CATEGORIES:
        try:
            listing = list_dir(mount, f"{ARTIFACTS_DIR}/{category}")
        except ValueError, OSError:
            continue
        entries = listing.get("entries")
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("kind") != "file":
                continue
            rel = str(entry["path"])
            try:
                validate_artifact_path(rel)
            except ValueError:
                continue
            share = shares.get(rel) or store.ensure(profile, rel)
            items.append(
                {
                    "path": rel,
                    "category": category,
                    "name": entry["name"],
                    "kind": _kind(store, mount, rel),
                    "size": entry["size"],
                    "mtime": entry["mtime"],
                    "share": share.entry(),
                }
            )
    return workspace_api.Answer(HTTPStatus.OK, {"artifacts": items})


def _with_share(
    chat: ChatService, store: ArtifactStore, file: dict[str, object], share: ArtifactShare
) -> workspace_api.Answer:
    """Answer with a file and what it is as an artifact. What was done to it stays done."""
    mount = _mount(chat, share.profile)
    is_there = not isinstance(mount, workspace_api.Answer)
    kind = _kind(store, mount, share.path) if is_there else artifact_kind(share.path)
    return workspace_api.Answer(HTTPStatus.OK, {**file, "kind": kind, "share": share.entry()})


def read_artifact(
    chat: ChatService, store: ArtifactStore, profile: str, query: str, usage: UsageStore
) -> workspace_api.Answer:
    """Read one owned artifact's preview, revision and share settings."""
    rel = _query_one(query, "path")
    try:
        validate_artifact_path(rel)
    except ValueError:
        return workspace_api.Answer.error(HTTPStatus.NOT_FOUND, TEXTS["none"])
    answer = workspace_api.files(
        chat,
        profile,
        "/api/artifact",
        f"path={rel}",
        meter=workspace_api.Meter(usage),
    )
    if answer.status != HTTPStatus.OK or answer.body is None:
        return answer
    return _with_share(chat, store, answer.body, store.ensure(profile, rel))


def create_artifact(
    chat: ChatService,
    store: ArtifactStore,
    profile: str,
    body: dict[str, object],
    usage: UsageStore,
) -> workspace_api.Answer:
    """Create a new artifact sorted under `artifacts/<category>/<slug>.<ext>`."""
    title = body.get("title")
    category = body.get("category")
    kind = body.get("kind")
    content = body.get("content")
    language = body.get("language", "")
    overwrite = body.get("overwrite", False)
    if not isinstance(title, str) or not title.strip() or not isinstance(content, str):
        return workspace_api.Answer.error(HTTPStatus.BAD_REQUEST, TEXTS["create"])
    if (
        category not in CATEGORIES
        or kind not in TYPED
        or not isinstance(language, str)
        or not isinstance(overwrite, bool)
    ):
        return workspace_api.Answer.error(HTTPStatus.BAD_REQUEST, TEXTS["create"])
    rel = f"{ARTIFACTS_DIR}/{category}/{slugify(title)}{artifact_extension(str(kind), language)}"
    answer = workspace_api.create(
        chat,
        profile,
        {
            **{key: body[key] for key in ("version", "revision") if key in body},
            "path": rel,
            "content": content,
            "overwrite": overwrite,
        },
        meter=workspace_api.Meter(usage),
    )
    if answer.status != HTTPStatus.OK or answer.body is None:
        return answer
    store.remove(profile, rel)
    share = store.ensure(profile, rel, title=title.strip())
    return _with_share(chat, store, answer.body, share)


def save_artifact(
    chat: ChatService,
    store: ArtifactStore,
    profile: str,
    body: dict[str, object],
    usage: UsageStore,
) -> workspace_api.Answer:
    """Save owner edits to an existing artifact under `artifacts/`."""
    rel = body.get("path")
    if not isinstance(rel, str):
        return workspace_api.Answer.error(HTTPStatus.BAD_REQUEST, TEXTS["save"])
    try:
        validate_artifact_path(rel)
    except ValueError:
        return workspace_api.Answer.error(HTTPStatus.BAD_REQUEST, TEXTS["path"])
    answer = workspace_api.save(
        chat, profile, body, edit_limit=MAX_ARTIFACT_BYTES, meter=workspace_api.Meter(usage)
    )
    if answer.status != HTTPStatus.OK or answer.body is None:
        return answer
    share = store.set_share(profile, rel, mode="private")
    return _with_share(chat, store, answer.body, share)


def delete_artifact(
    chat: ChatService, store: ArtifactStore, profile: str, body: dict[str, object]
) -> workspace_api.Answer:
    """Delete one owned artifact file and its sharing metadata."""
    rel = body.get("path")
    if not isinstance(rel, str):
        return workspace_api.Answer.error(HTTPStatus.BAD_REQUEST, TEXTS["delete"])
    try:
        validate_artifact_path(rel)
    except ValueError:
        return workspace_api.Answer.error(HTTPStatus.BAD_REQUEST, TEXTS["path"])
    answer = workspace_api.delete(chat, profile, {**body, "path": rel, "recursive": False})
    if answer.status == HTTPStatus.OK:
        store.remove(profile, rel)
    return answer


def _publication(
    chat: ChatService, profile: str, rel: str, title: str | None, revision: str | None
) -> Publication | workspace_api.Answer:
    mount = _mount(chat, profile)
    if isinstance(mount, workspace_api.Answer):
        return mount
    try:
        _, content = download_file(mount, rel, max_bytes=MAX_ARTIFACT_BYTES, revision=revision)
    except WorkspaceStaleError:
        return workspace_api.Answer.error(HTTPStatus.CONFLICT, TEXTS["changed"])
    except WorkspaceTooLargeError, OSError:
        return workspace_api.Answer.error(HTTPStatus.NOT_FOUND, TEXTS["gone"])
    return Publication(title, hashlib.sha256(content).hexdigest())


def _parse_targets(raw_list: object) -> list[tuple[str, str]] | workspace_api.Answer | None:
    parsed_list: list[tuple[str, str]] | None = None
    if raw_list is not None:
        if not isinstance(raw_list, list):
            return workspace_api.Answer.error(HTTPStatus.BAD_REQUEST, TEXTS["list"])
        parsed_list = []
        for item in raw_list:
            if not isinstance(item, dict):
                return workspace_api.Answer.error(HTTPStatus.BAD_REQUEST, TEXTS["entry"])
            prov, target = item.get("provider"), item.get("target")
            if not isinstance(prov, str) or not isinstance(target, str):
                return workspace_api.Answer.error(HTTPStatus.BAD_REQUEST, TEXTS["entry"])
            try:
                parsed_list.append(normalize_target(prov, target))
            except ValueError as exc:
                return workspace_api.Answer.error(HTTPStatus.BAD_REQUEST, str(exc))
    return parsed_list


def update_share(
    chat: ChatService, store: ArtifactStore, profile: str, body: dict[str, object]
) -> workspace_api.Answer:
    """Update sharing mode (`private`, `public`, `whitelist`) and optional whitelist entries."""
    rel = body.get("path")
    mode = body.get("mode")
    title = body.get("title")
    raw_list = body.get("whitelist")
    revision = body.get("revision")
    if revision is not None and not isinstance(revision, str):
        return workspace_api.Answer.error(
            HTTPStatus.BAD_REQUEST, workspace_api.TEXTS["revision_missing"]
        )
    if (
        not isinstance(rel, str)
        or not isinstance(mode, str)
        or (title is not None and not isinstance(title, str))
    ):
        return workspace_api.Answer.error(HTTPStatus.BAD_REQUEST, TEXTS["share"])
    parsed_list = _parse_targets(raw_list)
    if isinstance(parsed_list, workspace_api.Answer):
        return parsed_list
    try:
        validate_artifact_path(rel)
        publication = (
            Publication(title)
            if mode == "private"
            else _publication(chat, profile, rel, title, revision)
        )
        if isinstance(publication, workspace_api.Answer):
            return publication
        share = store.set_share(
            profile, rel, mode=mode, whitelist=parsed_list, publication=publication
        )
    except ValueError as exc:
        return workspace_api.Answer.error(HTTPStatus.BAD_REQUEST, str(exc))
    return workspace_api.Answer(HTTPStatus.OK, {"share": share.entry()})


@dataclass(frozen=True, slots=True)
class SharedContext:
    """Server dependencies for serving a shared read-only artifact."""

    chat: ChatService
    store: ArtifactStore
    usage: UsageStore
    auth: AuthStore | None
    google: bool
    discord: bool
    shows: Callable[[str], bool]  # whether what an account shared is shown now

    def share(self, artifact_id: str) -> ArtifactShare | None:
        """Find what is shared under an ID, unless its owner may not use the service any more."""
        share = self.store.get_by_id(artifact_id)
        return share if share is not None and self.shows(share.profile) else None


def _may_view(
    ctx: SharedContext, share: ArtifactShare, user: Identity | None, viewer: ViewerIdentity | None
) -> bool:
    profile = user.profile if user else ""
    if can_view(share, owner_profile=profile, web_discord=_discord_id(user), viewer=viewer):
        return True
    if share.mode != "whitelist" or user is None or ctx.auth is None:
        return False
    google = [item.target for item in share.whitelist if item.provider == "google"]
    return ctx.auth.signs_in_as(user.principal, google)


def _is_as_approved(ctx: SharedContext, share: ArtifactShare) -> bool:
    """Say whether the file of `share` surely is what was approved, by its time alone."""
    mount = _mount(ctx.chat, share.profile)
    if isinstance(mount, workspace_api.Answer):
        return False
    try:
        changed = changed_at(mount, share.path)
    except ValueError, OSError:
        return False
    return share.mode == "private" or changed + _CLOCK_SECONDS < share.updated_at


def _read_shared_content(
    ctx: SharedContext, share: ArtifactShare, *, for_frame: bool = False
) -> tuple[str, str] | workspace_api.Answer:
    """Read what was approved: what it is, and what is sent of it.

    It counts as the owner's transfer, but not `for_frame`: then its document counts.
    """
    mount = _mount(ctx.chat, share.profile)
    if isinstance(mount, workspace_api.Answer):
        return mount
    meter = workspace_api.Meter(ctx.usage, source="web")
    refuse = functools.partial(meter.charge, share.profile, "download", count=False)
    found = _opened(ctx.store, mount, share.path, share=share, refuse=refuse)
    if not isinstance(found, tuple):
        return found or workspace_api.Answer.error(HTTPStatus.NOT_FOUND, TEXTS["not_found"])
    kind, text, size = found
    if not (for_frame and kind == "html") and (
        refused := meter.charge(share.profile, "download", size)
    ):
        return refused
    return kind, text


def view_shared_page(
    ctx: SharedContext,
    artifact_id: str,
    *,
    web_user: Identity | None,
    viewer: ViewerIdentity | None,
    origin: str = "",
) -> ViewReply:
    """Serve the standalone read-only HTML viewer page at `/a/<id>`."""
    share = ctx.share(artifact_id)
    if share is None:
        return ViewReply(
            HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", TEXTS["not_found"].encode()
        )
    if not _may_view(ctx, share, web_user, viewer):
        if share.mode == "whitelist":
            gate = render_signin_gate(
                share.id, google=ctx.google, discord=ctx.discord, viewer=viewer
            )
            return ViewReply(HTTPStatus.FORBIDDEN, "text/html; charset=utf-8", gate)
        return ViewReply(
            HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", TEXTS["not_found"].encode()
        )
    found = _read_shared_content(ctx, share, for_frame=_is_as_approved(ctx, share))
    if isinstance(found, workspace_api.Answer):
        return _plainly(found)
    kind, text = found
    page = render_artifact_page(
        share, kind=kind, content=text, viewer=viewer if web_user is None else None
    )
    frame = f"{CSP}; frame-src {origin}{document_address(share)}"
    extra = (("Content-Security-Policy", frame),) if kind == "html" else ()
    return ViewReply(HTTPStatus.OK, artifact_document.HTML, page, extra=extra)


def _plainly(refused: workspace_api.Answer, extra: tuple[tuple[str, str], ...] = ()) -> ViewReply:
    """Turn a refusal into a page of its own: its words alone."""
    words = str((refused.body or {}).get("error", TEXTS["gone"])).encode("utf-8")
    return ViewReply(
        refused.status, "text/plain; charset=utf-8", words, extra=(*refused.extra, *extra)
    )


def view_shared_document(
    ctx: SharedContext,
    artifact_id: str,
    *,
    web_user: Identity | None,
    viewer: ViewerIdentity | None,
    framed: bool,
) -> ViewReply:
    """Serve a shared HTML artifact itself, for the frame of its page."""
    headers = artifact_document.headers(framed=framed)
    share = ctx.share(artifact_id)
    if (
        share is None
        or artifact_kind(share.path) != "html"
        or not _may_view(ctx, share, web_user, viewer)
    ):
        none = workspace_api.Answer.error(HTTPStatus.NOT_FOUND, TEXTS["not_found"])
        return _plainly(none, headers)
    found = _read_shared_content(ctx, share)
    if isinstance(found, workspace_api.Answer):
        return _plainly(found, headers)
    kind, text = found
    if kind != "html":
        none = workspace_api.Answer.error(HTTPStatus.NOT_FOUND, TEXTS["not_found"])
        return _plainly(none, headers)
    sent = artifact_document.closed(text)
    return ViewReply(HTTPStatus.OK, artifact_document.HTML, sent, extra=headers)


def _own_html(site: Site, profile: str, query: str) -> str | workspace_api.Answer:
    """Read one of the account's own HTML artifacts, as it is or as the `revision` asked for."""
    rel = _query_one(query, "path")
    none = workspace_api.Answer.error(HTTPStatus.NOT_FOUND, TEXTS["none"])
    try:
        validate_artifact_path(rel)
        kind = artifact_kind(rel)
    except ValueError:
        kind = ""
    if kind != "html":
        return none
    mount = _mount(site.chat, profile)
    if isinstance(mount, workspace_api.Answer):
        return mount
    revision = _query_one(query, "revision") or None
    meter = workspace_api.Meter(site.usage_store())
    refuse = functools.partial(meter.charge, profile, "download", count=False)
    found = _opened(site.artifact_store(), mount, rel, revision=revision, refuse=refuse)
    if not isinstance(found, tuple):
        unreadable = workspace_api.TEXTS["unreadable"]
        return found or workspace_api.Answer.error(HTTPStatus.NOT_FOUND, unreadable)
    kind, text, size = found
    if kind != "html":
        return none
    return meter.charge(profile, "download", size) or text


def preview(site: Site, profile: str, query: str, *, framed: bool) -> ViewReply:
    """Serve one of the account's own HTML artifacts, for the frame of the web chat."""
    headers = artifact_document.headers(framed=framed, page=site.page)
    found = _own_html(site, profile, query)
    if isinstance(found, workspace_api.Answer):
        return _plainly(found, headers)
    sent = artifact_document.closed(found)
    return ViewReply(HTTPStatus.OK, artifact_document.HTML, sent, extra=headers)


def view_shared_json(
    ctx: SharedContext,
    query: str,
    *,
    web_user: Identity | None,
    viewer: ViewerIdentity | None,
) -> workspace_api.Answer:
    """Serve shared artifact content as JSON at `/api/shared/artifact?id=<id>`."""
    artifact_id = _query_one(query, "id")
    share = ctx.share(artifact_id)
    if share is None:
        return workspace_api.Answer.error(HTTPStatus.NOT_FOUND, TEXTS["not_found"])
    if not _may_view(ctx, share, web_user, viewer):
        if share.mode == "whitelist":
            return workspace_api.Answer.error(
                HTTPStatus.FORBIDDEN,
                TEXTS["sign_in"],
                more={
                    "signin": True,
                    "google": ctx.google,
                    "discord": ctx.discord,
                    "artifact": share.id,
                },
            )
        return workspace_api.Answer.error(HTTPStatus.NOT_FOUND, TEXTS["not_found"])
    found = _read_shared_content(ctx, share)
    if isinstance(found, workspace_api.Answer):
        return found
    kind, text = found
    return workspace_api.Answer(
        HTTPStatus.OK,
        {
            "id": share.id,
            "title": share.title or share.path.rsplit("/", 1)[-1],
            "path": share.path,
            "kind": kind,
            "content": text,
            "read_only": True,
        },
    )


def valid_viewer_artifact(site: Site, query: str) -> str:
    """Return the artifact ID from `query` only if it exists and uses whitelist sharing."""
    artifact_id = _query_one(query, "artifact")
    if not ARTIFACT_ID.fullmatch(artifact_id):
        return ""
    share = shared_context(site).share(artifact_id)
    return share.id if share is not None and share.mode == "whitelist" else ""


def owner_read(site: Site, profile: str, path: str, query: str) -> workspace_api.Answer:
    """Dispatch one of `OWNER_READS` for the signed-in owner."""
    if path == "/api/artifacts":
        return list_artifacts(site.chat, site.artifact_store(), profile)
    return read_artifact(site.chat, site.artifact_store(), profile, query, site.usage_store())


def owner_write(
    site: Site, profile: str, path: str, body: dict[str, object]
) -> workspace_api.Answer:
    """Dispatch one of `OWNER_WRITES` for the signed-in owner."""
    store = site.artifact_store()
    if path == "/api/artifacts/create":
        return create_artifact(site.chat, store, profile, body, site.usage_store())
    if path == "/api/artifacts/save":
        return save_artifact(site.chat, store, profile, body, site.usage_store())
    if path == "/api/artifacts/delete":
        return delete_artifact(site.chat, store, profile, body)
    return update_share(site.chat, store, profile, body)


def grant_viewer_for(store: ArtifactStore, user: Identity) -> str:
    """Issue a view-only `jarvis-viewer` cookie token for `user` without touching web approval."""
    if user.provider == "google":
        return store.grant_viewer("google", email=user.email, name=user.name)
    return store.grant_viewer("discord", discord_id=_discord_id(user), name=user.name)


def shared_context(site: Site) -> SharedContext:
    """Build `SharedContext` from `site`."""
    return SharedContext(
        chat=site.chat,
        store=site.artifact_store(),
        usage=site.usage_store(),
        auth=site.auth_store,
        google=site.google is not None,
        discord=site.auth is not None,
        shows=site.shows,
    )


_PUBLIC_PREFIX: Final = "/a/"
_DOCUMENT: Final = "/document"
PREVIEW: Final = "/api/artifact/preview"


@dataclass(frozen=True, slots=True)
class Visit:
    """Who asks for something shared, at which of the site's addresses, and whether for a frame."""

    web_user: Identity | None
    viewer_cookie: str
    origin: str
    framed: bool


def public_get(
    site: Site, path: str, query: str, visit: Visit
) -> ViewReply | workspace_api.Answer | None:
    """Answer `/a/<id>`, its document or `/api/shared/artifact` if `path` matches, else None."""
    shown = path.removeprefix(_PUBLIC_PREFIX)
    artifact_id = shown.removesuffix(_DOCUMENT)
    is_page = path.startswith(_PUBLIC_PREFIX) and artifact_id and "/" not in artifact_id
    if not is_page and path != "/api/shared/artifact":
        return None
    ctx, user = shared_context(site), visit.web_user
    viewer = site.artifact_store().viewer_session(visit.viewer_cookie)
    if not is_page:
        return view_shared_json(ctx, query, web_user=user, viewer=viewer)
    if shown != artifact_id:
        return view_shared_document(
            ctx, artifact_id, web_user=user, viewer=viewer, framed=visit.framed
        )
    return view_shared_page(ctx, artifact_id, web_user=user, viewer=viewer, origin=visit.origin)
