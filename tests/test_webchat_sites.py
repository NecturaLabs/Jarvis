"""Hosted workspace sites: SiteStore CRUD, owner routes, and public serving."""

from __future__ import annotations

import re
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, override

import httpx
import pytest

from jarvis import config_testers
from jarvis.config import ModelConfig
from jarvis.config_testers import TierLimits
from jarvis.model import StrataModel
from jarvis_host.webchat.artifact_store import ArtifactStore
from jarvis_host.webchat.auth import (
    SESSION_COOKIE,
    AuthError,
    AuthStore,
    DiscordAuth,
    GoogleAuth,
    Identity,
)
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.sandbox import Sandbox
from jarvis_host.webchat.server import Server, Site
from jarvis_host.webchat.site_store import SITE_ID, SiteError, SiteStore
from jarvis_host.webchat.terms import TERMS_VERSION
from jarvis_host.webchat.usage import UsageStore
from jarvis_host.webchat.workspaces import Workspaces

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

OWNER = Identity("1000", "Owner", email="owner@example.com")
OTHER = Identity("1301", "Other", email="other@example.com")
GOOGLE_GUEST = Identity("google:g-outsider", "Outsider", email="guest@example.com")
DISCORD_GUEST = Identity("99999999999999999", "GuestD")
SMALL_LIMITS = config_testers.TestersConfig(
    t1=TierLimits(five_hours=1000, week=5000),
    upload_bytes_per_hour=2000,
    download_bytes_per_hour=500,
)


class FakeWorkspaces(Workspaces):
    """In-directory workspaces for hermetic tests."""

    def __init__(self, root: Path) -> None:
        super().__init__(root, root / "fuse")

    @override
    def mount(self, profile: str) -> Path:
        folder = self.root / profile / "workspace"
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    @override
    def used(self, profile: str) -> int | None:
        return 0


@dataclass(frozen=True, slots=True)
class FakeGoogle(GoogleAuth):
    """GoogleAuth stub returning a preset Identity without network calls."""

    identity: Identity = GOOGLE_GUEST

    @override
    def _identify(self, client: httpx.Client, code: str, verifier: str) -> Identity:
        if code != "good-google":
            raise AuthError
        return self.identity


@dataclass(frozen=True, slots=True)
class FakeDiscord(DiscordAuth):
    """DiscordAuth stub returning a preset Identity without network calls."""

    identity: Identity = DISCORD_GUEST

    @override
    def _identify(self, client: httpx.Client, code: str, verifier: str) -> Identity:
        if code != "good-discord":
            raise AuthError
        return self.identity


@dataclass(frozen=True)
class SitesServer:
    """A running hosted site with its auth store and workspaces."""

    origin: str
    site: Site
    store: AuthStore
    workspaces: FakeWorkspaces
    owner_cookie: str
    other_cookie: str

    def page(self, cookie: str = "") -> httpx.Client:
        headers: dict[str, str] = {"Origin": self.origin}
        if cookie:
            headers["Cookie"] = f"{SESSION_COOKIE}={cookie}"
        return httpx.Client(
            base_url=self.origin,
            trust_env=False,
            headers=headers,
            follow_redirects=True,
        )


@contextmanager
def _running(tmp_path: Path) -> Generator[SitesServer]:
    """Run one hosted site with both test accounts admitted."""
    workspaces = FakeWorkspaces(tmp_path / "workspaces")
    model = StrataModel(
        ModelConfig(base_url="http://127.0.0.1:9/v1"),
        "key",
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"data": []})),
    )
    store = AuthStore(tmp_path / "auth.sqlite3")
    usage = UsageStore(tmp_path / "usage.sqlite3", SMALL_LIMITS, store.is_owner)
    artifacts = ArtifactStore(tmp_path / "artifacts.sqlite3")
    chat = ChatService(model, sandbox=Sandbox(workspaces))
    site = Site(
        "",
        tmp_path,
        chat,
        testers=SMALL_LIMITS,
        usage=usage,
        artifacts=artifacts,
    )
    store.allow_discord("1000", permitted=True, owner=True)
    store.allow_discord("1301", permitted=True)
    owner_cookie = store.grant(OWNER) or ""
    other_cookie = store.grant(OTHER) or ""
    owner_user = store.session(owner_cookie)
    other_user = store.session(other_cookie)
    assert owner_user is not None
    assert other_user is not None
    site.terms().accept(owner_user.profile, TERMS_VERSION)
    site.terms().accept(other_user.profile, TERMS_VERSION)
    with Server(0, site) as srv:
        origin = f"http://127.0.0.1:{srv.server_address[1]}"
        srv.site = replace(
            site,
            origin=origin,
            auth=FakeDiscord("2000", "fixture", f"{origin}/auth/callback", store),
            google=FakeGoogle("2001", "fixture", f"{origin}/auth/google/callback", store),
        )
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            yield SitesServer(
                origin=origin,
                site=srv.site,
                store=store,
                workspaces=workspaces,
                owner_cookie=owner_cookie,
                other_cookie=other_cookie,
            )
        finally:
            srv.shutdown()
            thread.join(timeout=5)


