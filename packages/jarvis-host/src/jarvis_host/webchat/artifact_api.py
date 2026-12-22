"""Owner management and shared read-only routes for workspace artifacts (ADR 0061).

Owner routes (`/api/artifacts*`) require an admitted Jarvis web session and act only on the
account's own workspace under `artifacts/`. Shared viewer routes (`/a/<id>`, `/api/shared/artifact`)
check `ArtifactStore.can_view` using either a public link, a view-only `jarvis-viewer` cookie, or
an admitted session, and enforce the owner's hourly download transfer limit.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, Final
from urllib.parse import parse_qs

from jarvis.artifacts import (
    ARTIFACTS_DIR,
    CATEGORIES,
    KINDS,
    MAX_ARTIFACT_BYTES,
    artifact_extension,
    artifact_kind,
    slugify,
    validate_artifact_path,
)
from jarvis_host.webchat import workspace_api
from jarvis_host.webchat.artifact_store import (
    ARTIFACT_ID,
    ArtifactShare,
    ArtifactStore,
    Publication,
    ViewerIdentity,
    can_view,
    normalize_target,
)
from jarvis_host.webchat.artifact_view import render_artifact_page, render_signin_gate
from jarvis_host.webchat.workspaces import (
    WorkspaceError,
    WorkspaceStaleError,
    WorkspaceTooLargeError,
    download_file,
    list_dir,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from jarvis_host.webchat.auth import Identity
    from jarvis_host.webchat.chat import ChatService
    from jarvis_host.webchat.server import Site
    from jarvis_host.webchat.usage import UsageStore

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
                    "kind": artifact_kind(rel),
                    "size": entry["size"],
                    "mtime": entry["mtime"],
                    "share": share.entry(),
                }
            )
    return workspace_api.Answer(HTTPStatus.OK, {"artifacts": items})


def read_artifact(
    chat: ChatService, store: ArtifactStore, profile: str, query: str, usage: UsageStore
) -> workspace_api.Answer:
    """Read one owned artifact's preview, revision and share settings."""
    rel = _query_one(query, "path")
    try:
        validate_artifact_path(rel)
    except ValueError:
        return workspace_api.Answer.error(HTTPStatus.NOT_FOUND, "This artifact could not be found.")
    answer = workspace_api.files(
        chat,
        profile,
        "/api/artifact",
        f"path={rel}",
        meter=workspace_api.Meter(usage),
    )
    if answer.status != HTTPStatus.OK or answer.body is None:
        return answer
    share = store.ensure(profile, rel)
    return workspace_api.Answer(
        HTTPStatus.OK,
        {**answer.body, "kind": artifact_kind(rel), "share": share.entry()},
    )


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
        return workspace_api.Answer.error(
            HTTPStatus.BAD_REQUEST, "Provide title, category, kind, and content."
        )
    if (
        category not in CATEGORIES
        or kind not in KINDS
        or not isinstance(language, str)
        or not isinstance(overwrite, bool)
    ):
        return workspace_api.Answer.error(
            HTTPStatus.BAD_REQUEST, "Provide title, category, kind, and content."
        )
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
    return workspace_api.Answer(
        HTTPStatus.OK,
        {**answer.body, "kind": artifact_kind(rel), "share": share.entry()},
    )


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
        return workspace_api.Answer.error(HTTPStatus.BAD_REQUEST, "Choose an artifact to save.")
    try:
        validate_artifact_path(rel)
    except ValueError:
        return workspace_api.Answer.error(HTTPStatus.BAD_REQUEST, "Choose a valid artifact path.")
    answer = workspace_api.save(
        chat, profile, body, edit_limit=MAX_ARTIFACT_BYTES, meter=workspace_api.Meter(usage)
    )
    if answer.status != HTTPStatus.OK or answer.body is None:
        return answer
    share = store.set_share(profile, rel, mode="private")
    return workspace_api.Answer(
        HTTPStatus.OK,
        {**answer.body, "kind": artifact_kind(rel), "share": share.entry()},
    )


def delete_artifact(
    chat: ChatService, store: ArtifactStore, profile: str, body: dict[str, object]
) -> workspace_api.Answer:
    """Delete one owned artifact file and its sharing metadata."""
    rel = body.get("path")
    if not isinstance(rel, str):
        return workspace_api.Answer.error(HTTPStatus.BAD_REQUEST, "Choose an artifact to delete.")
    try:
        validate_artifact_path(rel)
    except ValueError:
        return workspace_api.Answer.error(HTTPStatus.BAD_REQUEST, "Choose a valid artifact path.")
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
        return workspace_api.Answer.error(
            HTTPStatus.CONFLICT, "The artifact changed. Reopen it and review the saved version."
        )
    except WorkspaceTooLargeError, OSError:
        return workspace_api.Answer.error(HTTPStatus.NOT_FOUND, "Artifact unavailable.")
    return Publication(title, hashlib.sha256(content).hexdigest())


