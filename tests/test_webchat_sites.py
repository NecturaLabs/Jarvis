"""Hosted workspace sites: SiteStore CRUD, owner routes, and public serving."""

from __future__ import annotations

import re
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, cast, override

import httpx
import pytest

from jarvis import config_testers
from jarvis.artifacts import ARTIFACT_TEMPLATES, MAX_ARTIFACT_BYTES, load_artifact_template
from jarvis.config import ModelConfig
from jarvis.config_testers import TierLimits
from jarvis.model import StrataModel
from jarvis.operations import OperationRefusedError
from jarvis_host import enginelink
from jarvis_host.webchat import site_api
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
from jarvis_host.webchat.engine import EngineSandbox
from jarvis_host.webchat.preview import persona_prompt
from jarvis_host.webchat.run_control import chat_detail
from jarvis_host.webchat.sandbox import Sandbox
from jarvis_host.webchat.server import Server, Site
from jarvis_host.webchat.site_build import collect, fingerprint
from jarvis_host.webchat.site_store import SITE_ID, SiteError, SiteStore
from jarvis_host.webchat.site_tools import SiteTools
from jarvis_host.webchat.steering import Steering
from jarvis_host.webchat.store import Chats
from jarvis_host.webchat.terms import TERMS_VERSION
from jarvis_host.webchat.usage import UsageStore
from jarvis_host.webchat.web_state import WebTurn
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
    chat = ChatService(model, sandbox=EngineSandbox(Sandbox(workspaces), enginelink.BUILT))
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
            assert body["visibility"] == "private"
            assert body["path"] == "demo-site"
            assert body["url"] == f"/sites/{site_id}/"
            assert body["views_today"] == 0
            assert isinstance(body["created_at"], float)
            assert body["created_at"] > 0
            assert (tmp_path / "sites.sqlite3").stat().st_mode & 0o777 == 0o600
            again = owner.post("/api/sites/create", json={"path": "demo-site/", "title": "Demo"})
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


def test_public_site_serves_only_linked_assets(tmp_path: Path) -> None:
    """A public site serves its index and referenced assets, with 404s outside it."""
    with _running(tmp_path) as srv:
        owner_identity = srv.store.session(srv.owner_cookie)
        assert owner_identity is not None
        folder = srv.workspaces.mount(owner_identity.profile) / "portfolio"
        (folder / "assets").mkdir(parents=True, exist_ok=True)
        (folder / "index.html").write_text(
            '<link rel="stylesheet" href="style.css"><h1>Welcome</h1>', encoding="utf-8"
        )
        (folder / "style.css").write_text("body{}", encoding="utf-8")
        (folder / "assets" / "notes.txt").write_text("secret notes", encoding="utf-8")
        with srv.page(srv.owner_cookie) as owner:
            created = owner.post(
                "/api/sites/create",
                json={"path": "portfolio", "visibility": "public", "title": "Portfolio"},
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
            assert notes.status_code == 404
            assert anon.get(f"/sites/{site_id}/missing.txt").status_code == 404
            assert anon.get(f"/sites/{site_id}/assets/").status_code == 404
            assert anon.get("/sites/nope-not-valid/").status_code == 404
        assert srv.site.site_store().views_today(site_id) == 1


def test_public_site_csp_redirects_and_escaping(tmp_path: Path) -> None:
    """Hosted sites sandbox CSP, redirect directory roots, decode spaces, and block traversal."""
    with _running(tmp_path) as srv:
        owner_identity = srv.store.session(srv.owner_cookie)
        assert owner_identity is not None
        root = srv.workspaces.mount(owner_identity.profile)
        folder = root / "demo"
        (folder / "docs").mkdir(parents=True, exist_ok=True)
        (folder / "index.html").write_text(
            '<a href="docs/">Docs</a><img src="my%20photo.png">', encoding="utf-8"
        )
        (folder / "docs" / "index.html").write_text("<h2>Docs</h2>", encoding="utf-8")
        (folder / "my photo.png").write_text("spaced notes", encoding="utf-8")
        (root / "outside.txt").write_text("do not leak", encoding="utf-8")
        with srv.page(srv.owner_cookie) as owner:
            site_id = owner.post(
                "/api/sites/create", json={"path": "demo", "visibility": "public"}
            ).json()["site"]["id"]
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
            spaced = anon.get(f"/sites/{site_id}/my%20photo.png")
            assert spaced.status_code == 200
            assert spaced.text == "spaced notes"
            assert anon.get(f"/sites/{site_id}/%2e%2e/outside.txt").status_code == 404
            (folder / "empty").mkdir()
            listing = anon.get(f"/sites/{site_id}/empty/")
            assert listing.status_code == 404


def test_public_site_enforces_download_quota(tmp_path: Path) -> None:
    """Served site bytes count against a non-owner account's hourly download limit."""
    with _running(tmp_path) as srv:
        other_identity = srv.store.session(srv.other_cookie)
        assert other_identity is not None
        folder = srv.workspaces.mount(other_identity.profile) / "big"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "index.html").write_text(
            '<a href="extra.html">More</a>' + "x" * 450, encoding="utf-8"
        )
        (folder / "extra.html").write_text("z" * 50)
        with srv.page(srv.other_cookie) as other:
            created = other.post(
                "/api/sites/create", json={"path": "big", "visibility": "public", "title": "Big"}
            )
            assert created.status_code == 200
            site_id = created.json()["site"]["id"]
        with srv.page() as anon:
            assert anon.get(f"/sites/{site_id}/extra.html").status_code == 200
            assert anon.get(f"/sites/{site_id}/").status_code == 429
        assert srv.site.site_store().views_today(site_id) == 1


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