def test_site_store_crud_and_views(tmp_path: Path) -> None:
    """SiteStore validates visibility and rel, isolates profiles, and counts views."""
    store = SiteStore(tmp_path / "sites.sqlite3")
    first = store.create(profile="p1", rel="one", title="First", visibility="public")
    assert re.fullmatch(SITE_ID, first.site_id)
    assert first.created > 0
    with pytest.raises(SiteError, match="Visibility"):
        store.create(profile="p1", rel="two", title="Two", visibility="weird")
    time.sleep(0.01)
    second = store.create(profile="p1", rel="two", title="Two", visibility="private")
    assert [row.rel for row in store.list_for("p1")] == ["one", "two"]
    assert store.list_for("p2") == ()
    assert store.get(first.site_id) == first
    assert store.get("nope") is None
    with pytest.raises(SiteError, match="not found"):
        store.owner("p2", first.site_id)
    assert store.owner("p1", first.site_id) == first
    renamed = store.update(first.site_id, title="Renamed", visibility="private")
    assert renamed.title == "Renamed"
    assert renamed.visibility == "private"
    with pytest.raises(SiteError, match="Visibility"):
        store.update(second.site_id, visibility="secret")
    with pytest.raises(SiteError, match="not found"):
        store.update("missing", title="X")
    assert store.views_today(first.site_id) == 0
    store.note_view(first.site_id)
    store.note_view(first.site_id)
    store.note_view(second.site_id)
    assert store.views_today(first.site_id) == 2
    assert store.views_today(second.site_id) == 1
    store.delete(first.site_id)
    assert store.get(first.site_id) is None
    assert store.views_today(first.site_id) == 0
    assert len(store.list_for("p1")) == 1


