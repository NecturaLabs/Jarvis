"""Workspace artifacts web routes, sharing modes, and isolated view-only OAuth (ADR 0061)."""

from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, override

import httpx
from front_files import count_as_older
from front_server import Server
from web_accounts import Accounts, Identity, Use
from web_site import SESSION_COOKIE, TERMS_VERSION, Artifacts, DiscordAuth, GoogleAuth, Site

from jarvis import config_testers
from jarvis.config import ModelConfig
from jarvis.config_testers import TierLimits
from jarvis.model import StrataModel
from jarvis_host import enginelink
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.engine import EngineSandbox
from jarvis_host.webchat.sandbox import Sandbox
from jarvis_host.webchat.workspaces import Workspaces

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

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
class ArtifactServer:
    origin: str
    site: Site
    store: Accounts
    artifacts: Artifacts
    owner_cookie: str
    other_cookie: str

    def page(self, cookie: str = "") -> httpx.Client:
        headers: dict[str, str] = {"Origin": self.origin}
        if cookie:
            headers["Cookie"] = f"{SESSION_COOKIE}={cookie}"
        return httpx.Client(base_url=self.origin, trust_env=False, headers=headers)

    def workspace(self) -> Path:
        """Return the owner's folder."""
        user = self.store.session(self.owner_cookie)
        assert user is not None
        assert self.site.chat.sandbox is not None
        return self.site.chat.sandbox.workspaces.mount(user.profile)


@contextmanager
def _running(
    tmp_path: Path, *, limits: config_testers.TestersConfig | None = None
) -> Generator[ArtifactServer]:
    store = Accounts(tmp_path / "access.sqlite3")
    store.allow_discord("1000", permitted=True, owner=True)
    store.allow_discord("1301", permitted=True)
    owner_cookie = store.grant(OWNER) or ""
    other_cookie = store.grant(OTHER) or ""
    owner_user = store.session(owner_cookie)
    other_user = store.session(other_cookie)
    assert owner_user is not None
    assert other_user is not None

    workspaces = FakeWorkspaces(tmp_path / "workspaces")
    model = StrataModel(
        ModelConfig(base_url="http://127.0.0.1:9/v1"),
        "key",
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"data": []})),
    )
    active_limits = limits or SMALL_LIMITS
    usage = Use(tmp_path / "usage.sqlite3", active_limits, store.is_owner)
    artifacts = Artifacts(tmp_path / "artifacts.sqlite3")
    chat = ChatService(model, sandbox=EngineSandbox(Sandbox(workspaces), enginelink.BUILT))
    site = Site(
        "",
        tmp_path,
        chat,
        testers=active_limits,
        usage=usage,
    )
    site.terms().accept(owner_user.profile, TERMS_VERSION)
    site.terms().accept(other_user.profile, TERMS_VERSION)
    with Server(0, site) as srv:
        origin = f"http://127.0.0.1:{srv.server_address[1]}"
        srv.site = replace(
            site,
            origin=origin,
            auth=DiscordAuth("2000", "fixture", f"{origin}/auth/callback", store),
            google=GoogleAuth(
                "cid.apps.googleusercontent.com",
                "fixture",
                f"{origin}/auth/google/callback",
                store,
            ),
        )
        srv.start()
        try:
            yield ArtifactServer(
                origin=origin,
                site=srv.site,
                store=store,
                artifacts=artifacts,
                owner_cookie=owner_cookie,
                other_cookie=other_cookie,
            )
        finally:
            srv.shutdown()