def test_release_is_private_atomic_and_reversible(tmp_path: Path) -> None:
    with _running(tmp_path) as srv, srv.page(srv.owner_cookie) as client, srv.page() as guest:
        user = srv.store.session(srv.owner_cookie)
        assert user
        folder = srv.workspaces.mount(user.profile) / "web"
        folder.mkdir()
        index = folder / "index.html"
        index.write_text("first")
        row = client.post("/api/sites/create", json={"path": "web"}).json()["site"]
        url = row["url"]
        assert row["visibility"] == "private"
        assert guest.get(url).status_code == 404
        index.write_text("second")
        assert client.get(url).text == "first"
        target = {"id": row["id"], "revision": row["revision"]}
        updated = client.post("/api/sites/update", json={**target, "action": "release"}).json()[
            "site"
        ]
        assert updated["url"] == url
        assert client.get(url).text == "second"
        assert (
            client.post("/api/sites/update", json={**target, "visibility": "public"}).status_code
            == 409
        )
        index.write_text('<script src="absent.js"></script>')
        current = {"id": row["id"], "revision": updated["revision"]}
        assert client.post("/api/sites/update", json={**current, "action": "release"}).is_error
        assert client.get(url).text == "second"
        assert client.post("/api/sites/update", json={**current, "action": "rollback"}).is_success
        assert client.get(url).text == "first"
        assert guest.get(url).status_code == 404


def test_duplicate_folder_reports_existing_audience(tmp_path: Path) -> None:
    store = SiteStore(tmp_path / "sites.sqlite3")
    original = store.create(profile="a", rel="web", title="First", visibility="public")
    with pytest.raises(SiteError, match="public"):
        store.create(profile="a", rel="web", title="Second", visibility="private")
    assert store.get(original.site_id) == original


