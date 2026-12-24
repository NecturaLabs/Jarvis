"""Hosted workspace sites: Sites CRUD, owner routes, and public serving."""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, cast, override

import httpx
from front_server import Server
from web_accounts import Accounts, Identity, Use
from web_site import SESSION_COOKIE, TERMS_VERSION, DiscordAuth, GoogleAuth, Site

from jarvis import config_testers
from jarvis.config import ModelConfig
from jarvis.config_testers import TierLimits
from jarvis.model import StrataModel
from jarvis_host import enginelink
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.engine import EngineSandbox
from jarvis_host.webchat.preview import persona_prompt
from jarvis_host.webchat.sandbox import Sandbox
from jarvis_host.webchat.store import Chats
from jarvis_host.webchat.workspaces import Workspaces

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    import pytest

OWNER = Identity("1000", "Owner", email="owner@example.com")
OTHER = Identity("1301", "Other", email="other@example.com")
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


@dataclass(frozen=True)
class SitesServer:
    """A running hosted site with its auth store and workspaces."""

    origin: str
    site: Site
    store: Accounts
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
    store = Accounts(tmp_path / "auth.sqlite3")
    usage = Use(tmp_path / "usage.sqlite3", SMALL_LIMITS, store.is_owner)
    chat = ChatService(model, sandbox=EngineSandbox(Sandbox(workspaces), enginelink.BUILT))
    site = Site(
        "",
        tmp_path,
        chat,
        testers=SMALL_LIMITS,
        usage=usage,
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
            auth=DiscordAuth("2000", "fixture", f"{origin}/auth/callback", store),
            google=GoogleAuth(
                "2001.apps.googleusercontent.com",
                "fixture",
                f"{origin}/auth/google/callback",
                store,
            ),
        )
        srv.start()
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
            wider = {"path": "demo-site", "title": "Demo", "visibility": "public"}
            answer = owner.post("/api/sites/create", json=wider)  # its audience stays as it is
            assert (answer.status_code, "private" in answer.json()["error"]) == (409, True)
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


def test_inventory_never_publishes_an_unreleased_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    monkeypatch.setenv("JARVIS_DISABLE_SITE_RELEASES", "1")
    with (
        _running(tmp_path) as srv,
        srv.page(srv.owner_cookie) as owner,
        srv.page() as guest,
    ):
        user = srv.store.session(srv.owner_cookie)
        assert user
        folder = srv.workspaces.mount(user.profile) / "old"
        folder.mkdir()
        index = folder / "index.html"
        index.write_text("original")
        old = srv.site.site_store().create(
            profile=user.profile, rel="old", title="Demo", visibility="public"
        )
        assert not owner.get("/api/sites").json()["sites"][0]["live"]
        index.write_text("draft")
        url = f"/sites/{old.site_id}/"
        assert guest.get(url).status_code == 404
        assert guest.get(url.rstrip("/"), follow_redirects=False).status_code == 404
        assert srv.site.site_store().get(old.site_id) == old
        assert index.read_text() == "draft"


def test_restored_chat_only_shows_structured_server_receipts(tmp_path: Path) -> None:

    with _running(tmp_path) as srv, srv.page(srv.owner_cookie) as owner:
        user = srv.store.session(srv.owner_cookie)
        assert user
        chats = Chats(tmp_path / "profiles" / user.profile / "chat.sqlite3")
        key = "a" * 32
        chats.add(
            key,
            "Example",
            "Build",
            "[Open site](https://example.com/sites/fiction/) · public · revision 1",
            1,
        )
        with closing(sqlite3.connect(chats.file)) as db, db:
            db.execute("INSERT INTO chat_mode VALUES (?, 'coding')", (key,))  # an earlier version's
        asked = {"chat": key}
        assert "mode" not in owner.get("/api/chat", params=asked).json()
        link: dict[str, object] = {
            "url": "/sites/abcdefghijklmnop/",
            "visibility": "private",
            "revision": 1,
        }
        chats.add(key, "Example", "Build", "Done", 2, site=link)
        messages = owner.get("/api/chat", params=asked).json()["messages"]
        assert "site" not in messages[1]
        assert messages[3]["site"] == link


def test_unreleased_site_needs_an_explicit_update_even_after_mount_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with (
        _running(tmp_path) as srv,
        srv.page(srv.owner_cookie) as owner,
        srv.page() as guest,
    ):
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
            assert not owner.get("/api/sites").json()["sites"][0]["live"]
        url = f"/sites/{row.site_id}/"
        assert guest.get(url).status_code == 404
        assert srv.site.site_store().get(row.site_id) == row
        released = {"id": row.site_id, "action": "release", "revision": 0}
        assert owner.post("/api/sites/update", json=released).status_code == 200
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


def test_unavailable_legacy_build_cannot_publish_a_later_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JARVIS_DISABLE_SITE_RELEASES", "1")
    with (
        _running(tmp_path) as srv,
        srv.page(srv.owner_cookie) as owner,
        srv.page() as guest,
    ):
        user = srv.store.session(srv.owner_cookie)
        assert user
        folder = srv.workspaces.mount(user.profile) / "old"
        folder.mkdir()
        old = srv.site.site_store().create(
            profile=user.profile, rel="old", title="Old", visibility="public"
        )
        assert not owner.get("/api/sites").json()["sites"][0]["live"]
        (folder / "index.html").write_text("private draft")
        assert guest.get(f"/sites/{old.site_id}/").status_code == 404


def test_tool_free_preview_does_not_include_tool_instructions(tmp_path: Path) -> None:
    prompt = persona_prompt(tmp_path)
    assert "[[" not in prompt
    assert "{artifact_rule}" not in prompt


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
        # A server reads it as it starts.
        with _running(tmp_path) as off, off.page(off.owner_cookie) as held:
            refused = held.post(
                "/api/sites/update",
                json={"id": row["id"], "revision": listed["revision"], "action": "resume"},
            )
            assert refused.status_code == 400
            assert refused.json()["error"] == "New releases are disabled."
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


def test_sites_kept_before_they_ended_are_still_there(tmp_path: Path) -> None:
    """The file of a version that had no `expires` is brought up to date when it is opened."""
    identity = Accounts(tmp_path / "auth.sqlite3")
    identity.allow_discord("1000", permitted=True, owner=True)
    user = identity.session(identity.grant(OWNER) or "")
    assert user
    with closing(sqlite3.connect(tmp_path / "sites.sqlite3")) as db, db:
        db.execute(
            "CREATE TABLE site (site_id TEXT PRIMARY KEY, profile TEXT NOT NULL, rel TEXT NOT NULL,"
            " title TEXT NOT NULL, visibility TEXT NOT NULL, created REAL NOT NULL,"
            " UNIQUE(profile, rel))"
        )
        kept = ("legacy_site_id_1234", user.profile, "demo", "Legacy", "private", 100.0)
        db.execute("INSERT INTO site VALUES (?, ?, ?, ?, ?, ?)", kept)
    with _running(tmp_path) as srv, srv.page(srv.owner_cookie) as owner:
        for name in ("demo", "fresh"):
            folder = srv.workspaces.mount(user.profile) / name
            folder.mkdir()
            (folder / "index.html").write_text("Hello")
        (old,) = owner.get("/api/sites").json()["sites"]
        assert (old["id"], old["title"], old["expired"]) == (kept[0], "Legacy", False)
        created = owner.post("/api/sites/create", json={"path": "fresh", "ttl_hours": 6}).json()
        lasts = created["site"]["expires_at"] - created["site"]["created_at"]
        assert 5.9 * 3600 <= lasts <= 6.1 * 3600