def test_owner_crud_and_cross_profile_isolation(tmp_path: Path) -> None:
    with (
        _running(tmp_path) as srv,
        srv.page(srv.owner_cookie) as owner,
        srv.page(srv.other_cookie) as other,
    ):
        res = owner.post(
            "/api/artifacts/create",
            json={
                "title": "Launch Plan",
                "category": "plans",
                "kind": "markdown",
                "content": "# Launch\n- step 1",
            },
        )
        assert res.status_code == 200
        body = res.json()
        assert body["path"] == "artifacts/plans/launch-plan.md"
        assert body["kind"] == "markdown"
        assert body["share"]["mode"] == "private"
        artifact_id = body["share"]["id"]

        listed = owner.get("/api/artifacts").json()["artifacts"]
        assert [item["path"] for item in listed] == ["artifacts/plans/launch-plan.md"]
        assert other.get("/api/artifacts").json()["artifacts"] == []

        # Private artifact is invisible to other users and unauthenticated visitors.
        assert other.get(f"/a/{artifact_id}").status_code == 404
        assert other.get(f"/api/shared/artifact?id={artifact_id}").status_code == 404
        # Owner can view their own private artifact page directly.
        own_page = owner.get(f"/a/{artifact_id}")
        assert own_page.status_code == 200
        assert "Launch Plan" in own_page.text

        # Owner can read and save edits.
        opened = owner.get("/api/artifact", params={"path": body["path"]}).json()
        saved = owner.post(
            "/api/artifacts/save",
            json={
                "path": body["path"],
                "content": "# Launch v2\n- updated",
                "revision": opened["revision"],
            },
        )
        assert saved.status_code == 200
        assert "Launch v2" in saved.json()["content"]

        # A publication must refer to the version the person reviewed.
        sharing = {"path": body["path"], "mode": "public", "revision": opened["revision"]}
        assert owner.post("/api/artifacts/share", json=sharing).status_code == 409
        assert other.get(f"/api/shared/artifact?id={artifact_id}").status_code == 404
        sharing["revision"] = saved.json()["revision"]
        assert owner.post("/api/artifacts/share", json=sharing).status_code == 200

        # Reject invalid paths and payloads.
        assert owner.get("/api/artifact", params={"path": "../secret.txt"}).status_code == 404
        assert owner.post("/api/artifacts/create", json={"title": ""}).status_code == 400
        assert owner.post("/api/artifacts/save", json={"path": "notes/a.md"}).status_code == 400
        assert owner.post("/api/artifacts/delete", json={"path": "notes/a.md"}).status_code == 400

        # Owner deletes artifact and its share record disappears.
        deleted = owner.post("/api/artifacts/delete", json={"path": body["path"]})
        assert deleted.status_code == 200
        assert owner.get(f"/a/{artifact_id}").status_code == 404


def test_public_html_sandbox_and_code_viewer(tmp_path: Path) -> None:
    with _running(tmp_path) as srv, srv.page(srv.owner_cookie) as owner, srv.page() as anon:
        html_path = "artifacts/html/demo-page.html"
        page = srv.workspace() / html_path
        page.parent.mkdir(parents=True)
        page.write_text("<h1>Hello</h1><script>window.pwn=1</script>")
        share_res = owner.post(
            "/api/artifacts/share",
            json={"path": html_path, "mode": "public"},
        )
        assert share_res.status_code == 200
        count_as_older(srv.artifacts)
        share_url = share_res.json()["share"]["share_url"]
        artifact_id = share_res.json()["share"]["id"]

        page = anon.get(share_url)
        assert page.status_code == 200
        rights = "allow-scripts allow-popups allow-popups-to-escape-sandbox"
        assert f'class="artifact-frame" sandbox="{rights}" src="{share_url}/document"' in page.text
        assert "window.pwn=1" not in page.text
        document = anon.get(f"{share_url}/document", headers={"Sec-Fetch-Dest": "iframe"})
        assert document.text == "<h1>Hello</h1><script>window.pwn=1</script>"
        policy, scripts = document.headers["Content-Security-Policy"].split(", ")
        rules = policy.split("; ")
        assert [rule for rule in rules if "unsafe" in rule] == ["style-src 'unsafe-inline'"]
        assert scripts == "script-src 'unsafe-inline'"  # and the hashes of the first, both

        data = anon.get(f"/api/shared/artifact?id={artifact_id}")
        assert data.status_code == 200
        assert data.json()["read_only"] is True
        assert data.json()["kind"] == "html"

        code_res = owner.post(
            "/api/artifacts/create",
            json={
                "title": "Helper",
                "category": "code",
                "kind": "code",
                "language": "python",
                "content": "def f(x):\n    return x < 10\n",
            },
        )
        code_share = owner.post(
            "/api/artifacts/share",
            json={"path": code_res.json()["path"], "mode": "public"},
        ).json()["share"]
        code_page = anon.get(code_share["share_url"])
        assert code_page.status_code == 200
        assert 'class="artifact-code"' in code_page.text
        assert "return x &lt; 10" in code_page.text