@pytest.mark.parametrize("visibility", ["private", "public"])
def test_chat_delivery_uses_only_verified_assets_and_stays_at_the_same_url(
    tmp_path: Path, visibility: str
) -> None:

    with _running(tmp_path) as srv, srv.page(srv.owner_cookie) as owner, srv.page() as guest:
        user = srv.store.session(srv.owner_cookie)
        assert user
        root = srv.workspaces.mount(user.profile)
        folder = root / "demo"
        folder.mkdir()
        index = folder / "index.html"
        index.write_text('<script type="module" src="main.js"></script>')
        (folder / "main.js").write_text('import "./lib.js"')
        (folder / "lib.js").write_text('document.title="Ready"')
        plan: dict[str, object] = {
            "action": "build",
            "path": "demo",
            "build": fingerprint(collect(root, "demo")),
            "visibility": visibility,
        }
        receipt = site_api.finish_chat(srv.site, user.profile, [], plan, lambda: False)
        rows = site_api.inventory(srv.site, user.profile)
        row = rows[0]
        url = str(row["url"])
        assert srv.origin + url in receipt
        assert "data:text/javascript;base64," in owner.get(url).text
        assert guest.get(url).status_code == (200 if visibility == "public" else 404)
        index.write_text("intermediate")
        assert "intermediate" not in owner.get(url).text
        plan.update(id=row["id"])
        plan2 = {**plan, "revision": row["revision"], "build": fingerprint(collect(root, "demo"))}
        index.write_text("complete")
        assert "no change" in site_api.finish_chat(
            srv.site, user.profile, rows, plan2, lambda: False
        )
        plan2["build"] = fingerprint(collect(root, "demo"))
        assert not site_api.finish_chat(srv.site, user.profile, rows, plan2, lambda: True)
        assert "complete" not in owner.get(url).text
        assert srv.origin + url in site_api.finish_chat(
            srv.site, user.profile, rows, plan2, lambda: False
        )
        assert "no change" in site_api.finish_chat(
            srv.site, user.profile, rows, plan2, lambda: False
        )
        assert owner.get(url).text == "complete"
        assert site_api.inventory(srv.site, user.profile)[0]["visibility"] == visibility
        assert site_api.inventory(srv.site, user.profile)[0]["revision"] == 2


def test_inventory_never_publishes_an_unreleased_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    with _running(tmp_path) as srv, srv.page() as guest:
        user = srv.store.session(srv.owner_cookie)
        assert user
        folder = srv.workspaces.mount(user.profile) / "old"
        folder.mkdir()
        index = folder / "index.html"
        index.write_text("original")
        old = srv.site.site_store().create(
            profile=user.profile, rel="old", title="Demo", visibility="public"
        )
        monkeypatch.setenv("JARVIS_DISABLE_SITE_RELEASES", "1")
        assert not site_api.inventory(srv.site, user.profile)[0]["live"]
        index.write_text("draft")
        url = f"/sites/{old.site_id}/"
        assert guest.get(url).status_code == 404
        assert guest.get(url.rstrip("/"), follow_redirects=False).status_code == 404
        assert srv.site.site_store().get(old.site_id) == old
        assert index.read_text() == "draft"


def test_restored_chat_only_shows_structured_server_receipts(tmp_path: Path) -> None:

    with _running(tmp_path) as srv:
        chats = Chats(tmp_path / "chat.sqlite3")
        key = "a" * 32
        chat = srv.site.chat
        chats.add(
            key,
            "Example",
            "Build",
            "[Open site](https://example.com/sites/fiction/) · public · revision 1",
            1,
            mode="coding",
        )
        detail = chat_detail(chat, chats, key)
        assert detail
        assert "mode" not in detail
        link: dict[str, object] = {
            "url": "/sites/abcdefghijklmnop/",
            "visibility": "private",
            "revision": 1,
        }
        chats.add(key, "Example", "Build", "Done", 2, site=link)
        _, messages = chats.get(key, with_images=True) or ("", [])
        assert "site" not in messages[1]
        assert messages[3]["site"] == link


def test_unreleased_site_needs_an_explicit_update_even_after_mount_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _running(tmp_path) as srv, srv.page() as guest:
        user = srv.store.session(srv.owner_cookie)
        assert user
        folder = srv.workspaces.mount(user.profile) / "legacy"
        folder.mkdir()
        (folder / "index.html").write_text("original")
        row = srv.site.site_store().create(
            profile=user.profile, rel="legacy", title="Old", visibility="public"
        )

        def unavailable(*_: object) -> None:
            raise OSError

        with monkeypatch.context() as patch:
            patch.setattr(FakeWorkspaces, "mount", unavailable)
            assert not site_api.inventory(srv.site, user.profile)[0]["live"]
        url = f"/sites/{row.site_id}/"
        assert guest.get(url).status_code == 404
        assert srv.site.site_store().get(row.site_id) == row
        with srv.page(srv.owner_cookie) as owner:
            result = owner.post(
                "/api/sites/update", json={"id": row.site_id, "action": "release", "revision": 0}
            )
            assert result.status_code == 200
        assert guest.get(url).text == "original"


