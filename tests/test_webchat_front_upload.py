"""Files of any kind that come in: what passes, where it is kept, and how a message brings it."""

import io
import json
import re
import tarfile
import threading
import time
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import httpx
import pytest
from front_chats import Served, Working
from front_files import Workspaces, files_of
from front_server import needs_program
from front_sides import AGENT, SITE, serving
from waiting import wait_until

from jarvis import contract

if TYPE_CHECKING:
    from collections.abc import Generator

    from jarvis_host.webchat.engine import EngineSandbox

pytestmark = needs_program
CHAT = "c" * 32
ELF = b"\x7fELF\x02\x01\x01" + bytes(200)
EXE = b"MZ\x90\x00\x03" + bytes(200)
SAID = contract.TEXTS["attachment"]
COMPUTER = "/gateway/v1/workspace/"


@pytest.fixture
def server(tmp_path: Path) -> Generator[Served]:
    worker = Working(Workspaces(tmp_path / "files"))
    with serving(tmp_path / "state", sandbox=cast("EngineSandbox", worker)) as side:
        tokens = side.site.computers().sign_in(side.kept["tester profile"])
        side.kept["tester computer"] = tokens.access
        yield Served(side, worker)
        worker.closing.set()


def _send(
    server: Served,
    path: str,
    body: bytes,
    who: str = "tester",
    *,
    params: dict[str, str] | None = None,
    origin: str = SITE,
) -> httpx.Response:
    headers = {"Host": SITE.partition("://")[2], "User-Agent": AGENT}
    if path.startswith("/gateway/"):
        headers["Authorization"] = f"Bearer {server.side.kept[f'{who} computer']}"
    else:
        headers |= {"Origin": origin, "Cookie": f"__Host-jarvis-chat={server.side.kept[who]}"}
    with httpx.Client(timeout=30, trust_env=False) as client:
        url = f"http://127.0.0.1:{server.side.port}{path}"
        return client.post(url, content=body, headers=headers, params=params)


def _attach(server: Served, name: str, body: bytes) -> dict[str, Any]:
    sent = _send(server, "/api/attachment", body, params={"name": name})
    assert sent.status_code == 200, sent.text
    return sent.json()


def _zip(files: dict[str, bytes]) -> bytes:
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, words in files.items():
            archive.writestr(name, words)
    return packed.getvalue()


def test_a_program_does_not_come_in_whatever_it_is_called(server: Served) -> None:
    locked = bytearray(_zip({"a.txt": b"a"}))
    locked[locked.index(b"PK\x01\x02") + 8] |= 1
    for body, what in (
        (EXE, "a Windows program"),
        (ELF, "a Linux program"),
        (_zip({"word/vbaProject.bin": b"x"}), "has macros"),
        (bytes(locked), "locked with a password"),
        (b"PK\x03\x04 cut", "cannot be opened"),
        (b"7z\xbc\xaf\x27\x1c\x00\x04", "a 7z archive"),
    ):
        for path, named in (
            ("/api/attachment", {"name": "photo.png"}),
            ("/api/files/upload", {"path": "photo.png"}),
            (COMPUTER + "upload", {"path": "photo.png"}),
        ):
            said = _send(server, path, body, params=named)
            assert (said.status_code, "photo.png" in said.text) == (415, True), (path, said.text)
            assert what in said.json()["error"]
    # By the ways that bring a file as Base64, too.
    as_text = {"path": "a.png", "encoding": "base64", "content": "f0VMRgIBAQAAAA=="}
    said = server.ask("/api/files/create", {**as_text, "version": 2})
    assert said.status_code == 415
    assert [one.name for one in files_of(server.side).iterdir()] == []


