"""CLI workspace CRUD routes and hourly transfer limits (ADR 0061)."""

import base64
import hashlib
import io
import json
import os
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, override

import httpx
import pytest
from front_server import Server
from gateway_client import Computer
from web_accounts import Accounts, Identity, Use
from web_site import (
    SESSION_COOKIE,
    TERMS_VERSION,
    DiscordAuth,
    GoogleAuth,
    Site,
)

from jarvis import config_testers
from jarvis.config import ModelConfig
from jarvis.config_testers import TierLimits
from jarvis.model import ModelStatus, StrataModel
from jarvis_host import enginelink
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.engine import EngineSandbox
from jarvis_host.webchat.sandbox import Sandbox
from jarvis_host.webchat.turn_front import FrontTurn
from jarvis_host.webchat.workspaces import (
    Workspaces,
    meter_written,
)

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

OWNER = Identity("1000", "Owner", email="owner@example.com")
TESTER_A = Identity("1301", "Tester A", email="a@example.com")
TESTER_B = Identity("1302", "Tester B", email="b@example.com")
SMALL_LIMITS = config_testers.TestersConfig(
    t1=TierLimits(five_hours=1000, week=5000),
    upload_bytes_per_hour=500,
    download_bytes_per_hour=600,
)


class FakeWorkspaces(Workspaces):
    """In-directory workspaces for hermetic tests (no FUSE or ext4 image needed)."""

    def __init__(self, root: Path) -> None:
        super().__init__(root, root / "fuse")
        self.reported_used: dict[str, int] = {}

    @override
    def mount(self, profile: str) -> Path:
        folder = self.root / profile / "workspace"
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    @override
    def used(self, profile: str) -> int | None:
        return self.reported_used.get(profile, 0)


@dataclass(frozen=True)
class WorkspaceServer:
    origin: str
    site: Site
    store: Accounts
    workspaces: FakeWorkspaces
    owner_profile: str
    owner_token: str
    owner_cookie: str
    tester_a_profile: str
    tester_a_token: str
    tester_a_cookie: str
    tester_b_profile: str
    tester_b_token: str

    def cli(self, token: str) -> httpx.Client:
        return Computer(self.origin, token).http()

    def page(self, cookie: str) -> httpx.Client:
        return httpx.Client(
            base_url=self.origin,
            trust_env=False,
            headers={"Cookie": f"{SESSION_COOKIE}={cookie}", "Origin": self.origin},
        )


def _seed_accounts(store: Accounts) -> tuple[list[Identity], list[str]]:
    store.allow_discord("1000", permitted=True, owner=True)
    store.allow_discord("1301", permitted=True)
    store.allow_discord("1302", permitted=True)
    cookies = [store.grant(person) or "" for person in (OWNER, TESTER_A, TESTER_B)]
    users: list[Identity] = []
    for cookie in cookies:
        user = store.session(cookie)
        assert user is not None
        users.append(user)
    return users, cookies


@contextmanager
def _running(tmp_path: Path) -> Generator[WorkspaceServer]:
    store = Accounts(tmp_path / "access.sqlite3")
    (owner, tester_a, tester_b), cookies = _seed_accounts(store)
    workspaces = FakeWorkspaces(tmp_path / "workspaces")
    model = StrataModel(ModelConfig(base_url="http://127.0.0.1:9/v1"), "key")
    usage = Use(tmp_path / "usage.sqlite3", SMALL_LIMITS, store.is_owner)
    chat = ChatService(model, sandbox=EngineSandbox(Sandbox(workspaces), enginelink.BUILT))
    site = Site("", tmp_path, chat, testers=SMALL_LIMITS, usage=usage)
    for person in (owner, tester_a, tester_b):
        site.terms().accept(person.profile, TERMS_VERSION)
    tokens = [site.computers().sign_in(p.profile).access for p in (owner, tester_a, tester_b)]
    with Server(0, site) as srv:
        origin = f"http://127.0.0.1:{srv.server_address[1]}"
        srv.site = replace(
            site,
            origin=origin,
            auth=DiscordAuth("2000", "fixture", f"{origin}/auth/callback", store),
            google=GoogleAuth(
                "fixture.apps.googleusercontent.com",
                "fixture",
                f"{origin}{GoogleAuth.callback}",
                store,
            ),
        )
        srv.start()
        try:
            yield WorkspaceServer(
                origin=origin,
                site=srv.site,
                store=store,
                workspaces=workspaces,
                owner_profile=owner.profile,
                owner_token=tokens[0],
                owner_cookie=cookies[0],
                tester_a_profile=tester_a.profile,
                tester_a_token=tokens[1],
                tester_a_cookie=cookies[1],
                tester_b_profile=tester_b.profile,
                tester_b_token=tokens[2],
            )
        finally:
            srv.shutdown()


