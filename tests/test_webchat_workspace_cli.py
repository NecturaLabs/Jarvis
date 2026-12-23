"""CLI workspace CRUD routes and hourly transfer limits (ADR 0061)."""

import base64
import hashlib
import io
import json
import os
import threading
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, override

import httpx
import pytest
from gateway_client import Computer

from jarvis import config_testers
from jarvis.config import Config, ModelConfig
from jarvis.config_testers import TierLimits
from jarvis.contract import TEXTS
from jarvis.model import ModelStatus, StrataModel
from jarvis_host import enginelink
from jarvis_host.reports import MISSING, BuiltReports
from jarvis_host.toolprogram import ToolProgram
from jarvis_host.webchat import artifact_api, gateway_reports, workspace_api
from jarvis_host.webchat.auth import SESSION_COOKIE, AuthStore, DiscordAuth, GoogleAuth, Identity
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.devices import DeviceStore, Tokens
from jarvis_host.webchat.engine import EngineSandbox
from jarvis_host.webchat.sandbox import Sandbox
from jarvis_host.webchat.server import Server, Site
from jarvis_host.webchat.terms import TERMS_VERSION
from jarvis_host.webchat.turn_front import FrontTurn
from jarvis_host.webchat.usage import UsageStore
from jarvis_host.webchat.workspaces import (
    MAX_UPLOAD_BYTES,
    Workspaces,
    WorkspaceStaleError,
    WorkspaceTooLargeError,
    create_file,
    delete_file,
    download_file,
    list_dir,
    meter_written,
    open_download,
    read_preview,
    update_file,
    zip_download,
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
    store: AuthStore
    workspaces: FakeWorkspaces
    owner_profile: str
    owner_token: str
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


def _signed_in(devices: DeviceStore, profile: str) -> str:
    device, code = devices.start("laptop", "Linux", "0.1.0")
    assert devices.decide(code, "session", profile, allow=True)
    tokens = devices.poll(device)
    assert isinstance(tokens, Tokens)
    return tokens.access


def _seed_accounts(store: AuthStore) -> tuple[list[Identity], list[str]]:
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
    store = AuthStore(tmp_path / "access.sqlite3")
    (owner, tester_a, tester_b), cookies = _seed_accounts(store)
    workspaces = FakeWorkspaces(tmp_path / "workspaces")
    model = StrataModel(ModelConfig(base_url="http://127.0.0.1:9/v1"), "key")
    devices = DeviceStore(tmp_path / "devices.sqlite3")
    usage = UsageStore(tmp_path / "usage.sqlite3", SMALL_LIMITS, store.is_owner)
    chat = ChatService(
        model,
        sandbox=EngineSandbox(Sandbox(workspaces), enginelink.BUILT),
        on_workspace_written=lambda profile, amount: usage.record_transfer(
            profile, "upload", amount, source="agent"
        ),
    )
    site = Site("", tmp_path, chat, devices=devices, testers=SMALL_LIMITS, usage=usage)
    for person in (owner, tester_a, tester_b):
        site.terms().accept(person.profile, TERMS_VERSION)
    tokens = [_signed_in(devices, p.profile) for p in (owner, tester_a, tester_b)]
    with Server(0, site) as srv:
        origin = f"http://127.0.0.1:{srv.server_address[1]}"
        srv.site = replace(
            site,
            origin=origin,
            auth=DiscordAuth("2000", "fixture", f"{origin}/auth/callback", store),
            google=GoogleAuth("fixture", "fixture", f"{origin}{GoogleAuth.callback}", store),
        )
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            yield WorkspaceServer(
                origin=origin,
                site=srv.site,
                store=store,
                workspaces=workspaces,
                owner_profile=owner.profile,
                owner_token=tokens[0],
                tester_a_profile=tester_a.profile,
                tester_a_token=tokens[1],
                tester_a_cookie=cookies[1],
                tester_b_profile=tester_b.profile,
                tester_b_token=tokens[2],
            )
        finally:
            srv.shutdown()
            thread.join(timeout=5)


@pytest.fixture
def ws_server(tmp_path: Path) -> Generator[WorkspaceServer]:
    with _running(tmp_path) as running:
        yield running


def test_workspace_crud_unit_safety(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    created = create_file(root, "notes/plan.md", b"# Plan\n")
    assert created["path"] == "notes/plan.md"
    assert created["size"] == 7
    with pytest.raises(FileExistsError):
        create_file(root, "notes/plan.md", b"again")
    replaced = create_file(root, "notes/plan.md", b"# Plan 2\n", overwrite=True)
    assert replaced["size"] == 9
    rev = str(replaced["revision"])
    updated = update_file(root, "notes/plan.md", b"# Plan 3\n", revision=rev)
    assert updated["size"] == 9
    with pytest.raises(WorkspaceStaleError):
        update_file(root, "notes/plan.md", b"stale", revision="0" * 64)
    with pytest.raises(ValueError, match=r"^$"):
        create_file(root, ".tmp/escape.txt", b"no")
    with pytest.raises(ValueError, match=r"^$"):
        create_file(root, "../escape.txt", b"no")
    with pytest.raises(WorkspaceTooLargeError):
        create_file(root, "huge.bin", b"x" * (MAX_UPLOAD_BYTES + 1))

    # Symlinks are never followed on create, update, or delete
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    (root / "link.txt").symlink_to(outside)
    with pytest.raises(OSError, match=r"^$"):
        create_file(root, "link.txt", b"pwn", overwrite=True)
    with pytest.raises(OSError, match=r"^$"):
        update_file(root, "link.txt", b"pwn")
    with pytest.raises(OSError, match=r"^$"):
        delete_file(root, "link.txt")
    assert outside.read_text(encoding="utf-8") == "secret"

    # Non-empty directory refuses without recursive=True
    with pytest.raises(OSError, match="not empty"):
        delete_file(root, "notes")
    assert delete_file(root, "notes", recursive=True) == {"deleted": "notes"}
    assert not (root / "notes").exists()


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
    old_token = _signed_in(ws_server.site.computers(), old_identity.profile)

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
        owner_usage = ws_server.site.usage_store().usage(ws_server.owner_profile)
        assert owner_usage.upload.limit is None
        assert owner_usage.download.limit is None
        assert owner_usage.upload.used == 2000
        assert owner_usage.download.used == 2000


def test_meter_written_records_jarvis_workspace_growth(ws_server: WorkspaceServer) -> None:
    profile = ws_server.tester_b_profile
    ws_server.workspaces.reported_used[profile] = 100
    usage = ws_server.site.usage_store()

    def on_written(p: str, n: int) -> object:
        return usage.record_transfer(p, "upload", n, source="agent")

    with meter_written(ws_server.workspaces, profile, on_written):
        ws_server.workspaces.reported_used[profile] = 350
    assert usage.usage(profile).upload.used == 250
    entries = usage.transfers(profile)
    assert entries[0]["direction"] == "upload"
    assert entries[0]["bytes"] == 250
    assert entries[0]["source"] == "agent"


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


def test_a_host_from_before_saves_nothing_of_a_report(
    ws_server: WorkspaceServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Without these two, the routes are what they were before a host built the pages.
    monkeypatch.setattr(gateway_reports, "with_page", lambda _chat, _profile, body, **_more: body)
    monkeypatch.setattr(gateway_reports, "with_report", lambda _mount, _file: {})
    base, path = "/gateway/v1/workspace/", "artifacts/plans/garden.html"
    old = {"path": path, "content": "<p>Made before", "overwrite": False}
    sections = [{"name": "Goal", "icon": "goal", "content": "A pond."}]
    report = {"kind": "plan", "title": "Garden", "sections": sections}
    with ws_server.cli(ws_server.tester_a_token) as cli:
        made = cli.post(base + "create", json={"path": path, "report": report, "overwrite": False})
        assert (made.status_code, made.json()["error"]) == (400, TEXTS["files"]["content"])
        assert cli.get(base + "file", params={"path": path}).status_code == 404
        assert cli.post(base + "create", json=old).status_code == 200
        read = cli.get(base + "file", params={"path": path}).json()
        change = {"path": path, "report": {"status": "Begun"}, "revision": read["revision"]}
        changed = cli.post(base + "update", json=change)
        assert (changed.status_code, changed.json()["error"]) == (400, TEXTS["files"]["content"])
        assert cli.get(base + "file", params={"path": path}).json() == read


def test_without_the_program_a_report_is_not_the_clients_fault(
    ws_server: WorkspaceServer, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    none = BuiltReports(lambda: ToolProgram(tmp_path / "none"))
    monkeypatch.setattr(artifact_api, "builder", lambda: none)
    sections = [{"name": "Goal", "icon": "goal", "content": "A pond."}]
    report = {"kind": "plan", "title": "Garden", "sections": sections}
    body = {"path": "artifacts/plans/garden.html", "report": report}
    with ws_server.cli(ws_server.tester_a_token) as cli:
        made = cli.post("/gateway/v1/workspace/create", json=body)
        assert (made.status_code, made.json()["error"]) == (503, MISSING)
        read = cli.get("/gateway/v1/workspace/file", params={"path": body["path"]})
        assert read.status_code == 404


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


def test_zip_omits_names_that_change_paths_on_windows(tmp_path: Path) -> None:
    (tmp_path / "notes.txt").write_bytes(b"ok")
    (tmp_path / r"..\outside.txt").write_bytes(b"bad")
    (tmp_path / "C:folder").mkdir()
    (tmp_path / "C:folder" / "file").write_bytes(b"bad")
    data = b"".join(zip_download(tmp_path).pieces())
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert archive.namelist() == ["notes.txt"]


def test_a_zip_leaves_out_what_went_and_never_follows_a_link_put_in_its_place(
    tmp_path: Path,
) -> None:
    root = tmp_path / "work"
    root.mkdir()
    (tmp_path / "secret.txt").write_bytes(b"secret")
    for name in ("a.txt", "b.txt", "c.txt"):
        (root / name).write_bytes(b"kept")
    found = zip_download(root)
    (root / "a.txt").unlink()
    (root / "b.txt").unlink()
    (root / "b.txt").symlink_to(tmp_path / "secret.txt")
    (root / "c.txt").write_bytes(b"kept, and longer now")
    with zipfile.ZipFile(io.BytesIO(b"".join(found.pieces()))) as archive:
        assert archive.namelist() == ["c.txt"]
        assert archive.read("c.txt") == b"kept"  # no more than what was charged


def test_a_file_changed_before_it_is_sent_is_not_sent(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_bytes(b"first")
    found = open_download(tmp_path, "a.txt")
    (tmp_path / "a.txt").write_bytes(b"second")
    with pytest.raises(WorkspaceStaleError):
        list(found.pieces())


def test_a_zip_leaves_out_a_name_that_is_no_text(tmp_path: Path) -> None:
    (tmp_path / "notes.txt").write_bytes(b"ok")
    (tmp_path / os.fsdecode(b"old\xff.txt")).write_bytes(b"from an old archive")
    data = b"".join(zip_download(tmp_path).pieces())
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert archive.namelist() == ["notes.txt"]


def test_a_zip_of_empty_files_counts_what_it_sends(tmp_path: Path) -> None:
    for number in range(50):
        (tmp_path / f"{number:0100}.txt").touch()
    found = zip_download(tmp_path)
    assert found.size >= len(b"".join(found.pieces()))


def test_a_file_dated_outside_the_years_a_zip_can_name_still_downloads(tmp_path: Path) -> None:
    for name, changed in (("old.txt", -1_000_000_000), ("new.txt", 6_000_000_000)):
        (tmp_path / name).write_text(name)
        os.utime(tmp_path / name, (changed, changed))
    data = b"".join(zip_download(tmp_path).pieces())
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        years = {entry.filename: entry.date_time[0] for entry in archive.infolist()}
    assert years == {"old.txt": 1980, "new.txt": 2107}


def test_a_download_is_held_to_what_is_left_of_the_hour_before_it_starts(
    ws_server: WorkspaceServer,
) -> None:
    root = ws_server.workspaces.mount(ws_server.tester_a_profile)
    (root / "notes.txt").write_bytes(b"x" * 200)
    usage = ws_server.site.usage_store()
    limit = usage.limits.download_bytes_per_hour
    usage.charge_transfer(ws_server.tester_a_profile, "download", limit - 500)
    used = usage.usage(ws_server.tester_a_profile).download.used
    route = "/gateway/v1/workspace/download"
    with ws_server.cli(ws_server.tester_a_token) as client:
        ask = {"format": "zip", "check": "1"}
        size = 200 + 2 * len("notes.txt") + 150  # the archive's own bytes count too
        assert client.get(route, params=ask).json() == {"files": 1, "bytes": size}
        assert usage.usage(ws_server.tester_a_profile).download.used == used
        assert client.get(route, params={"format": "zip"}).status_code == 200
        assert usage.usage(ws_server.tester_a_profile).download.used == used + size
        for params in (ask, {"format": "zip"}):
            refused = client.get(route, params=params)
            assert refused.status_code == 429
            assert "hourly download limit" in refused.json()["error"]


def test_an_account_sends_one_large_download_at_a_time(
    ws_server: WorkspaceServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(workspace_api, "LARGE_FILES", 1)
    root = ws_server.workspaces.mount(ws_server.owner_profile)
    for name in ("a.txt", "b.txt"):
        (root / name).write_bytes(b"x")
    chat = ws_server.site.chat
    first = workspace_api.download(chat, ws_server.owner_profile, "format=zip")
    assert first.done is not None
    for query in ("format=zip", "format=zip&check=1"):
        waits = workspace_api.download(chat, ws_server.owner_profile, query)
        assert waits.status == 429
    small = workspace_api.download(chat, ws_server.owner_profile, "path=a.txt")
    assert small.status == 200
    first.done()
    for _ in range(2):  # over HTTP the place is given back by itself
        with ws_server.cli(ws_server.owner_token) as client:
            reply = client.get("/gateway/v1/workspace/download", params={"format": "zip"})
            assert reply.status_code == 200


@pytest.mark.parametrize("rel", ["../work-other/file", "sub/../../work-other/file", "sub/../file"])
def test_workspace_rejects_traversal_before_normalizing(tmp_path: Path, rel: str) -> None:
    root = tmp_path / "work"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "ok.txt").write_bytes(b"ok")
    other = tmp_path / "work-other"
    other.mkdir()
    (other / "file").write_bytes(b"other")
    (root / "file").write_bytes(b"own")
    for path in (rel, str(other / "file")):
        for operation in (list_dir, read_preview, download_file, open_download, zip_download):
            with pytest.raises(ValueError, match=r"^$"):
                operation(root, path)
        with pytest.raises(ValueError, match=r"^$"):
            create_file(root, path, b"bad", overwrite=True)
    assert (other / "file").read_bytes() == b"other"
    assert download_file(root, "sub//ok.txt") == ("ok.txt", b"ok")


def test_gateway_spotify_requires_a_device(ws_server: WorkspaceServer) -> None:
    with ws_server.cli("invalid") as client:
        assert client.get("/gateway/v1/spotify/status").status_code == 401
    with ws_server.cli(ws_server.tester_a_token) as client:
        assert client.get("/gateway/v1/spotify/status").json() == {
            "configured": False,
            "linked": False,
        }


def test_gateway_voice_uses_the_signed_in_profile(
    ws_server: WorkspaceServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Speaker:
        cfg = Config()

        @staticmethod
        def can_speak() -> bool:
            return True

        @staticmethod
        @contextmanager
        def spoken(root: Path, text: str, _worker: object) -> Generator[bytes]:
            assert root == ws_server.site.root / "profiles" / ws_server.tester_a_profile
            assert text == "hello"
            yield b"wave"

    monkeypatch.setattr(ws_server.site.chat, "speech", Speaker())
    with ws_server.cli(ws_server.tester_a_token) as client:
        assert client.post("/gateway/v1/speech", json={"text": " "}).status_code == 400
        assert client.post("/gateway/v1/speech", json={"text": "hello"}).content == b"wave"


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


@pytest.mark.parametrize("initial", [None, b"original"])
def test_overwrite_preserves_an_intervening_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, initial: bytes | None
) -> None:
    target = tmp_path / "notes.txt"
    if initial is not None:
        target.write_bytes(initial)
    sync = os.fsync

    def save(fd: int) -> None:
        sync(fd)
        target.write_bytes(b"new save")

    monkeypatch.setattr(os, "fsync", save)
    with pytest.raises((WorkspaceStaleError, FileExistsError)):
        create_file(tmp_path, "notes.txt", b"old", overwrite=True)
    assert target.read_bytes() == b"new save"
    assert list(tmp_path.iterdir()) == [target]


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


def test_conditional_update_keeps_original_permissions(tmp_path: Path) -> None:
    path = tmp_path / "text.txt"
    path.write_bytes(b"original")
    path.chmod(0o664)
    update_file(
        tmp_path, path.name, b"current", revision=str(read_preview(tmp_path, path.name)["revision"])
    )
    assert path.stat().st_mode & 0o777 == 0o664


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


def test_delete_revision_is_for_one_regular_file(tmp_path: Path) -> None:
    path = tmp_path / "directory"
    path.mkdir()
    (path / "keep").write_bytes(b"keep")
    with pytest.raises(ValueError, match=r"^$"):
        delete_file(tmp_path, "directory", revision="0" * 64, recursive=True)
    assert (path / "keep").read_bytes() == b"keep"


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