def test_site_release_refuses_an_inaccessible_candidate_and_keeps_last_good_version(
    tmp_path: Path,
) -> None:
    with _running(tmp_path) as srv, srv.page(srv.other_cookie) as client:
        account = srv.store.session(srv.other_cookie)
        assert account
        folder = srv.workspaces.mount(account.profile) / "demo"
        folder.mkdir()
        (folder / "index.html").write_text("ok")
        row = client.post("/api/sites/create", json={"path": "demo"}).json()["site"]
        (folder / "index.html").write_text("z" * 600)
        result = client.post(
            "/api/sites/update",
            json={"id": row["id"], "action": "release", "revision": row["revision"]},
        )
        assert result.status_code == 429
        assert client.get(row["url"]).text == "ok"


def test_resumed_release_uses_original_inventory_and_does_not_repeat(tmp_path: Path) -> None:
    with _running(tmp_path) as srv, srv.page(srv.owner_cookie) as client:
        account = srv.store.session(srv.owner_cookie)
        assert account
        folder = srv.workspaces.mount(account.profile) / "demo"
        folder.mkdir()
        (folder / "index.html").write_text("old")
        row = client.post("/api/sites/create", json={"path": "demo"}).json()["site"]
        relay = srv.site.chat.hosting
        assert relay
        turn = WebTurn(run_id="fixed")
        turn.sites = relay.inventory(account.profile, turn)
        turn.site_change = {
            "id": row["id"],
            "action": "rename",
            "revision": row["revision"],
            "title": "Changed",
        }
        assert "Open site" in relay.finish(turn, account.profile, "", lambda: False)
        resumed = WebTurn(run_id="fixed", recovering=True)
        resumed.sites = relay.inventory(account.profile, resumed)
        assert resumed.sites == turn.sites
        resumed.site_change = {"id": row["id"], "action": "stop", "revision": row["revision"] + 1}
        assert "Open site" not in relay.finish(resumed, account.profile, "", lambda: False)
        assert client.get(row["url"]).text == "old"
        assert site_api.inventory(srv.site, account.profile)[0]["revision"] == 2


def test_nested_build_embeds_fonts_modules_and_styles_without_exposing_source(
    tmp_path: Path,
) -> None:
    root = tmp_path / "build"
    assets = root / "assets"
    assets.mkdir(parents=True)
    (root / "index.html").write_text(
        '<link rel="stylesheet" href="assets/style.css">'
        "<style>img{background:url(assets/dot.png)}</style>"
        '<script type="module">import "./assets/main.mjs"</script>'
        '<img alt="dot" src="assets/dot.png" srcset="assets/dot.png 1x, assets/dot.png 2x">'
        '<a href="https://example.org/">External</a>'
    )
    (assets / "main.mjs").write_text('import {paint} from "./paint.js";paint()')
    (assets / "paint.js").write_text("export function paint(){}")
    (assets / "style.css").write_text('@font-face{font-family:Example;src:url("regular.woff2")}')
    (assets / "regular.woff2").write_bytes(b"font")
    (assets / "dot.png").write_bytes(b"dot")
    (root / "draft.html").write_text("not in build")
    files = collect(tmp_path, "build")
    assert "draft.html" not in files
    page = files["index.html"]
    assert b"data:text/css;base64," in page
    assert b"data:text/javascript;base64," in page
    assert b"data:image/png;base64," in page
    assert b"https://example.org/" in page
    assert b"assets/" not in page
    assert fingerprint(files) == fingerprint(collect(tmp_path, "build"))


@pytest.mark.parametrize(
    "entry",
    [
        '<base href="/">',
        '<form action="/submit"></form>',
        '<link rel="stylesheet" href="/styles.css">',
        '<script src="absent.js"></script>',
        '<script>fetch("./data.json").then(draw)</script>',
        '<img src="https://example.org/picture.jpg">',
        '<script type="module" src="cycle.js"></script>',
    ],
)
def test_unsupported_static_builds_stay_in_files(tmp_path: Path, entry: str) -> None:
    root = tmp_path / "demo"
    root.mkdir()
    (root / "index.html").write_text(entry)
    (root / "cycle.js").write_text('import "./cycle.js"')
    with pytest.raises(SiteError):
        collect(tmp_path, "demo")