@pytest.fixture
def ws_server(tmp_path: Path) -> Generator[WorkspaceServer]:
    with _running(tmp_path) as running:
        yield running


def test_cli_workspace_requires_bearer_and_isolates_accounts(ws_server: WorkspaceServer) -> None:
    # Cookie-only request to gateway workspace route is refused with 401
    with ws_server.page(ws_server.tester_a_cookie) as page:
        denied = page.get("/gateway/v1/workspace/files")
        assert denied.status_code == 401
        assert "Bearer" in denied.headers.get("WWW-Authenticate", "")

    # Tester A creates a file in their own workspace
    with ws_server.cli(ws_server.tester_a_token) as cli_a:
        created = cli_a.post(
            "/gateway/v1/workspace/create",
            json={"path": "docs/hello.txt", "content": "hello from A"},
        )
        assert created.status_code == 200
        body = created.json()
        assert body["path"] == "docs/hello.txt"

        # Tester A can list, read, update, rename, download, and delete
        listed = cli_a.get("/gateway/v1/workspace/files", params={"path": "docs"})
        assert listed.status_code == 200
        assert [e["name"] for e in listed.json()["entries"]] == ["hello.txt"]

        preview = cli_a.get("/gateway/v1/workspace/file", params={"path": "docs/hello.txt"})
        assert preview.status_code == 200
        assert preview.json()["content"] == "hello from A"
        rev = preview.json()["revision"]

        updated = cli_a.post(
            "/gateway/v1/workspace/update",
            json={"path": "docs/hello.txt", "content": "updated A", "revision": rev},
        )
        assert updated.status_code == 200
        rev2 = updated.json()["revision"]

        renamed = cli_a.post(
            "/gateway/v1/workspace/rename",
            json={"path": "docs/hello.txt", "name": "renamed.txt", "revision": rev2},
        )
        assert renamed.status_code == 200
        assert renamed.json()["path"] == "docs/renamed.txt"

        dl = cli_a.get("/gateway/v1/workspace/download", params={"path": "docs/renamed.txt"})
        assert dl.status_code == 200
        assert dl.content == b"updated A"

        # Binary base64 create
        raw = b"\x00\x01\x02binary"
        b64_res = cli_a.post(
            "/gateway/v1/workspace/create",
            json={
                "path": "bin/data.bin",
                "content": base64.b64encode(raw).decode(),
                "encoding": "base64",
            },
        )
        assert b64_res.status_code == 200
        assert (
            cli_a.get("/gateway/v1/workspace/download", params={"path": "bin/data.bin"}).content
            == raw
        )

    # Tester B cannot see Tester A's files
    with ws_server.cli(ws_server.tester_b_token) as cli_b:
        assert cli_b.get("/gateway/v1/workspace/files").json()["entries"] == []
        assert (
            cli_b.get("/gateway/v1/workspace/file", params={"path": "docs/renamed.txt"}).status_code
            == 404
        )
        assert (
            cli_b.post(
                "/gateway/v1/workspace/delete", json={"path": "docs/renamed.txt"}
            ).status_code
            == 404
        )

    # Tester A deletes their file
    with ws_server.cli(ws_server.tester_a_token) as cli_a:
        deleted = cli_a.post("/gateway/v1/workspace/delete", json={"path": "docs/renamed.txt"})
        assert deleted.status_code == 200
        assert deleted.json() == {"deleted": "docs/renamed.txt"}