def test_owner_crud_and_cross_profile_isolation(tmp_path: Path) -> None:
    """The owner routes list, create, update and delete a site within one profile."""
    with _running(tmp_path) as srv:
        owner_identity = srv.store.session(srv.owner_cookie)
        assert owner_identity is not None
        owner_profile = owner_identity.profile
        demo = srv.workspaces.mount(owner_profile) / "demo-site"
        demo.mkdir(parents=True, exist_ok=True)
        (demo / "index.html").write_text("<h1>Hi</h1>", encoding="utf-8")
        with srv.page(srv.owner_cookie) as owner, srv.page(srv.other_cookie) as other:
            assert owner.get("/api/sites").json()["sites"] == []
            assert other.get("/api/sites").json()["sites"] == []
            created = owner.post("/api/sites/create", json={"path": "demo-site", "title": "Demo"})
            assert created.status_code == 200
            body = created.json()["site"]
            site_id = body["id"]
            assert body["visibility"] == "public"
            assert body["path"] == "demo-site"
            assert body["url"] == f"/sites/{site_id}/"
            assert body["views_today"] == 0
            assert isinstance(body["created_at"], float)
            assert body["created_at"] > 0
            assert (tmp_path / "sites.sqlite3").stat().st_mode & 0o777 == 0o600
            again = owner.post("/api/sites/create", json={"path": "demo-site/"})
            assert again.json()["site"]["id"] == site_id
            listed = owner.get("/api/sites").json()["sites"]
            assert [row["id"] for row in listed] == [site_id]
            assert other.get("/api/sites").json()["sites"] == []
            assert owner.post("/api/sites/create", json={"path": ""}).status_code == 400
            assert (
                owner.post("/api/sites/create", json={"path": "missing-folder"}).status_code == 404
            )
            bad = owner.post(
                "/api/sites/create", json={"path": "demo-site", "visibility": "secret"}
            )
            assert bad.status_code == 400
            updated = owner.post(
                "/api/sites/update",
                json={"id": site_id, "title": "Demo v2", "visibility": "private"},
            )
            assert updated.status_code == 200
            assert updated.json()["site"]["title"] == "Demo v2"
            assert updated.json()["site"]["visibility"] == "private"
            assert (
                owner.post(
                    "/api/sites/update", json={"id": site_id, "visibility": "secret"}
                ).status_code
                == 400
            )
            assert (
                owner.post("/api/sites/update", json={"id": site_id, "title": "   "}).status_code
                == 400
            )
            assert (
                other.post("/api/sites/update", json={"id": site_id, "title": "Nope"}).status_code
                == 404
            )
            assert other.post("/api/sites/delete", json={"id": site_id}).status_code == 404
            with srv.page() as anon:
                assert anon.get("/api/sites").status_code == 401
                assert anon.post("/api/sites/create", json={"path": "demo-site"}).status_code == 401
            assert owner.post("/api/sites/delete", json={"id": site_id}).status_code == 200
            assert owner.get("/api/sites").json()["sites"] == []
            assert other.get("/api/sites").json()["sites"] == []


def test_public_site_serves_files_and_listing(tmp_path: Path) -> None:
    """A public site serves its index, assets and a listing, with 404s outside it."""
    with _running(tmp_path) as srv:
        owner_identity = srv.store.session(srv.owner_cookie)
        assert owner_identity is not None
        folder = srv.workspaces.mount(owner_identity.profile) / "portfolio"
        (folder / "assets").mkdir(parents=True, exist_ok=True)
        (folder / "index.html").write_text("<h1>Welcome</h1>", encoding="utf-8")
        (folder / "style.css").write_text("body{}", encoding="utf-8")
        (folder / "assets" / "notes.txt").write_text("secret notes", encoding="utf-8")
        with srv.page(srv.owner_cookie) as owner:
            created = owner.post(
                "/api/sites/create", json={"path": "portfolio", "title": "Portfolio"}
            )
            assert created.status_code == 200
            site_id = created.json()["site"]["id"]
        with srv.page() as anon:
            page = anon.get(f"/sites/{site_id}/")
            assert page.status_code == 200
            assert page.headers["content-type"].startswith("text/html")
            assert "Welcome" in page.text
            css = anon.get(f"/sites/{site_id}/style.css")
            assert css.status_code == 200
            assert css.headers["content-type"].startswith("text/css")
            notes = anon.get(f"/sites/{site_id}/assets/notes.txt")
            assert notes.status_code == 200
            assert notes.text == "secret notes"
            assert anon.get(f"/sites/{site_id}/missing.txt").status_code == 404
            redirect = anon.get(f"/sites/{site_id}/assets", follow_redirects=False)
            assert redirect.status_code == 301
            assert redirect.headers["location"] == f"/sites/{site_id}/assets/"
            listing = anon.get(f"/sites/{site_id}/assets/")
            assert listing.status_code == 200
            assert listing.headers["content-type"].startswith("text/html")
            assert "notes.txt" in listing.text
            assert anon.get("/sites/nope-not-valid/").status_code == 404
        # Only 200 OK responses count as views (4 here), not 301s or 404s.
        assert srv.site.site_store().views_today(site_id) == 4