def test_store_cancellation_preserves_current_and_previous_versions(tmp_path: Path) -> None:
    store = SiteStore(tmp_path / "sites.sqlite3")
    one = store.create(
        profile="demo",
        rel="site",
        title="Example",
        visibility="public",
        files={"index.html": b"one"},
    )
    two = store.update(one.site_id, files={"index.html": b"two"})
    with pytest.raises(SiteError, match="cancelled"):
        store.update(one.site_id, files={"index.html": b"three"}, cancelled=lambda: True)
    with pytest.raises(SiteError, match="cancellation"):
        store.delete(one.site_id, cancelled=lambda: True)
    assert store.get(one.site_id) == two
    assert store.asset(two, "index.html") == b"two"
    private = store.update(one.site_id, visibility="private")
    restored = store.update(one.site_id, rollback=True, expected=private.revision)
    assert store.asset(restored, "index.html") == b"one"
    assert restored.visibility == "private"


def test_unavailable_legacy_build_cannot_publish_a_later_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _running(tmp_path) as srv, srv.page() as guest:
        user = srv.store.session(srv.owner_cookie)
        assert user
        folder = srv.workspaces.mount(user.profile) / "old"
        folder.mkdir()
        old = srv.site.site_store().create(
            profile=user.profile, rel="old", title="Old", visibility="public"
        )
        assert not site_api.inventory(srv.site, user.profile)[0]["live"]
        (folder / "index.html").write_text("private draft")
        monkeypatch.setenv("JARVIS_DISABLE_SITE_RELEASES", "1")
        assert guest.get(f"/sites/{old.site_id}/").status_code == 404


def test_tool_free_preview_does_not_include_tool_instructions(tmp_path: Path) -> None:
    prompt = persona_prompt(tmp_path)
    assert "[[" not in prompt
    assert "{artifact_rule}" not in prompt


def test_actual_serving_failure_rolls_back_before_readers_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _running(tmp_path) as srv, srv.page(srv.owner_cookie) as client:
        account = srv.store.session(srv.owner_cookie)
        assert account
        folder = srv.workspaces.mount(account.profile) / "demo"
        folder.mkdir()
        (folder / "index.html").write_text("working")
        row = client.post("/api/sites/create", json={"path": "demo"}).json()["site"]
        (folder / "index.html").write_text("not served")
        with monkeypatch.context() as patch:
            patch.setattr(site_api, "public_get", lambda *_args, **_opts: None)
            result = client.post(
                "/api/sites/update", json={"id": row["id"], "action": "release", "revision": 1}
            )
            assert result.is_error
        assert client.get(row["url"]).text == "working"
        assert site_api.inventory(srv.site, account.profile)[0]["revision"] == 1


def test_waiting_steer_blocks_the_final_change(tmp_path: Path) -> None:
    with _running(tmp_path) as srv:
        account = srv.store.session(srv.owner_cookie)
        assert account
        relay = srv.site.chat.hosting
        assert relay
        steering = Steering()
        turn = WebTurn(run_id="editing")
        turn.sites = relay.inventory(account.profile, turn)
        assert steering.add("Draft only.")
        assert "waiting" in relay.finish(
            turn, account.profile, "OK", lambda: False, steering=steering
        )
        assert steering.left() == ("Draft only.",)
        assert not steering.add("More")
        assert not turn.site