def test_an_archive_comes_in_without_its_programs(server: Served) -> None:
    packed = _zip({"a/main.py": b"print(1)", "a/tool.exe": EXE, "a/run.sh": b"#!/bin/sh"})
    said = _send(server, "/api/files/upload", packed, params={"path": "in/a.zip"}).json()
    assert said["note"] == "Left out of a.zip, because programs are not kept: a/tool.exe"
    kept = files_of(server.side) / "in/a.zip"
    assert zipfile.ZipFile(kept).namelist() == ["a/main.py", "a/run.sh"]
    assert zipfile.ZipFile(kept).read("a/main.py") == b"print(1)"

    tape = io.BytesIO()
    with tarfile.open(fileobj=tape, mode="w:gz") as archive:
        for name, body in (("tool", ELF), ("notes.md", b"# Notes")):
            info = tarfile.TarInfo(name)
            info.size = len(body)
            archive.addfile(info, io.BytesIO(body))
    said = _send(server, COMPUTER + "upload", tape.getvalue(), params={"path": "a.tgz"})
    assert (said.status_code, said.json()["path"]) == (200, "a.tgz")
    with tarfile.open(files_of(server.side) / "a.tgz") as archive:
        assert archive.getnames() == ["notes.md"]


def test_files_go_with_a_message_and_are_named_below_its_words(server: Served) -> None:
    first = _attach(server, "Q3 report.pdf", b"%PDF-1.7\n\x00")
    second = _attach(server, "../דוח.csv", "א,1\n".encode())
    empty = _attach(server, "empty.txt", b"")
    assert [one["name"] for one in (first, second, empty)] == [
        "Q3 report.pdf",
        "דוח.csv",
        "empty.txt",
    ]
    root = files_of(server.side)
    assert not (root / "attachments").exists()
    listed = _get(server, "/api/files")
    assert listed["entries"] == []  # what waits is no file of the workspace yet

    ids = [first["file"], second["file"]]
    said = server.ask("/api/queue/add", {"chat": CHAT, "message": "Compare them.", "files": ids})
    assert said.status_code == 200, said.text
    words = (
        "Compare them.\n\n[Attached file: attachments/Q3 report.pdf]\n"
        "[Attached file: attachments/דוח.csv]"
    )
    assert wait_until(lambda: words in server.worker.began)
    assert (root / "attachments/Q3 report.pdf").read_bytes() == b"%PDF-1.7\n\x00"
    assert len(list((root / ".uploads").iterdir())) == 1

    # Each goes with one message.
    again = server.ask("/api/queue/add", {"chat": CHAT, "message": "Again.", "files": ids})
    assert (again.status_code, again.json()["error"]) == (400, SAID["gone"])
    # A file says enough by itself.
    alone = {"chat": CHAT, "message": "", "files": [empty["file"]]}
    assert server.ask("/api/queue/add", alone).status_code == 200
    many = {"chat": CHAT, "message": "x", "files": ["0" * 32] * 11}
    assert server.ask("/api/queue/add", many).json()["error"] == "Attach up to 10 files."


def test_a_message_that_is_not_taken_leaves_its_files_waiting(server: Served) -> None:
    one = _attach(server, "a.txt", b"a")
    body = {"chat": "no", "message": "x", "files": [one["file"]]}
    assert server.ask("/api/queue/add", body).status_code == 400
    root = files_of(server.side)
    assert not list(root.glob("attachments/*"))
    assert server.ask("/api/queue/add", body | {"chat": CHAT}).status_code == 200
    assert (root / "attachments/a.txt").read_bytes() == b"a"
    two = _attach(server, "b.txt", b"b")
    assert server.ask("/api/attachment/remove", {"file": two["file"]}).status_code == 200
    assert not list((root / ".uploads").iterdir())


def test_a_file_comes_while_a_request_runs_and_replaces_none(server: Served) -> None:
    server.worker.whole = False
    server.send("Work", "1")
    server.works_on("Work")
    sent = _send(server, "/api/files/upload", b"new", params={"path": "docs/a.txt"})
    assert sent.status_code == 200, sent.text
    again = _send(server, "/api/files/upload", b"other", params={"path": "docs/a.txt"})
    assert again.status_code == 409
    assert (files_of(server.side) / "docs/a.txt").read_bytes() == b"new"


def test_nothing_that_is_sent_gets_out_of_the_workspace(server: Served, tmp_path: Path) -> None:
    root, away = files_of(server.side), tmp_path / "away"
    away.mkdir()
    (root / "out").symlink_to(away)
    (root / "attachments").symlink_to(away)
    (root / ".uploads").symlink_to(away)
    for path in ("../a.txt", "/etc/a.txt", "out/a.txt", ".uploads/a.txt", "a/../../b.txt"):
        for route in ("/api/files/upload", COMPUTER + "upload"):
            said = _send(server, route, b"a", params={"path": path})
            assert said.status_code == 400, (path, said.text)
    one = _attach(server, "a.txt", b"a")
    assert not (root / ".uploads").is_symlink()
    body = {"chat": CHAT, "message": "x", "files": [one["file"]]}
    assert server.ask("/api/queue/add", body).status_code == 400
    assert list(away.iterdir()) == []