def test_public_site_csp_redirects_and_escaping(tmp_path: Path) -> None:
    """Hosted sites sandbox CSP, redirect directory roots, decode spaces, and block traversal."""
    with _running(tmp_path) as srv:
        owner_identity = srv.store.session(srv.owner_cookie)
        assert owner_identity is not None
        root = srv.workspaces.mount(owner_identity.profile)
        folder = root / "demo"
        (folder / "docs").mkdir(parents=True, exist_ok=True)
        (folder / "index.html").write_text("<h1>Hi</h1>", encoding="utf-8")
        (folder / "docs" / "index.html").write_text("<h2>Docs</h2>", encoding="utf-8")
        (folder / "my notes.txt").write_text("spaced notes", encoding="utf-8")
        (root / "outside.txt").write_text("do not leak", encoding="utf-8")
        with srv.page(srv.owner_cookie) as owner:
            site_id = owner.post("/api/sites/create", json={"path": "demo"}).json()["site"]["id"]
        with srv.page() as anon:
            root_redir = anon.get(f"/sites/{site_id}", follow_redirects=False)
            assert root_redir.status_code == 301
            assert root_redir.headers["location"] == f"/sites/{site_id}/"
            docs_redir = anon.get(f"/sites/{site_id}/docs", follow_redirects=False)
            assert docs_redir.status_code == 301
            assert docs_redir.headers["location"] == f"/sites/{site_id}/docs/"
            page = anon.get(f"/sites/{site_id}/")
            csp = page.headers["content-security-policy"]
            assert csp.startswith("sandbox ")
            assert "allow-same-origin" not in csp
            assert f"/sites/{site_id}/" in csp
            spaced = anon.get(f"/sites/{site_id}/my%20notes.txt")
            assert spaced.status_code == 200
            assert spaced.text == "spaced notes"
            assert anon.get(f"/sites/{site_id}/%2e%2e/outside.txt").status_code == 404
            (folder / "empty").mkdir()
            listing = anon.get(f"/sites/{site_id}/empty/")
            assert listing.status_code == 200
            assert listing.headers["content-type"].startswith("text/html")
            listing_csp = listing.headers["content-security-policy"]
            assert listing_csp.startswith("sandbox;")
            assert "allow-scripts" not in listing_csp


def test_public_site_enforces_download_quota(tmp_path: Path) -> None:
    """Served site bytes count against a non-owner account's hourly download limit."""
    with _running(tmp_path) as srv:
        other_identity = srv.store.session(srv.other_cookie)
        assert other_identity is not None
        folder = srv.workspaces.mount(other_identity.profile) / "big"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "index.html").write_text("x" * 600, encoding="utf-8")
        with srv.page(srv.other_cookie) as other:
            created = other.post("/api/sites/create", json={"path": "big", "title": "Big"})
            assert created.status_code == 200
            site_id = created.json()["site"]["id"]
        with srv.page() as anon:
            assert anon.get(f"/sites/{site_id}/").status_code == 429
        assert srv.site.site_store().views_today(site_id) == 0


def test_private_site_requires_owner(tmp_path: Path) -> None:
    """A private site is invisible to guests and other accounts until the owner flips it."""
    with _running(tmp_path) as srv:
        owner_identity = srv.store.session(srv.owner_cookie)
        assert owner_identity is not None
        owner_profile = owner_identity.profile
        folder = srv.workspaces.mount(owner_profile) / "private-site"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "index.html").write_text("<h1>Secret</h1>", encoding="utf-8")
        with (
            srv.page(srv.owner_cookie) as owner,
            srv.page(srv.other_cookie) as other,
            srv.page() as anon,
        ):
            created = owner.post(
                "/api/sites/create", json={"path": "private-site", "visibility": "private"}
            )
            assert created.status_code == 200
            site_id = created.json()["site"]["id"]
            assert anon.get(f"/sites/{site_id}/").status_code == 404
            assert other.get(f"/sites/{site_id}/").status_code == 404
            mine = owner.get(f"/sites/{site_id}/")
            assert mine.status_code == 200
            assert "Secret" in mine.text
            listed = owner.get("/api/sites").json()["sites"]
            assert listed[0]["visibility"] == "private"
            flipped = owner.post("/api/sites/update", json={"id": site_id, "visibility": "public"})
            assert flipped.status_code == 200
            assert anon.get(f"/sites/{site_id}/").status_code == 200
            assert owner.post("/api/sites/delete", json={"id": site_id}).status_code == 200
            assert anon.get(f"/sites/{site_id}/").status_code == 404
            assert owner.get(f"/sites/{site_id}/").status_code == 404