def _parse_targets(raw_list: object) -> list[tuple[str, str]] | workspace_api.Answer | None:
    parsed_list: list[tuple[str, str]] | None = None
    if raw_list is not None:
        if not isinstance(raw_list, list):
            return workspace_api.Answer.error(HTTPStatus.BAD_REQUEST, "Provide a list of accounts.")
        parsed_list = []
        for item in raw_list:
            if not isinstance(item, dict):
                return workspace_api.Answer.error(
                    HTTPStatus.BAD_REQUEST, "Each entry needs a provider and target."
                )
            prov, target = item.get("provider"), item.get("target")
            if not isinstance(prov, str) or not isinstance(target, str):
                return workspace_api.Answer.error(
                    HTTPStatus.BAD_REQUEST, "Each entry needs a provider and target."
                )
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
        return workspace_api.Answer.error(HTTPStatus.BAD_REQUEST, "Choose an artifact and mode.")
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
    google: bool
    discord: bool
    shows: Callable[[str], bool]  # whether what an account shared is shown now

    def share(self, artifact_id: str) -> ArtifactShare | None:
        """Find what is shared under an ID, unless its owner may not use the service any more."""
        share = self.store.get_by_id(artifact_id)
        return share if share is not None and self.shows(share.profile) else None


def _read_shared_content(
    ctx: SharedContext, share: ArtifactShare
) -> tuple[str, workspace_api.Answer | None]:
    mount = _mount(ctx.chat, share.profile)
    if isinstance(mount, workspace_api.Answer):
        return "", mount
    try:
        _, raw = download_file(mount, share.path, max_bytes=MAX_ARTIFACT_BYTES)
    except WorkspaceTooLargeError, ValueError, OSError:
        return "", workspace_api.Answer.error(HTTPStatus.NOT_FOUND, "Artifact not found.")
    if share.mode != "private" and not ctx.store.matches_content(share, raw):
        return "", workspace_api.Answer.error(HTTPStatus.NOT_FOUND, "Artifact not found.")
    if refused := workspace_api.Meter(ctx.usage, source="web").charge(
        share.profile, "download", len(raw)
    ):
        return "", refused
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return "", workspace_api.Answer.error(
            HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "This artifact cannot be previewed."
        )
    return text, None


def view_shared_page(
    ctx: SharedContext,
    artifact_id: str,
    *,
    web_user: Identity | None,
    viewer: ViewerIdentity | None,
) -> ViewReply:
    """Serve the standalone read-only HTML viewer page at `/a/<id>`."""
    share = ctx.share(artifact_id)
    if share is None:
        return ViewReply(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"Artifact not found.")
    allowed = can_view(
        share,
        owner_profile=web_user.profile if web_user else "",
        web_email=web_user.email if web_user else "",
        web_discord=_discord_id(web_user),
        viewer=viewer,
    )
    if not allowed:
        if share.mode == "whitelist":
            gate = render_signin_gate(
                share.id, google=ctx.google, discord=ctx.discord, viewer=viewer
            )
            return ViewReply(HTTPStatus.FORBIDDEN, "text/html; charset=utf-8", gate)
        return ViewReply(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"Artifact not found.")
    text, err = _read_shared_content(ctx, share)
    if err is not None:
        msg = str((err.body or {}).get("error", "Artifact unavailable.")).encode("utf-8")
        return ViewReply(err.status, "text/plain; charset=utf-8", msg, extra=err.extra)
    page = render_artifact_page(
        share,
        kind=artifact_kind(share.path),
        content=text,
        viewer=viewer if web_user is None else None,
    )
    return ViewReply(HTTPStatus.OK, "text/html; charset=utf-8", page)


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
        return workspace_api.Answer.error(HTTPStatus.NOT_FOUND, "Artifact not found.")
    allowed = can_view(
        share,
        owner_profile=web_user.profile if web_user else "",
        web_email=web_user.email if web_user else "",
        web_discord=_discord_id(web_user),
        viewer=viewer,
    )
    if not allowed:
        if share.mode == "whitelist":
            return workspace_api.Answer.error(
                HTTPStatus.FORBIDDEN,
                "Sign in to view this artifact.",
                more={
                    "signin": True,
                    "google": ctx.google,
                    "discord": ctx.discord,
                    "artifact": share.id,
                },
            )
        return workspace_api.Answer.error(HTTPStatus.NOT_FOUND, "Artifact not found.")
    text, err = _read_shared_content(ctx, share)
    if err is not None:
        return err
    return workspace_api.Answer(
        HTTPStatus.OK,
        {
            "id": share.id,
            "title": share.title or share.path.rsplit("/", 1)[-1],
            "path": share.path,
            "kind": artifact_kind(share.path),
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
        google=site.google is not None,
        discord=site.auth is not None,
        shows=site.shows,
    )


_PUBLIC_PREFIX: Final = "/a/"


def public_get(
    site: Site,
    path: str,
    query: str,
    *,
    web_user: Identity | None,
    viewer_cookie: str,
) -> ViewReply | workspace_api.Answer | None:
    """Answer `/a/<id>` or `/api/shared/artifact` if `path` matches, else None."""
    if path.startswith(_PUBLIC_PREFIX):
        artifact_id = path.removeprefix(_PUBLIC_PREFIX)
        if artifact_id and "/" not in artifact_id:
            viewer = site.artifact_store().viewer_session(viewer_cookie)
            return view_shared_page(
                shared_context(site), artifact_id, web_user=web_user, viewer=viewer
            )
    if path == "/api/shared/artifact":
        viewer = site.artifact_store().viewer_session(viewer_cookie)
        return view_shared_json(shared_context(site), query, web_user=web_user, viewer=viewer)
    return None