def _seed_unlinked_workspace(
    ws_server: WorkspaceServer, path: str
) -> tuple[Identity, str, str, str]:
    google = Identity("google:fixture-workspace", "Linked A", email="linked-a@example.com")
    ws_server.store.allow(google.email, permitted=True)
    old_cookie = ws_server.store.grant(google)
    assert old_cookie is not None
    old_identity = ws_server.store.session(old_cookie)
    assert old_identity is not None
    assert old_identity.profile != ws_server.tester_a_profile
    ws_server.site.terms().accept(old_identity.profile, TERMS_VERSION)
    old_token = ws_server.site.computers().sign_in(old_identity.profile).access

    with ws_server.page(old_cookie) as old_page:
        assert (
            old_page.post(
                "/api/files/create", json={"version": 2, "path": path, "content": "separate"}
            ).status_code
            == 200
        )
    return google, old_identity.profile, old_cookie, old_token


def test_browser_chat_files_and_gateway_share_the_linked_accounts_workspace(
    ws_server: WorkspaceServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = "shared.txt"
    renamed = "renamed.txt"
    worker_profiles: list[str] = []

    def reply(
        answers: EngineSandbox | FrontTurn, profile: Path, *_args: object, **_kwargs: object
    ) -> str:
        # Stand in for the isolated worker at its boundary, without a model or FUSE. With the Rust
        # program in front, that one runs the worker.
        worker_profiles.append(profile.name)
        folder = (answers.sandbox if isinstance(answers, FrontTurn) else answers).workspaces.mount(
            profile.name
        )
        if (folder / path).exists():
            assert (folder / path).read_text() == "from Files"
            (folder / path).write_text("from worker")
        else:
            assert (folder / renamed).read_text() == "from worker"
        return "Workspace checked."

    monkeypatch.setattr(EngineSandbox, "reply", reply)
    monkeypatch.setattr(FrontTurn, "reply", reply)
    monkeypatch.setattr(
        StrataModel, "probe", lambda _model: ModelStatus(reachable=True, latency_ms=0)
    )
    monkeypatch.setattr(StrataModel, "chat", lambda *_args, **_kwargs: {"content": "Fixture chat"})
    google, old_profile, old_cookie, old_token = _seed_unlinked_workspace(ws_server, path)

    with ws_server.page(ws_server.tester_a_cookie) as page:
        assert (
            page.post(
                "/api/files/create", json={"version": 2, "path": path, "content": "from Files"}
            ).status_code
            == 200
        )
        reply_stream = page.post("/api/send", json={"message": "Check file", "request": "a" * 32})
        assert reply_stream.status_code == 200
        assert any(
            json.loads(line).get("type") == "done" for line in reply_stream.text.splitlines()
        )
        browser_file = page.get("/api/file", params={"path": path})
        assert browser_file.json()["content"] == "from worker"

    with ws_server.cli(ws_server.tester_a_token) as cli:
        device_file = cli.get("/gateway/v1/workspace/file", params={"path": path})
        assert device_file.json()["revision"] == browser_file.json()["revision"]
        moved = cli.post(
            "/gateway/v1/workspace/rename",
            json={"path": path, "name": renamed, "revision": device_file.json()["revision"]},
        )
        assert moved.json()["path"] == renamed

    # Link the synthetic identity; the OAuth callback has its own tests.
    key = hashlib.sha256(ws_server.tester_a_cookie.encode()).hexdigest()
    assert ws_server.store.link(key, google)
    linked_cookie = ws_server.store.grant(google)
    assert linked_cookie is not None
    with ws_server.page(linked_cookie) as linked:
        assert linked.get("/api/file", params={"path": path}).status_code == 404
        assert linked.get("/api/file", params={"path": renamed}).json()["content"] == "from worker"
        # No chat ID starts a fresh chat but must not change the profile or its workspace.
        reply_stream = linked.post(
            "/api/send", json={"message": "Check renamed file", "request": "b" * 32}
        )
        assert reply_stream.status_code == 200
        assert any(
            json.loads(line).get("type") == "done" for line in reply_stream.text.splitlines()
        )
    assert worker_profiles == [ws_server.tester_a_profile] * 2

    with ws_server.page(old_cookie) as old_page:
        assert old_page.get("/api/files").status_code == 401
    with ws_server.cli(old_token) as old_cli:
        denied = old_cli.get("/gateway/v1/workspace/files")
        assert denied.status_code == 401
        assert denied.json()["error"]["type"] == "invalid_token"
    with ws_server.cli(ws_server.tester_b_token) as other_cli:
        assert (
            other_cli.get("/gateway/v1/workspace/file", params={"path": renamed}).status_code == 404
        )

    old_folder = ws_server.workspaces.mount(old_profile)
    assert (old_folder / path).read_text() == "separate"
    assert not (old_folder / renamed).exists()


def test_cli_workspace_checks_standing(ws_server: WorkspaceServer) -> None:
    ws_server.site.usage_store().pause(ws_server.tester_a_profile, paused=True, actor="owner")
    with ws_server.cli(ws_server.tester_a_token) as cli_a:
        res = cli_a.get("/gateway/v1/workspace/files")
        assert res.status_code == 403
        assert res.json()["error"]["type"] == "paused"
    ws_server.site.usage_store().pause(ws_server.tester_a_profile, paused=False, actor="owner")
    ws_server.store.allow_discord("1301", permitted=False)
    with ws_server.cli(ws_server.tester_a_token) as cli_a:
        res = cli_a.post("/gateway/v1/workspace/create", json={"path": "a.txt", "content": "x"})
        assert res.status_code == 401


def test_hourly_transfer_limits_enforced_and_t0_unlimited(ws_server: WorkspaceServer) -> None:
    # Tester A has 500 B/hour upload and 600 B/hour download
    with ws_server.cli(ws_server.tester_a_token) as cli_a:
        ok = cli_a.post(
            "/gateway/v1/workspace/create", json={"path": "a.txt", "content": "x" * 400}
        )
        assert ok.status_code == 200
        over = cli_a.post(
            "/gateway/v1/workspace/create", json={"path": "b.txt", "content": "y" * 200}
        )
        assert over.status_code == 429
        assert "Retry-After" in over.headers
        assert over.json()["limit"] == "upload"

        # Download limit: 400 B ok, second 400 B -> 429
        dl1 = cli_a.get("/gateway/v1/workspace/download", params={"path": "a.txt"})
        assert dl1.status_code == 200
        dl2 = cli_a.get("/gateway/v1/workspace/download", params={"path": "a.txt"})
        assert dl2.status_code == 429
        assert dl2.json()["limit"] == "download"

    # Usage endpoint exposes upload and download bars
    with ws_server.page(ws_server.tester_a_cookie) as page:
        usage = page.get("/api/usage").json()["usage"]
        assert usage["upload"]["used"] == 400
        assert usage["upload"]["limit"] == 500
        assert usage["download"]["used"] == 400
        assert usage["download"]["limit"] == 600

    # Owner (T0) is unlimited for both upload and download
    with ws_server.cli(ws_server.owner_token) as cli_owner:
        big = "z" * 2000
        assert (
            cli_owner.post(
                "/gateway/v1/workspace/create", json={"path": "big.txt", "content": big}
            ).status_code
            == 200
        )
        assert (
            cli_owner.get("/gateway/v1/workspace/download", params={"path": "big.txt"}).status_code
            == 200
        )
        used = ws_server.site.usage_store()
        moved = [used.transferred(ws_server.owner_profile, way) for way in ("upload", "download")]
        assert moved == [2000, 2000]


def test_a_request_is_told_by_how_much_its_workspace_grew(tmp_path: Path) -> None:
    workspaces = FakeWorkspaces(tmp_path)
    workspaces.reported_used["one"] = 100
    grew: list[int] = []
    with meter_written(workspaces, "one", grew.append):
        workspaces.reported_used["one"] = 350
    with meter_written(workspaces, "one", grew.append):
        workspaces.reported_used["one"] = 200  # what goes is no upload
    assert sum(grew) == 250


def test_bad_cli_workspace_json_returns_400(ws_server: WorkspaceServer) -> None:
    with ws_server.cli(ws_server.tester_a_token) as cli_a:
        bad = cli_a.post(
            "/gateway/v1/workspace/create",
            content=b"not-json",
            headers={"Content-Type": "application/json"},
        )
        assert bad.status_code == 400
        arr = cli_a.post(
            "/gateway/v1/workspace/create",
            content=json.dumps([1, 2, 3]).encode(),
            headers={"Content-Type": "application/json"},
        )
        assert arr.status_code == 400


def test_a_computer_writes_reads_renames_and_deletes_a_file(ws_server: WorkspaceServer) -> None:
    base = "/gateway/v1/workspace/"
    with ws_server.cli(ws_server.tester_a_token) as cli:
        asked = {"path": "first.txt", "content": "first", "overwrite": False}
        written = cli.post(base + "create", json=asked)
        assert written.status_code == 200
        assert (written.json()["path"], written.json()["size"]) == ("first.txt", len("first"))
        read = cli.get(base + "file", params={"path": "first.txt"}).json()
        assert read["content"] == "first"
        assert read["conditional_delete"] is True
        (entry,) = cli.get(base + "files").json()["entries"]
        assert (entry["path"], entry["kind"], entry["size"]) == ("first.txt", "file", 5)
        renamed = cli.post(
            base + "rename",
            json={"path": "first.txt", "name": "next.txt", "revision": read["revision"]},
        )
        assert renamed.json()["path"] == "next.txt"
        moved = cli.get(base + "file", params={"path": "next.txt"}).json()
        assert moved["content"] == "first"
        gone = {"path": "next.txt", "revision": moved["revision"]}
        assert cli.post(base + "delete-if-current", json=gone).json() == {"deleted": "next.txt"}
        assert cli.get(base + "file", params={"path": "next.txt"}).status_code == 404


def test_internal_folders_cannot_be_requested_directly(ws_server: WorkspaceServer) -> None:
    root = ws_server.workspaces.mount(ws_server.tester_a_profile)
    with ws_server.cli(ws_server.tester_a_token) as client:
        for folder in (".tmp", "lost+found"):
            (root / folder).mkdir()
            (root / folder / "example.txt").write_bytes(b"private")
            for route in ("files", "file", "download"):
                path = folder if route == "files" else f"{folder}/example.txt"
                reply = client.get(f"/gateway/v1/workspace/{route}", params={"path": path})
                assert reply.status_code == 404
                assert b"private" not in reply.content


def test_a_download_is_held_to_what_is_left_of_the_hour_before_it_starts(
    ws_server: WorkspaceServer,
) -> None:
    root = ws_server.workspaces.mount(ws_server.tester_a_profile)
    (root / "notes.txt").write_bytes(b"x" * 200)
    usage = ws_server.site.usage_store()
    limit = usage.limits.download_bytes_per_hour
    usage.record_transfer(ws_server.tester_a_profile, "download", limit - 500)

    def used() -> int:
        return usage.transferred(ws_server.tester_a_profile, "download")

    before = used()
    route = "/api/download"  # only the page gets a folder as a zip
    with ws_server.page(ws_server.tester_a_cookie) as client:
        ask = {"format": "zip", "check": "1"}
        size = 200 + 2 * len("notes.txt") + 150  # the archive's own bytes count too
        assert client.get(route, params=ask).json() == {"files": 1, "bytes": size}
        assert used() == before
        assert client.get(route, params={"format": "zip"}).status_code == 200
        assert used() == before + size
        for params in (ask, {"format": "zip"}):
            refused = client.get(route, params=params)
            assert refused.status_code == 429
            assert "hourly download limit" in refused.json()["error"]


@pytest.mark.parametrize("rel", ["../work-other/file", "sub/../../work-other/file", "sub/../file"])
def test_workspace_rejects_traversal_before_normalizing(
    ws_server: WorkspaceServer, rel: str
) -> None:
    root = ws_server.workspaces.mount(ws_server.owner_profile)
    (root / "sub").mkdir()
    other = root.parent / "work-other"
    other.mkdir()
    (other / "file").write_bytes(b"other")
    (root / "file").write_bytes(b"own")
    base = "/gateway/v1/workspace/"
    with ws_server.cli(ws_server.owner_token) as cli:
        for path in (rel, str(other / "file")):
            for look in ("files", "file", "download"):
                assert cli.get(base + look, params={"path": path}).status_code == 404
            body = {"path": path, "content": "bad", "overwrite": True}
            assert cli.post(base + "create", json=body).status_code == 400
    assert (other / "file").read_bytes() == b"other"
    assert (root / "file").read_bytes() == b"own"


def test_a_zip_holds_what_any_computer_can_unpack(ws_server: WorkspaceServer) -> None:
    root = ws_server.workspaces.mount(ws_server.owner_profile)
    (root / "notes.txt").write_bytes(b"ok")
    (root / r"..\outside.txt").write_bytes(b"bad")
    (root / "C:folder").mkdir()
    (root / "C:folder" / "file").write_bytes(b"bad")
    (root / os.fsdecode(b"old\xff.txt")).write_bytes(b"from an old archive")
    for name, changed in (("old.txt", -1_000_000_000), ("new.txt", 6_000_000_000)):
        (root / name).write_text(name)
        os.utime(root / name, (changed, changed))
    empty = {f"{number:0100}.txt" for number in range(50)}
    for name in empty:
        (root / name).touch()
    zipped = {"format": "zip"}
    with ws_server.cli(ws_server.owner_token) as computer:
        assert computer.get("/gateway/v1/workspace/download", params=zipped).status_code == 400
    route = "/api/download"
    with ws_server.page(ws_server.owner_cookie) as client:
        size = client.get(route, params={**zipped, "check": "1"}).json()["bytes"]
        data = client.get(route, params=zipped).content
    assert size >= len(data)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        years = {entry.filename: entry.date_time[0] for entry in archive.infolist()}
    assert set(years) == {"notes.txt", "old.txt", "new.txt"} | empty
    assert (years["old.txt"], years["new.txt"]) == (1980, 2107)


def test_a_file_keeps_who_may_read_it_when_it_is_changed(ws_server: WorkspaceServer) -> None:
    path = ws_server.workspaces.mount(ws_server.owner_profile) / "text.txt"
    path.write_bytes(b"original")
    path.chmod(0o664)
    base, target = "/gateway/v1/workspace/", {"path": "text.txt"}
    with ws_server.cli(ws_server.owner_token) as cli:
        revision = cli.get(base + "file", params=target).json()["revision"]
        change = {**target, "content": "current", "revision": revision}
        assert cli.post(base + "update", json=change).status_code == 200
    assert path.read_bytes() == b"current"
    assert path.stat().st_mode & 0o777 == 0o664


def test_a_revision_never_deletes_a_folder(ws_server: WorkspaceServer) -> None:
    folder = ws_server.workspaces.mount(ws_server.owner_profile) / "directory"
    folder.mkdir()
    (folder / "keep").write_bytes(b"keep")
    with ws_server.cli(ws_server.owner_token) as cli:
        body = {"path": "directory", "revision": "0" * 64, "recursive": True}
        assert cli.post("/gateway/v1/workspace/delete", json=body).status_code == 400
    assert (folder / "keep").read_bytes() == b"keep"


def test_gateway_spotify_requires_a_device(ws_server: WorkspaceServer) -> None:
    with ws_server.cli("invalid") as client:
        assert client.get("/gateway/v1/spotify/status").status_code == 401
    with ws_server.cli(ws_server.tester_a_token) as client:
        assert client.get("/gateway/v1/spotify/status").json() == {
            "configured": False,
            "linked": False,
        }


def test_conditional_workspace_writes_are_scoped_and_never_fall_back(
    ws_server: WorkspaceServer,
) -> None:
    with ws_server.cli(ws_server.tester_a_token) as cli:
        base = "/gateway/v1/workspace/"
        target = {"path": "text.txt", "version": 2}
        first = cli.post(base + "create", json={**target, "content": "one"}).json()
        change = {**target, "content": " two\r\n"}
        assert cli.post(base + "update", json=change).status_code == 428
        updated = cli.post(base + "update", json={**change, "revision": first["revision"]})
        assert updated.status_code == 200
        assert cli.post(base + "create", json={**change, "overwrite": True}).status_code == 400
        for method in ("update", "delete"):
            stale = cli.post(base + method, json={**change, "revision": first["revision"]})
            assert stale.status_code == 409
            assert stale.json()["code"] == "stale_revision"
        assert cli.post(base + "delete", json=target).status_code == 428
        assert cli.get(base + "download", params={"path": "text.txt"}).content == b" two\r\n"
        assert (
            cli.post(
                base + "delete", json={**target, "revision": updated.json()["revision"]}
            ).status_code
            == 200
        )


@pytest.mark.parametrize("revision", [None, "", False, "unknown"])
def test_delete_never_ignores_an_explicit_invalid_revision(
    ws_server: WorkspaceServer, revision: object
) -> None:
    with ws_server.cli(ws_server.tester_a_token) as cli:
        base = "/gateway/v1/workspace/"
        target = {"path": "note.md"}
        assert cli.post(base + "create", json={**target, "content": "saved"}).is_success
        assert cli.post(base + "delete", json={**target, "revision": revision}).is_error
        assert cli.get(base + "download", params=target).content == b"saved"


def test_create_never_discards_a_revision(ws_server: WorkspaceServer) -> None:
    with ws_server.cli(ws_server.tester_a_token) as cli:
        base = "/gateway/v1/workspace/"
        target = {"path": "entry.md"}
        first = cli.post(base + "create", json={**target, "content": "before"}).json()
        assert cli.post(base + "update", json={**target, "content": "current"}).is_success
        stale = {**target, "content": "old", "overwrite": True, "revision": first["revision"]}
        assert cli.post(base + "create", json=stale).is_error
        assert cli.get(base + "download", params=target).content == b"current"


def test_incomplete_preview_cannot_authorize_a_conditional_save(ws_server: WorkspaceServer) -> None:
    with ws_server.cli(ws_server.tester_a_token) as cli:
        base = "/gateway/v1/workspace/"
        target = {"path": "data.bin"}
        created = cli.post(base + "create", json={**target, "content": "abc\u0000xyz"}).json()
        req = {**target, "version": 2, "revision": created["revision"], "content": "new"}
        for method in ("update", "delete"):
            result = cli.post(base + method, json=req)
            assert result.status_code == 409
            assert result.json()["code"] == "incomplete_read"
        assert cli.get(base + "download", params=target).content == b"abc\x00xyz"


def test_conditional_delete_never_removes_a_tree(ws_server: WorkspaceServer) -> None:
    with ws_server.cli(ws_server.tester_a_token) as cli:
        base = "/gateway/v1/workspace/"
        target = {"version": 2, "path": "report.txt"}
        saved = cli.post(base + "create", json={**target, "content": "ok"}).json()
        assert (
            cli.post(
                base + "delete", json={**target, "revision": saved["revision"], "recursive": True}
            ).status_code
            == 400
        )
        assert cli.get(base + "download", params={"path": "report.txt"}).content == b"ok"


def test_conditional_preview_checks_the_actual_normalized_target(
    ws_server: WorkspaceServer,
) -> None:
    with ws_server.cli(ws_server.tester_a_token) as cli:
        base = "/gateway/v1/workspace/"
        canonical = "caf\u00e9.txt"
        alias = "cafe\u0301.txt"
        saved = cli.post(base + "create", json={"path": canonical, "content": "a\u0000b"}).json()
        sandbox = ws_server.site.chat.sandbox
        assert sandbox
        folder = sandbox.workspaces.mount(ws_server.tester_a_profile)
        (folder / alias).write_text("ordinary text")
        request = {"path": alias, "version": 2, "revision": saved["revision"], "content": "x"}
        for method in ("update", "delete"):
            assert cli.post(base + method, json=request).status_code == 409
        assert (folder / canonical).read_bytes() == b"a\x00b"
        assert (folder / alias).read_text() == "ordinary text"


def test_conditional_delete_never_removes_a_new_revision(ws_server: WorkspaceServer) -> None:
    endpoint = "/gateway/v1/workspace/"
    target = {"path": "report.txt"}
    with ws_server.cli(ws_server.tester_a_token) as a, ws_server.cli(ws_server.tester_a_token) as b:
        assert a.post(endpoint + "create", json={**target, "content": "before"}).status_code == 200
        preview = a.get(endpoint + "file", params=target).json()
        observed = {**target, "revision": preview["revision"]}
        assert (
            b.post(endpoint + "update", json={**observed, "content": "edited"}).status_code == 200
        )
        stale = a.post(endpoint + "delete-if-current", json=observed)
        assert stale.status_code == 409
        for revision in ("", None, False, "short"):
            assert (
                a.post(
                    endpoint + "delete-if-current", json={**target, "revision": revision}
                ).status_code
                == 400
            )
        assert a.post(endpoint + "delete-if-current", json=target).status_code == 400
        assert a.post(endpoint + "delete", json=observed).status_code == 409
        current = a.get(endpoint + "file", params=target).json()
        assert current["conditional_delete"] is True
        assert current["content"] == "edited"
        assert (
            a.post(
                endpoint + "delete-if-current", json={**target, "revision": current["revision"]}
            ).status_code
            == 200
        )
        assert a.get(endpoint + "file", params=target).status_code == 404


def test_a_computer_manages_only_its_own_accounts_sites(ws_server: WorkspaceServer) -> None:
    built = ws_server.workspaces.mount(ws_server.tester_a_profile) / "show"
    built.mkdir()
    (built / "index.html").write_text("<p>One</p>", encoding="utf-8")
    routes = "/gateway/v1/sites"
    with ws_server.page(ws_server.tester_a_cookie) as page:
        assert page.get(routes).status_code == 401  # a cookie is no access token
        assert page.post(f"{routes}/create", json={"path": "show"}).status_code == 401
    with (
        ws_server.cli(ws_server.tester_a_token) as cli,
        ws_server.cli(ws_server.tester_b_token) as other,
    ):
        made = cli.post(f"{routes}/create", json={"path": "show", "title": "Show"})
        assert made.status_code == 200
        site = made.json()["site"]
        assert site["visibility"] == "private"
        assert site["url"].startswith(f"{ws_server.origin}/sites/")
        assert [row["id"] for row in cli.get(routes).json()["sites"]] == [site["id"]]

        # Another account neither sees nor changes it, and cannot host its folder.
        assert other.get(routes).json()["sites"] == []
        mine = {"id": site["id"]}
        assert other.post(f"{routes}/update", json=mine | {"title": "X"}).status_code == 404
        assert other.post(f"{routes}/delete", json=mine).status_code == 404
        assert other.post(f"{routes}/create", json={"path": "show"}).status_code == 404

        stale = mine | {"title": "New", "revision": site["revision"] + 1}
        assert cli.post(f"{routes}/update", json=stale).status_code == 409
        shared = cli.post(f"{routes}/update", json=mine | {"visibility": "public"})
        assert shared.json()["site"]["visibility"] == "public"
        assert httpx.get(site["url"], trust_env=False).text == "<p>One</p>"
        assert cli.post(f"{routes}/delete", json=mine).json() == {"deleted": True}
        assert cli.get(routes).json()["sites"] == []
    assert (built / "index.html").exists()