def test_chat_management_preserves_url_and_checks_access_after_each_change(tmp_path: Path) -> None:
    with _running(tmp_path) as srv, srv.page(srv.owner_cookie) as owner, srv.page() as guest:
        account = srv.store.session(srv.owner_cookie)
        assert account
        root = srv.workspaces.mount(account.profile)
        folder = root / "example"
        folder.mkdir()
        index = folder / "index.html"
        index.write_text("first")
        row = owner.post("/api/sites/create", json={"path": "example"}).json()["site"]
        url = row["url"]
        relay = srv.site.chat.hosting
        assert relay

        def apply(action: str, **data: object) -> WebTurn:
            turn = WebTurn(run_id=action)
            turn.sites = relay.inventory(account.profile, turn)
            turn.site_change = {
                "action": action,
                "id": row["id"],
                "revision": turn.sites[0]["revision"],
                **data,
            }
            text = relay.finish(turn, account.profile, "Done.", lambda: False)
            if action == "stop":
                assert "Hosting stopped" in text
            else:
                assert srv.origin + url in text
                assert turn.site["url"] == url
            return turn

        assert apply("public").site["visibility"] == "public"
        assert guest.get(url).text == "first"
        index.write_text("second")
        assert (
            apply("build", path="example", build=fingerprint(collect(root, "example"))).site[
                "revision"
            ]
            == 3
        )
        assert guest.get(url).text == "second"
        assert apply("private").site["visibility"] == "private"
        assert guest.get(url).status_code == 404
        assert apply("rollback").site["visibility"] == "private"
        assert owner.get(url).text == "first"
        assert not apply("stop").site
        assert owner.get(url).status_code == 404
        assert index.read_text() == "second"


def test_failed_or_ambiguous_relay_has_no_receipt_or_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _running(tmp_path) as srv, srv.page(srv.owner_cookie) as owner:
        account = srv.store.session(srv.owner_cookie)
        other = srv.store.session(srv.other_cookie)
        assert account
        assert other
        folder = srv.workspaces.mount(account.profile) / "site"
        folder.mkdir()
        (folder / "index.html").write_text("ok")
        row = owner.post("/api/sites/create", json={"path": "site"}).json()["site"]
        relay = srv.site.chat.hosting
        assert relay
        rows = relay.inventory(account.profile)
        target = {"id": row["id"], "revision": row["revision"]}
        for proposal in (
            {"action": "stop"},
            {"action": "rollback", **target},
            {"action": "build", "path": "other", "build": "unknown", **target},
            {"action": "private", **target, "revision": 0},
            {"action": "unknown", **target},
            {"action": "rename", "title": "   ", **target},
        ):
            turn = WebTurn(sites=rows, site_change=dict[str, object](proposal))
            assert "Open site" not in relay.finish(turn, account.profile, "", lambda: False)
            assert not turn.site
        blocked = WebTurn(sites=rows, site_change={"action": "public", **target})
        assert "no change" in relay.finish(blocked, other.profile, "", lambda: False)
        blocked.todos = [{"status": "pending", "text": "One more check"}]
        assert "remain open" in relay.finish(blocked, account.profile, "", lambda: False)
        blocked.todos = []
        monkeypatch.setenv("JARVIS_DISABLE_SITE_RELEASES", "1")
        assert "no change" in relay.finish(blocked, account.profile, "", lambda: False)
        assert not blocked.site
        assert relay.inventory(account.profile) == rows
        assert owner.post("/api/sites/update", json={"action": "release", **target}).is_error
        assert owner.get(row["url"]).text == "ok"


def test_frozen_site_keeps_inventory_if_the_account_storage_limit_is_reached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SiteStore(tmp_path / "sites.sqlite3")
    old = store.create(
        profile="user", title="Demo", rel="dist", files={"index.html": b"a"}, visibility="private"
    )
    monkeypatch.setattr("jarvis_host.webchat.site_store.MAX_STORAGE", 2)
    with pytest.raises(SiteError, match="storage is full"):
        store.update(old.site_id, files={"index.html": b"new"})
    with pytest.raises(SiteError, match="nonempty"):
        store.update(old.site_id, files={"index.html": b""})
    assert store.asset(old, "index.html") == b"a"
    assert store.list_for("user") == (old,)


def _expire_site(db_path: Path, site_id: str) -> None:
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            "UPDATE site SET expires = ? WHERE site_id = ?",
            (time.time() - 60, site_id),
        )