def test_shared_artifact_enforces_owners_download_transfer_limit(tmp_path: Path) -> None:
    """Shared artifact views count against the artifact owner's hourly download limit."""
    tight = config_testers.TestersConfig(
        t1=TierLimits(five_hours=1000, week=5000),
        upload_bytes_per_hour=5000,
        download_bytes_per_hour=300,
    )
    with (
        _running(tmp_path, limits=tight) as srv,
        srv.page(srv.other_cookie) as tester,
        srv.page() as anon,
    ):
        created = tester.post(
            "/api/artifacts/create",
            json={
                "title": "Big Note",
                "category": "notes",
                "kind": "markdown",
                "content": "x" * 200,
            },
        ).json()
        share_url = tester.post(
            "/api/artifacts/share",
            json={"path": created["path"], "mode": "public"},
        ).json()["share"]["share_url"]

        assert anon.get(share_url).status_code == 200
        # Second 200-byte fetch pushes tester over 300 bytes/hour -> 429 with Retry-After.
        blocked = anon.get(share_url)
        assert blocked.status_code == 429
        assert "Retry-After" in blocked.headers


def test_old_link_never_serves_replacement_at_same_path(tmp_path: Path) -> None:
    with _running(tmp_path) as srv, srv.page(srv.owner_cookie) as owner, srv.page() as anon:
        body = {"title": "Plan", "category": "plans", "kind": "markdown", "content": "shared"}
        path = owner.post("/api/artifacts/create", json=body).json()["path"]
        share = owner.post("/api/artifacts/share", json={"path": path, "mode": "public"})
        link = share.json()["share"]["share_url"]
        assert anon.get(link).status_code == 200
        replaced = owner.post(
            "/api/artifacts/create", json={**body, "overwrite": True, "content": "private"}
        )
        assert replaced.status_code == 200
        assert anon.get(link).status_code == 404
        assert (
            anon.get("/api/shared/artifact", params={"id": share.json()["share"]["id"]}).status_code
            == 404
        )
        assert replaced.json()["share"]["mode"] == "private"


def test_sharing_requires_an_existing_artifact(tmp_path: Path) -> None:
    with _running(tmp_path) as srv, srv.page(srv.owner_cookie) as owner:
        path = "artifacts/plans/unknown.md"
        assert (
            owner.post("/api/artifacts/share", json={"path": path, "mode": "public"}).status_code
            == 404
        )
        for bad in ("wrong", [None], [{}], [{"provider": "discord", "target": "bad"}]):
            response = owner.post(
                "/api/artifacts/share", json={"path": path, "mode": "whitelist", "whitelist": bad}
            )
            assert response.status_code == 400


def test_workspace_changes_do_not_republish_content(tmp_path: Path) -> None:
    with _running(tmp_path) as srv, srv.page(srv.owner_cookie) as owner, srv.page() as anon:
        body = {"title": "Plan", "category": "plans", "kind": "markdown", "content": "shared"}
        path = owner.post("/api/artifacts/create", json=body).json()["path"]
        share = owner.post("/api/artifacts/share", json={"path": path, "mode": "public"}).json()[
            "share"
        ]
        assert anon.get(share["share_url"]).status_code == 200
        (srv.workspace() / path).write_bytes(b"other")
        assert anon.get(share["share_url"]).status_code == 404
        assert anon.get("/api/shared/artifact", params={"id": share["id"]}).status_code == 404


def test_artifacts_preview_and_edit_the_entire_shareable_text(tmp_path: Path) -> None:
    with _running(tmp_path) as srv, srv.page(srv.owner_cookie) as owner:
        text = "sample line\n" * 13000 + "last line"
        created = owner.post(
            "/api/artifacts/create",
            json={"title": "Long", "kind": "markdown", "category": "plans", "content": text},
        )
        assert created.status_code == 200
        path = created.json()["path"]
        opened = owner.get("/api/artifact", params={"path": path}).json()
        assert not opened["truncated"]
        assert opened["content"] == text
        saved = owner.post(
            "/api/artifacts/save",
            json={"path": path, "revision": opened["revision"], "content": text + "!"},
        )
        assert saved.status_code == 200
        assert saved.json()["content"] == text + "!"
        assert owner.get("/api/file", params={"path": path}).json()["truncated"]