def test_only_the_account_itself_sends_a_file(server: Served) -> None:
    elsewhere = _send(
        server, "/api/attachment", b"a", params={"name": "a"}, origin="https://evil.example"
    )
    assert elsewhere.status_code == 403
    server.side.kept |= {"nobody": "x" * 43, "nobody computer": "x" * 43}
    assert _send(server, "/api/attachment", b"a", "nobody", params={"name": "a"}).status_code == 401
    unknown = _send(server, COMPUTER + "upload", b"a", "nobody", params={"path": "a"})
    assert unknown.status_code == 401
    page = {"path": "artifacts/html/a.html"}
    assert _send(server, COMPUTER + "upload", b"<p>a", params=page).status_code == 400
    large = bytes(contract.LIMITS["attachment"]["bytes"] + 1)
    assert _send(server, "/api/attachment", large, params={"name": "a"}).status_code == 413
    # A file of one is none of another's.
    one = _attach(server, "a.txt", b"a")
    body = {"chat": CHAT, "message": "x", "files": [one["file"]]}
    assert server.ask("/api/queue/add", body, "owner").status_code == 400


def test_a_computer_gets_no_program_and_the_page_is_warned(server: Served) -> None:
    root = files_of(server.side)
    (root / "tool.png").write_bytes(ELF)
    (root / "a.bin").write_bytes(b"\x00\x01data")
    refused = _get_raw(server, COMPUTER + "download?path=tool.png")
    assert (refused.status_code, "a Linux program" in refused.text) == (415, True)
    assert _get_raw(server, COMPUTER + "download?path=a.bin").content == b"\x00\x01data"
    asked = _get(server, "/api/download?path=tool.png&check=1")
    assert asked["warning"].startswith("tool.png holds a program.")
    assert "warning" not in _get(server, "/api/download?path=a.bin&check=1")
    assert _get_raw(server, "/api/download?path=tool.png").content == ELF


def test_the_look_has_no_network_and_sees_no_folder(server: Served) -> None:
    """While a large archive is looked at, its process is in namespaces of its own."""
    packed = _zip({f"{n}.bin": bytes([n % 251]) * 300_000 for n in range(400)})
    seen, own = list[tuple[str, ...]](), _spaces("self")

    def watch() -> None:
        ends = time.monotonic() + 20
        while time.monotonic() < ends and not seen:
            seen.extend(_looks())

    watcher = threading.Thread(target=watch)
    watcher.start()
    for _ in range(5):
        _send(server, "/api/attachment", packed, params={"name": "a.zip"})
        if seen:
            break
    watcher.join()
    assert seen, "nobody saw it at work"
    assert all(one != ours for one, ours in zip(seen[0], own, strict=True))


def _spaces(process: str) -> tuple[str, ...]:

    return tuple(
        str(Path(f"/proc/{process}/ns/{name}").readlink()) for name in ("net", "mnt", "pid")
    )


def _looks() -> list[tuple[str, ...]]:

    found = list[tuple[str, ...]]()
    for one in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            words = one.read_bytes().split(b"\0")
            if words[:2] == [b"/jarvis-web", b"look"]:
                found.append(_spaces(one.parent.name))
        except OSError:
            continue
    return found


def _get_raw(server: Served, path: str) -> httpx.Response:
    headers = {"Host": SITE.partition("://")[2], "User-Agent": AGENT}
    if path.startswith("/gateway/"):
        headers["Authorization"] = f"Bearer {server.side.kept['tester computer']}"
    else:
        headers["Cookie"] = f"__Host-jarvis-chat={server.side.kept['tester']}"
    with httpx.Client(timeout=30, trust_env=False) as client:
        return client.get(f"http://127.0.0.1:{server.side.port}{path}", headers=headers)


def _get(server: Served, path: str) -> dict[str, Any]:
    said = _get_raw(server, path)
    assert said.status_code == 200, said.text
    return json.loads(re.sub(r"\s+", " ", said.text))