def test_site_expiration_defaults_limits_and_resume_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sites serve 12h by default (max 72h), 404 once expired, and resume via API."""
    with _running(tmp_path) as srv, srv.page(srv.owner_cookie) as owner, srv.page() as guest:
        account = srv.store.session(srv.owner_cookie)
        assert account
        folder = srv.workspaces.mount(account.profile) / "report-site"
        folder.mkdir()
        (folder / "index.html").write_text("<h1>Report</h1>", encoding="utf-8")
        for bad in (0, -2, 72.5, 168, True, "12"):
            assert (
                owner.post(
                    "/api/sites/create", json={"path": "report-site", "ttl_hours": bad}
                ).status_code
                == 400
            )
        row = owner.post(
            "/api/sites/create", json={"path": "report-site", "title": "Report"}
        ).json()["site"]
        assert row["live"] is True
        assert row["expired"] is False
        assert 11.9 * 3600 <= row["expires_at"] - row["created_at"] <= 12.1 * 3600
        assert owner.get(row["url"]).status_code == 200
        assert guest.get(row["url"]).status_code == 404

        _expire_site(srv.site.site_store().db_path, row["id"])
        listed = owner.get("/api/sites").json()["sites"][0]
        assert listed["expired"] is True
        assert listed["live"] is False
        assert owner.get(row["url"]).status_code == 404
        assert guest.get(row["url"]).status_code == 404
        assert (folder / "index.html").read_text(encoding="utf-8") == "<h1>Report</h1>"

        pub_expired = owner.post(
            "/api/sites/update",
            json={"id": row["id"], "revision": listed["revision"], "visibility": "public"},
        )
        assert pub_expired.status_code == 400
        assert "online again" in pub_expired.json()["error"]

        monkeypatch.setenv("JARVIS_DISABLE_SITE_RELEASES", "1")
        assert (
            owner.post(
                "/api/sites/update",
                json={"id": row["id"], "revision": listed["revision"], "action": "resume"},
            ).status_code
            == 400
        )
        monkeypatch.delenv("JARVIS_DISABLE_SITE_RELEASES")
        assert (
            owner.post(
                "/api/sites/update",
                json={
                    "id": row["id"],
                    "revision": listed["revision"],
                    "action": "resume",
                    "ttl_hours": 96,
                },
            ).status_code
            == 400
        )

        before_resume = time.time()
        live = owner.post(
            "/api/sites/update",
            json={
                "id": row["id"],
                "revision": listed["revision"],
                "action": "resume",
                "ttl_hours": 72,
            },
        ).json()["site"]
        assert live["live"] is True
        assert live["expired"] is False
        assert 71.9 * 3600 <= live["expires_at"] - before_resume <= 72.1 * 3600
        assert owner.get(row["url"]).text == "<h1>Report</h1>"


def test_site_resume_via_chat_relay(tmp_path: Path) -> None:
    """Jarvis can resume an expired hosted site through the chat relay with custom duration."""
    with _running(tmp_path) as srv, srv.page(srv.owner_cookie) as owner:
        account = srv.store.session(srv.owner_cookie)
        assert account
        folder = srv.workspaces.mount(account.profile) / "plan-site"
        folder.mkdir()
        (folder / "index.html").write_text("<h1>Plan</h1>", encoding="utf-8")
        row = owner.post("/api/sites/create", json={"path": "plan-site", "title": "Plan"}).json()[
            "site"
        ]
        _expire_site(srv.site.site_store().db_path, row["id"])
        assert owner.get(row["url"]).status_code == 404
        relay = srv.site.chat.hosting
        assert relay
        turn = WebTurn(run_id="resume-via-chat")
        turn.sites = relay.inventory(account.profile, turn)
        assert turn.sites[0]["expired"] is True
        turn.site_change = {
            "action": "resume",
            "id": row["id"],
            "revision": turn.sites[0]["revision"],
            "ttl_hours": 24,
        }
        receipt = relay.finish(turn, account.profile, "Resumed.", lambda: False)
        assert srv.origin + row["url"] in receipt
        assert owner.get(row["url"]).text == "<h1>Plan</h1>"
        refreshed = owner.get("/api/sites").json()["sites"][0]
        assert refreshed["live"] is True
        assert refreshed["expired"] is False
        assert 23.8 * 3600 <= refreshed["expires_at"] - time.time() <= 24.1 * 3600


def test_new_content_keeps_the_time_a_site_stays_online(tmp_path: Path) -> None:
    """An update or a restore keeps the chosen time, and puts an expired site online again."""
    with _running(tmp_path) as srv, srv.page(srv.owner_cookie) as owner:
        account = srv.store.session(srv.owner_cookie)
        assert account
        folder = srv.workspaces.mount(account.profile) / "kept-site"
        folder.mkdir()
        (folder / "index.html").write_text("<h1>One</h1>", encoding="utf-8")
        row = owner.post("/api/sites/create", json={"path": "kept-site", "ttl_hours": 72}).json()[
            "site"
        ]

        def change(revision: int, action: str) -> dict[str, object]:
            reply = owner.post(
                "/api/sites/update",
                json={"id": row["id"], "revision": revision, "action": action},
            )
            assert reply.status_code == 200, reply.text
            return reply.json()["site"]

        (folder / "index.html").write_text("<h1>Two</h1>", encoding="utf-8")
        updated = change(row["revision"], "release")
        assert owner.get(row["url"]).text == "<h1>Two</h1>"
        assert updated["expires_at"] == row["expires_at"]
        restored = change(cast("int", updated["revision"]), "rollback")
        assert owner.get(row["url"]).text == "<h1>One</h1>"
        assert restored["expires_at"] == row["expires_at"]

        _expire_site(srv.site.site_store().db_path, row["id"])
        listed = owner.get("/api/sites").json()["sites"][0]
        assert listed["expired"] is True
        again = change(listed["revision"], "release")
        assert again["expired"] is False
        left = cast("float", again["expires_at"]) - time.time()
        assert 11.9 * 3600 <= left <= 12.1 * 3600

        # A site hosted before sites expired has no time stored: new content gives it one.
        db_path = srv.site.site_store().db_path
        with closing(sqlite3.connect(db_path)) as conn, conn:
            conn.execute("UPDATE site SET expires = 0 WHERE site_id = ?", (row["id"],))
        timed = change(cast("int", again["revision"]), "release")
        left = cast("float", timed["expires_at"]) - time.time()
        assert 11.9 * 3600 <= left <= 12.1 * 3600


def test_site_store_migrates_legacy_db_without_expires_column(tmp_path: Path) -> None:
    """An existing sites.sqlite3 without an `expires` column upgrades cleanly on open."""
    db_path = tmp_path / "legacy-sites.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE site ("
        "site_id TEXT PRIMARY KEY, profile TEXT NOT NULL, rel TEXT NOT NULL, "
        "title TEXT NOT NULL, visibility TEXT NOT NULL, created REAL NOT NULL, "
        "UNIQUE(profile, rel))"
    )
    conn.execute(
        "INSERT INTO site VALUES ('legacy_site_id_1234', 'p1', 'demo', 'Legacy', 'private', 100.0)"
    )
    conn.commit()
    conn.close()

    store = SiteStore(db_path)
    row = store.get("legacy_site_id_1234")
    assert row is not None
    assert not row.expires
    assert row.expired() is False
    created = store.create(
        profile="p1", rel="fresh", title="Fresh", visibility="private", ttl_hours=6
    )
    assert 5.9 * 3600 <= created.expires - created.created <= 6.1 * 3600


def test_artifact_templates_load_and_site_manage_serves_them() -> None:
    """Shipped report and plan templates are CSP-safe and offered via site_manage."""
    for kind in ARTIFACT_TEMPLATES:
        html = load_artifact_template(kind)
        assert html.lstrip().lower().startswith("<!doctype html>")
        assert len(html.encode("utf-8")) < MAX_ARTIFACT_BYTES
        assert "localStorage" not in html
        assert "sessionStorage" not in html
        assert "https://" not in html
        assert "http://" not in html
        assert "#0f1012" in html
        assert "#151619" in html
        assert "<nav" in html
        assert "aria-label" in html
    with pytest.raises(ValueError, match="Template must be"):
        load_artifact_template("unknown")

    tools = SiteTools(cast("Any", object()), [])
    op = tools.operation()
    assert "template" in op.parameters["properties"]["action"]["enum"]
    for kind in ARTIFACT_TEMPLATES:
        res = tools.run({"action": "template", "template": kind})
        assert res.ok
        assert res.text.lstrip().lower().startswith("<!doctype html>")
    with pytest.raises(OperationRefusedError, match="Choose template"):
        tools.run({"action": "template", "template": "bogus"})
