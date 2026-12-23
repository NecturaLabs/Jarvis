"""Which file names open in a browser chat's workspace, and which are never served to others."""

from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from jarvis import config
from jarvis.config import FilesConfig
from jarvis.operations import OperationRefusedError, Registry, request_scope
from jarvis_host.pc.boundary import Boundary
from jarvis_host.pc.files import FileOps, FileRefusalError
from jarvis_host.web.preview import FolderServer
from jarvis_host.webchat import edits, webconfig
from jarvis_host.webchat.site_build import collect
from jarvis_host.webchat.site_store import SiteError

if TYPE_CHECKING:
    from pathlib import Path

ORDINARY = ["password-reset.tsx", "secrets.py", "src/credentials_form.css", "sales_history"]
CREDENTIALS = [".env", ".env.example", ".npmrc", ".netrc", "server.pem", "id_rsa", ".ssh/config"]


def _files(root: Path, **changes: list[str]) -> FilesConfig:
    """Return what `web_files` gives, with a test folder in place of `/workspace`."""
    root.mkdir(exist_ok=True)
    place = {"workspace": str(root), "read_roots": [str(root)], "write_roots": [str(root)]}
    return webconfig.web_files(FilesConfig()).model_copy(update={**place, **changes})


def _boundary(tmp_path: Path, **changes: list[str]) -> Boundary:
    return Boundary.of(_files(tmp_path / "workspace", **changes), tmp_path / "home")


def _registry(boundary: Boundary) -> Registry:
    return Registry(FileOps(boundary, max_chars=4000).operations())


def _run(registry: Registry, name: str, **args: object) -> str:
    op = registry.get(name)
    assert op is not None
    bound = op.prepare(args) if op.prepare else args
    with request_scope(foreign=False, words="Work on my project."):
        return op.run(bound).text


@pytest.mark.parametrize("name", [*ORDINARY, *CREDENTIALS, ".git/config"])
def test_every_file_opens_in_the_web_workspace(tmp_path: Path, name: str) -> None:
    registry = _registry(_boundary(tmp_path))
    file = tmp_path / "workspace" / name

    _run(registry, "write_file", path=name, content="marker = 1\n")
    assert file.read_text() == "marker = 1\n"
    assert "marker = 1" in _run(registry, "read_file", path=name)
    _run(registry, "write_file", path=name, mode="edit", find="1", content="2")
    assert file.read_text() == "marker = 2\n"
    parent = str(file.parent.relative_to(tmp_path / "workspace"))
    assert file.name in _run(
        registry, "list_dir", path=str(tmp_path / "workspace" / parent), hidden=True
    )
    assert "marker" in _run(registry, "search_files", path=str(file), pattern="marker")


@pytest.mark.parametrize("name", [*ORDINARY, *CREDENTIALS, ".git/config"])
def test_the_desktop_workspace_keeps_refusing_private_names(tmp_path: Path, name: str) -> None:
    desktop = FilesConfig.model_validate(
        {**_files(tmp_path / "workspace").model_dump(), "hidden_allow": []}
    )
    boundary = Boundary.of(desktop, tmp_path / "home")
    if name == ".git/config":  # a read of it was never refused
        with pytest.raises(FileRefusalError):
            boundary.writable(name)
        return
    (tmp_path / "workspace" / name).parent.mkdir(exist_ok=True)
    (tmp_path / "workspace" / name).write_text("x")
    for refused in (boundary.readable, boundary.writable):
        with pytest.raises(FileRefusalError, match="private"):
            refused(name)


def test_only_the_desktop_is_told_that_private_names_never_open(tmp_path: Path) -> None:
    web = _boundary(tmp_path)
    desktop = Boundary.of(FilesConfig(workspace=str(tmp_path / "workspace")), tmp_path / "home")
    notes = []
    for boundary in (web, desktop):
        read = _registry(boundary).get("read_file")
        assert read is not None
        notes.append(read.first_note)
    assert "never read" not in notes[0]
    assert "never read" in notes[1]


def test_no_config_file_can_open_private_names() -> None:
    with pytest.raises(ValidationError):
        config.Config.model_validate({"files": {"opens_every_name": True}})


def test_the_owners_deny_list_still_applies_on_the_web(tmp_path: Path) -> None:
    boundary = _boundary(tmp_path, deny=["*.sql"])
    (tmp_path / "workspace" / "dump.sql").write_text("x")
    for refused in (boundary.readable, boundary.writable):
        with pytest.raises(OperationRefusedError, match="private"):
            refused("dump.sql")


def test_a_command_that_changes_env_can_be_undone(tmp_path: Path) -> None:
    boundary = _boundary(tmp_path)
    (tmp_path / "workspace" / ".env").write_bytes(b"PORT=1")
    assert edits.scan(tmp_path / "workspace", copy_for=boundary).copies == {".env": b"PORT=1"}


def test_a_preview_serves_ordinary_names_and_never_a_credential_file(tmp_path: Path) -> None:
    boundary = _boundary(tmp_path)
    site = tmp_path / "workspace" / "site"
    served = ["password-reset.html", "secrets.js", "cookies/index.html", "credentials.html"]
    served += ["password-reset.json", "passwordless.json", "secretary.txt", "password.en.json"]
    served += ["reset-password.json", "change_password.txt", "credential.schema.json"]
    served += ["forgot-password.json", "secret.min.json"]
    kept = [*CREDENTIALS, ".git/config", "client_secret_1.json", "credentials.json", "tls.key"]
    kept += ["secrets.yaml", "Passwords.csv", "google-credentials.json", "my-service-account.json"]
    kept += ["app-secrets.json", "db_passwords.csv", "service-account.yaml", "secrets.local.yaml"]
    kept += ["google_client_secret.json", "secrets.env", "terraform.tfstate"]
    kept += ["terraform.tfstate.backup", "password.txt", "aws-credentials.prod.json"]
    for name in ["index.html", *served, *kept]:
        (site / name).parent.mkdir(parents=True, exist_ok=True)
        (site / name).write_text(name)
    server = FolderServer(site, boundary, allow_workspace_root=True)
    server.start()
    try:
        assert [name for name in served if server.read(name) == name.encode()] == served
        assert [name for name in kept if server.read(name) is not None] == []
    finally:
        server.stop()


def test_a_site_publishes_ordinary_names_and_never_a_credential_file(tmp_path: Path) -> None:
    site = tmp_path / "site"
    site.mkdir()
    (site / "index.html").write_text('<a href="password-reset.html">Reset</a>')
    (site / "password-reset.html").write_text("<p>Reset</p>")
    assert set(collect(tmp_path, "site")) == {"index.html", "password-reset.html"}

    (site / "id_rsa.pdf").write_text("key")
    (site / "index.html").write_text('<a href="id_rsa.pdf">Key</a>')
    with pytest.raises(SiteError, match="credential"):
        collect(tmp_path, "site")
    (tmp_path / ".ssh").mkdir()
    (tmp_path / ".ssh" / "index.html").write_text("ok")
    with pytest.raises(SiteError, match="credential"):
        collect(tmp_path, ".ssh")
