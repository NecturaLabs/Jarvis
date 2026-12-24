"""Workspace files through the Rust program: what is listed, read, changed and sent is the same."""

import contextlib
import os
import re
import socket
import sqlite3
import threading
import time
from typing import TYPE_CHECKING, cast

import pytest
from front_files import (
    CROSS,
    FOLDERS,
    NAVIGATE,
    OLD,
    READ,
    SAME,
    Workspaces,
    alike_as_before,
    below,
    files_of,
    in_base64,
    lend,
    quoted,
    seed,
    words,
)
from front_server import log_text, needs_program
from front_sides import (
    Side,
    Step,
    alike_lines,
    get,
    kept_files,
    post,
    serving,
    told,
)
from frozen import held
from waiting import wait_until

from jarvis_host.webchat import maintenance, workspace_api
from jarvis_host.webchat.server import MAX_BODY, MAX_DOCUMENT_BODY, MAX_EDIT_BODY
from jarvis_host.webchat.workspaces import file_revision

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping
    from pathlib import Path

    from jarvis_host.webchat.usage import UsageStore

pytestmark = needs_program


@pytest.fixture
def side(tmp_path: Path) -> Generator[Side]:
    with serving(tmp_path / "site") as side:
        lend(side, tmp_path / "files")
        seed(files_of(side))
        side.site.computers().prepare()  # as the program has it done when it starts
        yield side


def change(path: str, body: Mapping[str, object], who: str = "tester", *, extra: str = "") -> Step:
    """Ask for a change; "NOW" as the revision is the one its file has at that moment."""

    def step(side: Side) -> str:
        sent = dict(body)
        if sent.get("revision") == "NOW":
            sent["revision"] = file_revision((files_of(side) / str(body["path"])).lstat())
        return post(f"/api/files/{path}", sent, who, extra=extra)(side)

    return step


LOOKS: list[tuple[str, Step]] = [
    *((f"list {path}", get(f"/api/files?path={path}", "tester")) for path in FOLDERS),
    *((f"count {path}", get(f"/api/files?path={path}&totals=1", "tester")) for path in FOLDERS),
    ("list all", get("/api/files", "tester")),
    ("do not count", get("/api/files?totals=2", "tester")),
    ("count twice", get("/api/files?totals=1&totals=1", "tester")),
    ("list for a page", get("/api/files?path=nothing", "tester", extra=NAVIGATE)),
    ("list another's", get("/api/files", "owner")),
    ("list as a stranger", get("/api/files")),
    ("list before the terms", get("/api/files", "second")),
    *((f"read {name!r}", get(f"/api/file?path={quoted(name)}", "tester")) for name in READ),
    ("read nothing", get("/api/file", "tester")),
    ("read another's", get("/api/file?path=notes.txt", "owner")),
    ("read as a stranger", get("/api/file?path=notes.txt")),
    *((f"take {name!r}", get(f"/api/download?path={quoted(name)}", "tester")) for name in READ),
    *(
        (f"take all of {path}", get(f"/api/download?format=zip&path={path}", "tester"))
        for path in FOLDERS
    ),
    ("take all", get("/api/download?format=zip", "tester", extra=NAVIGATE + SAME)),
    ("take a folder with odd names", get("/api/download?format=zip&path=odd", "tester")),
    ("take it raw", get("/api/download?format=raw&path=notes.txt", "tester")),
    ("take it otherwise", get("/api/download?format=tar&path=notes.txt", "tester")),
    ("ask for a file", get("/api/download?path=notes.txt&check=1", "tester")),
    ("ask for a folder", get("/api/download?format=zip&path=Sub&check=1", "tester")),
    ("ask for nothing", get("/api/download?path=nothing&check=1", "tester")),
    ("ask twice", get("/api/download?path=notes.txt&check=1&check=1", "tester")),
    ("take from elsewhere", get("/api/download?path=notes.txt", "tester", extra=CROSS)),
    ("go there from elsewhere", get("/api/download", "tester", extra=CROSS + NAVIGATE)),
    ("take nothing for a page", get("/api/download?path=nothing", "tester", extra=NAVIGATE)),
    ("take another's", get("/api/download?path=notes.txt", "owner")),
    ("take as a stranger", get("/api/download?path=notes.txt", extra=NAVIGATE)),
    ("take before the terms", get("/api/download?path=notes.txt", "second")),
]
CHANGES: list[tuple[str, Step]] = [
    # Edited text.
    *(
        (f"save {number}", change("save", body))
        for number, body in enumerate(
            (
                {"path": "edit.txt", "content": "after é\n", "revision": "NOW"},
                {"path": "edit.txt", "content": "again", "revision": "NOW", "version": 2},
                {"path": "edit.txt", "content": "again", "revision": OLD},
                {"path": "edit.txt", "content": "again", "revision": "x"},
                {"path": "edit.txt", "content": "again", "revision": "", "version": 2},
                {"path": "edit.txt", "content": "again", "version": 2},
                {"path": "edit.txt", "content": "again"},
                {"path": "edit.txt", "content": "again", "revision": 5},
                {"path": "edit.txt", "content": "again", "revision": None},
                {"path": "edit.txt", "content": "again", "revision": "NOW", "version": 3},
                {"path": "edit.txt", "content": "again", "revision": "NOW", "version": 1.0},
                {"path": "edit.txt", "content": "again", "revision": "NOW", "version": True},
                {"path": "edit.txt", "content": "again", "revision": "NOW", "complete": False},
                {"path": "edit.txt", "content": "again", "revision": "NOW", "complete": True},
                {"path": "edit.txt", "content": "a\0b", "revision": "NOW"},
                {"path": "edit.txt", "content": "", "revision": "NOW"},
                {"path": "edit.txt", "content": "x" * 131_072, "revision": "NOW"},
                {"path": "edit.txt", "content": "x" * 131_073, "revision": "NOW"},
                {"path": "edit.txt", "content": 5, "revision": OLD},
                {"path": "Sub/app.py", "content": "pass\n", "revision": "NOW"},
                {"path": "script.sh", "content": "#!/bin/sh\ntrue\n", "revision": "NOW"},
                {"path": "kept.txt", "content": "x", "revision": "NOW"},
                {"path": "bin.dat", "content": "x", "revision": "NOW"},
                {"path": "long.txt", "content": "x", "revision": "NOW"},
                {"path": "twice.txt", "content": "x", "revision": "NOW"},
                {"path": "wide.txt", "content": "x", "revision": "NOW"},
                {"path": "nothing", "content": "x", "revision": OLD},
                {"path": "link", "content": "x", "revision": "NOW"},
                {"path": "links/secret.txt", "content": "x", "revision": OLD},
                {"path": "../outside/secret.txt", "content": "x", "revision": OLD},
                {"path": "Sub", "content": "x", "revision": "NOW"},
                {"path": "", "content": "x", "revision": OLD},
                {"content": "x", "revision": OLD},
            )
        )
    ),
    # New files.
    *(
        (f"create {number}", change("create", body))
        for number, body in enumerate(
            (
                {"path": "made.txt", "content": "made é"},
                {"path": "made.txt", "content": "again"},
                {"path": "made.txt", "content": "again", "overwrite": True},
                {"path": "made.txt", "content": "again", "overwrite": True, "version": 2},
                {"path": "made.txt", "content": "again", "overwrite": 1},
                {"path": "made.txt", "content": "again", "revision": OLD},
                {"path": "made 2.txt", "content": "again", "overwrite": False, "version": 2},
                {
                    "path": "new/folders/here/file.bin",
                    "content": in_base64(b"\0\xff"),
                    "encoding": "base64",
                },
                {"path": "Sub/inner", "content": "x", "overwrite": True},
                {"path": "links/made.txt", "content": "x"},
                {"path": "notes.txt/made.txt", "content": "x"},
                {"path": "second name.txt", "content": "x", "overwrite": True},
                {"path": "kept.txt", "content": "x", "overwrite": True},
                {"path": "script.sh", "content": "x", "overwrite": True},
                {"path": "Sub", "content": "x", "overwrite": True},
                {"path": "pipe", "content": "x", "overwrite": True},
                {"path": "e\u0301 made.txt", "content": "x"},
                {"path": "\u00e9 made.txt", "content": "x"},
                {"path": "\uff41 wide.txt", "content": "x"},
                {"path": "\uff0e\uff0e", "content": "x"},
                {"path": "a\uff0fb", "content": "x"},
                {"path": "a:b", "content": "x"},
                {"path": "a\u200bb", "content": "x"},
                {"path": " a", "content": "x"},
                {"path": "a /b", "content": "x"},
                {"path": "Sub/.x/.y", "content": "x"},
                {"path": "é" * 128, "content": "x"},
                {"path": "é" * 127, "content": "x"},
                {"path": "/a", "content": "x"},
                {"path": "a//b", "content": "x"},
                {"path": "../a", "content": "x"},
                {"path": "a/", "content": "x"},
                {"path": "", "content": "x"},
                {"path": "lost+found/x", "content": "x"},
                {"path": "artifacts", "content": "x"},
                {"path": "artifacts/x", "content": "x"},
                {"path": "/".join("abcdefghijklmnopqrstuvwxyzabcdefgh"), "content": "x"},
                {"path": "b64", "content": "QQ=", "encoding": "base64"},
                {"path": "b64", "content": "QQ", "encoding": "base64"},
                {"path": "b64", "content": "Q Q==", "encoding": "base64"},
                {"path": "b64", "content": "QQ==\n", "encoding": "base64"},
                {"path": "b64", "content": "_-==", "encoding": "base64"},
                {"path": "b64", "content": "QQ==QQ==", "encoding": "base64"},
                {"path": "b64", "content": "", "encoding": "base64"},
                {"path": "b64 loose", "content": "QR==", "encoding": "base64"},
                {"path": "b64", "content": "x", "encoding": "latin-1"},
                {"path": "b64", "content": "x", "encoding": None},
                {"path": "b64", "content": 5},
                {"path": 5, "content": "x"},
                {"content": "x"},
                {},
                {"path": "null.txt", "content": "a\0b"},
            )
        )
    ),
    ("create a large one", change("create", {"path": "large", "content": "x" * MAX_BODY})),
    (
        "create a larger one",
        change(
            "create",
            {"path": "larger", "content": in_base64(b"xyz" * 700_000), "encoding": "base64"},
        ),
    ),
    # Other names.
    *(
        (f"rename {number}", change("rename", body))
        for number, body in enumerate(
            (
                {"path": "move.txt", "name": "moved.txt", "revision": "NOW"},
                {"path": "moved.txt", "name": "moved.txt", "revision": "NOW"},
                {"path": "moved.txt", "name": "Moved.txt", "revision": "NOW"},
                {"path": "Moved.txt", "name": "taken.txt", "revision": "NOW"},
                {"path": "Moved.txt", "name": "\u00e9.md", "revision": "NOW"},
                {"path": "Moved.txt", "name": "x", "revision": OLD},
                {"path": "Moved.txt", "name": "x", "revision": "x"},
                {"path": "Moved.txt", "name": ".x", "revision": "NOW"},
                {"path": "Moved.txt", "name": "a/b", "revision": "NOW"},
                {"path": "Moved.txt", "name": "", "revision": "NOW"},
                {"path": "Moved.txt", "name": "artifacts", "revision": "NOW"},
                {"path": "Moved.txt", "name": 5, "revision": "NOW"},
                {"path": "Moved.txt", "name": "x"},
                {"path": "Sub/app.py", "name": "main.py", "revision": "NOW"},
                {"path": "Sub", "name": "Other", "revision": "NOW"},
                {"path": "link", "name": "x", "revision": "NOW"},
                {"path": "twice.txt", "name": "x", "revision": "NOW"},
                {"path": "nothing", "name": "x", "revision": OLD},
                {"path": "", "name": "x", "revision": OLD},
            )
        )
    ),
    # Fewer files.
    *(
        (f"delete {number}", change("delete", body))
        for number, body in enumerate(
            (
                {"path": "gone.txt"},
                {"path": "gone.txt"},
                {"path": "gone too.txt", "revision": OLD},
                {"path": "gone too.txt", "revision": "x"},
                {"path": "gone too.txt", "revision": None},
                {"path": "gone too.txt", "version": 2},
                {"path": "gone too.txt", "revision": "NOW", "version": 2},
                {"path": "bin.dat", "revision": "NOW", "version": 2},
                {"path": "bin.dat", "revision": "NOW"},
                {"path": "drop"},
                {"path": "drop", "recursive": 1},
                {"path": "drop", "recursive": True},
                {"path": "link"},
                {"path": "links"},
                {"path": "links/secret.txt"},
                {"path": "pipe"},
                {"path": "second name.txt"},
                {"path": "artifacts", "recursive": True},
                {"path": "lost+found", "recursive": True},
                {"path": "odd", "recursive": True},
                {"path": "e\u0301.md", "revision": "NOW", "version": 2},
                {"path": "e\u0301.md"},
                {"path": "", "recursive": True},
                {"path": "..", "recursive": True},
                {"path": "/"},
                {},
            )
        )
    ),
    *(
        (f"{name} {who or 'a stranger'}", change(name, {"path": "notes.txt"}, who))
        for name in ("save", "create", "rename", "delete")
        for who in ("", "second", "owner", "gone")
    ),
    ("delete for a page", change("delete", {"path": "nothing"}, extra=NAVIGATE)),
    ("no JSON", post("/api/files/create", "{", "tester")),
    ("no object", post("/api/files/save", "[]", "tester")),
    ("the list after it", get("/api/files", "tester")),
    ("the use after it", get("/api/usage", "tester")),
]


def _all(side: Side, steps: list[tuple[str, Step]]) -> None:
    assert len(dict(steps)) == len(steps)
    for name, step in steps:
        alike_as_before(side, name, step)


def test_every_look_at_the_files_is_the_same_on_both(side: Side) -> None:
    before = below(files_of(side))
    _all(side, LOOKS)
    assert below(files_of(side)) == before
    now = kept_files(side.site.root)
    held("all", now)


def test_every_change_to_the_files_is_the_same_on_both(side: Side) -> None:
    _all(side, CHANGES)
    now = below(files_of(side).parent)
    tester = side.kept["tester profile"]
    names = {name.replace(tester, "tester"): kept for name, kept in now.items()}
    held("names", names)
    assert "tester/new/folders/here/file.bin" in names
    assert not [name for name in names if ".jarvis-update" in name]
    now = kept_files(side.site.root)
    held("all", now)


def test_both_servers_log_the_same_of_each_step_with_files(tmp_path: Path) -> None:
    page = "ab" * 16
    with serving(tmp_path / "site") as side:
        lend(side, tmp_path / "files")
        seed(files_of(side))
        for _name, step in LOOKS[-30:] + CHANGES:
            side.send(step(side))
        side.send(get("/api/files", extra=f"Jarvis-Request: {page}\r\n")(side))
        assert wait_until(lambda: page in log_text())
    for private in ("notes.txt", "gone too", "outside", "made"):
        assert private not in log_text()
    held("all", alike_lines(side))


SAVE = {"path": "edit.txt", "content": "after\n", "revision": "NOW"}
EACH: list[tuple[str, Step]] = [
    ("list", get("/api/files", "tester")),
    ("read", get("/api/file?path=notes.txt", "tester")),
    ("take", get("/api/download?path=notes.txt", "tester")),
    ("save", change("save", SAVE)),
    ("save nothing", change("save", {})),
    ("create", change("create", {"path": "made", "content": "x"})),
    ("rename", change("rename", {"path": "move.txt", "name": "x", "revision": "NOW"})),
    ("rename nothing", change("rename", {})),
    ("delete", change("delete", {"path": "gone.txt"})),
]


def test_files_without_a_workspace_are_refused_alike(side: Side) -> None:
    assert side.site.chat.sandbox is not None
    cast("Workspaces", side.site.chat.sandbox.workspaces).mounted = False
    steps = [step for step in EACH if step[0] != "save" and step[0] != "rename"]
    said = [alike_as_before(side, name, step) for name, step in steps]
    assert sum(" 503 " in reply for reply in said) == 5
    side.site.chat.sandbox = None
    # The program knows by now that there are workspaces: this one is just gone.
    steps = [step for step in steps if "nothing" not in step[0]]
    said = [alike_as_before(side, name, step) for name, step in steps]
    assert all(" 404 " in reply for reply in said)


def test_a_server_without_workspaces_says_so(tmp_path: Path) -> None:
    with serving(tmp_path / "site") as side:
        for name, step in EACH:
            if name not in {"save", "rename"}:
                reply = alike_as_before(side, name, step)
                assert " 404 " in reply


def test_a_file_changes_only_while_nothing_else_of_the_account_runs(
    side: Side,
) -> None:
    changes = [step for step in EACH if step[0] in {"save", "create", "rename", "delete"}]
    before = below(files_of(side))
    with contextlib.ExitStack() as held:
        held.enter_context(side.site.chat.workspace_change(side.kept["tester profile"]))
        for name, step in changes:
            assert " 409 " in alike_as_before(side, f"busy: {name}", step)
        look = get("/api/file?path=edit.txt", "tester")
        assert " 200 " in alike_as_before(side, "a look", look)
    assert below(files_of(side)) == before
    for name, step in changes:
        assert " 200 " in alike_as_before(side, name, step)
    assert not side.site.chat.holds(side.kept["tester profile"])


def test_the_workspace_is_kept_until_a_change_is_made(tmp_path: Path) -> None:
    with serving(tmp_path / "state") as side:
        lend(side, tmp_path / "files")
        seed(files_of(side))
        profile = side.kept["tester profile"]
        create = change("create", {"path": "made", "content": "x"})
        said: list[str] = []
        request = threading.Thread(target=lambda: said.append(words(side, create)))
        usage = side.site.root / "usage.sqlite3"
        with contextlib.closing(sqlite3.connect(usage, isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")  # the upload cannot be counted yet
            request.start()
            assert wait_until(lambda: side.site.chat.holds(profile))
            for _ in range(20):
                assert side.site.chat.holds(profile)
                time.sleep(0.01)
            assert " 409 " in words(side, change("delete", {"path": "gone.txt"}))
            assert not (files_of(side) / "made").exists()
            db.execute("ROLLBACK")
        request.join(8)
        assert " 200 " in said[0]
        assert (files_of(side) / "made").exists()
        assert not side.site.chat.holds(profile)


def test_a_name_that_is_no_text_is_listed_with_a_mark_in_it(side: Side) -> None:
    """A page cannot ask for the file either way: Python's half of a letter is in no address."""
    now = words(side, get("/api/files?path=odd", "tester"))
    assert "\\ufffd.txt" in now
    held("all", now)


def test_a_folder_of_any_depth_is_deleted_whole(side: Side) -> None:
    folder = os.open(files_of(side), os.O_RDONLY)
    for _ in range(600):
        os.mkdir("d", dir_fd=folder)
        below = os.open("d", os.O_RDONLY, dir_fd=folder)
        os.close(folder)
        folder = below
    os.close(folder)
    delete = change("delete", {"path": "d", "recursive": True})
    assert " 200 " in alike_as_before(side, "delete", delete)
    assert not (files_of(side) / "d").exists()


def test_the_hour_has_a_limit_on_both(
    side: Side,
) -> None:
    now = time.time()
    usage: UsageStore = side.site.usage_store()
    most = usage.limits
    profile = side.kept["tester profile"]
    usage.record_transfer(profile, "upload", most.upload_bytes_per_hour - 5020)
    usage.record_transfer(profile, "download", most.download_bytes_per_hour - 20)
    assert time.time() - now < 30
    steps = [
        ("ask", get("/api/download?path=notes.txt&check=1", "tester")),
        ("take", get("/api/download?path=notes.txt", "tester")),
        ("ask for much", get("/api/download?path=full.txt&check=1", "tester")),
        ("take much", get("/api/download?path=full.txt", "tester")),
        ("go to much", get("/api/download?path=full.txt", "tester", extra=NAVIGATE)),
        ("read much", get("/api/file?path=full.txt", "tester")),
        ("read none", get("/api/file?path=empty", "tester")),
        ("create much", change("create", {"path": "made", "content": "x" * 9000})),
        ("save much", change("save", {**SAVE, "content": "x" * 9000})),
        ("delete", change("delete", {"path": "gone.txt"})),
        ("use", get("/api/usage", "tester")),
        ("the owner", get("/api/download?path=notes.txt", "owner")),
    ]
    said = {name: alike_as_before(side, name, step) for name, step in steps}
    limited = {name for name, reply in said.items() if " 429 " in reply}
    assert limited == {"ask for much", "take much", "read much", "create much", "save much"}


def test_a_large_body_is_read_for_an_account_alone(side: Side) -> None:
    large = {"path": "made", "content": "x" * MAX_BODY}
    for who, status in (("", " 401 "), ("second", " 403 ")):  # who has not accepted the terms
        create = change("create", large, who)
        assert status in alike_as_before(side, f"create as {who}", create)
    maintenance.switch(side.site.root, closed=True)
    create = change("create", large)
    assert " 503 " in alike_as_before(side, "create while closed", create)
    maintenance.switch(side.site.root, closed=False)
    for name, most in (("save", MAX_EDIT_BODY), ("create", MAX_DOCUMENT_BODY)):
        head = f"Content-Type: application/json\r\nContent-Length: {most + 1}\r\n"
        step = post(f"/api/files/{name}", "{}", "tester")

        def over(side: Side, step: Step = step, head: str = head) -> str:
            return re.sub(r"Content-Type: [^\r]+\r\nContent-Length: \d+\r\n", head, step(side))

        assert " 400 " in alike_as_before(side, f"too large to {name}", over)


def _opened(side: Side, step: Step) -> tuple[socket.socket, bytes]:
    """Ask, and take no more than the head of the reply."""
    client = socket.socket()
    client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    client.settimeout(8)
    client.connect(("127.0.0.1", side.port))
    client.sendall(step(side).encode())
    head = b""
    while b"\r\n\r\n" not in head:
        part = client.recv(256)
        assert part
        head += part
    return client, head


def test_an_account_takes_one_large_download_at_a_time(
    side: Side,
) -> None:
    large, small = (get(f"/api/download?path={name}", "tester") for name in ("huge", "notes.txt"))
    ask = get("/api/download?path=huge&check=1", "tester")
    with (files_of(side) / "huge").open("wb") as file:
        file.truncate(workspace_api.MAX_DOWNLOAD_BYTES + 1)
    assert " 200 " in words(side, ask)  # asking keeps no place
    client, _ = _opened(side, large)
    with client:
        for step in (large, ask):
            assert " 429 " in words(side, step)
        assert " 200 " in words(side, small)
        # A computer of the account downloads through the Python server, and counts with it.
        assert not workspace_api.LARGE.take(side.kept["tester profile"])
    assert wait_until(lambda side=side: " 200 " in words(side, ask))


def test_a_download_that_cannot_end_is_cut_short(side: Side) -> None:
    file = files_of(side) / "huge"
    with file.open("wb") as made:
        made.truncate(20_000_000)
    client, head = _opened(side, get("/api/download?path=huge", "tester"))
    assert head.startswith(b"HTTP/1.1 200 ")
    assert b"\r\nContent-Length: 20000000\r\n" in head
    with client:
        os.truncate(file, 1000)
        taken = 0
        with contextlib.suppress(ConnectionError):
            while part := client.recv(1 << 20):
                taken += len(part)
    assert taken < 20_000_000


def test_a_download_is_logged_once_it_is_over(tmp_path: Path) -> None:
    with serving(tmp_path / "state") as side:
        lend(side, tmp_path / "files")
        with (files_of(side) / "huge").open("wb") as file:
            file.truncate(20_000_000)
        client, _ = _opened(side, get("/api/download?path=huge", "tester"))
        with client:
            time.sleep(0.3)
            assert not told()
        assert wait_until(lambda: bool(told()))
        (line,) = told()
    assert (line["route"], line["status"], line["outcome"]) == ("/api/download", 200, "ok")
    assert line["duration_ms"] >= 300


def test_neither_follows_a_workspace_that_became_a_link(side: Side) -> None:
    folder = files_of(side)
    for name in ("Sub", "drop"):
        moved = folder.parent / f"moved {name}"
        (folder / name).rename(moved)
        (folder / name).symlink_to(moved)
    steps = [
        ("list", get("/api/files?path=Sub", "tester")),
        ("count", get("/api/files?path=Sub&totals=1", "tester")),
        ("read", get("/api/file?path=Sub/app.py", "tester")),
        ("take", get("/api/download?path=Sub/app.py", "tester")),
        ("take all", get("/api/download?path=Sub&format=zip", "tester")),
        ("save", change("save", {"path": "Sub/app.py", "content": "x", "revision": "NOW"})),
        ("create", change("create", {"path": "Sub/made", "content": "x"})),
        ("rename", change("rename", {"path": "Sub/app.py", "name": "x", "revision": "NOW"})),
        ("delete", change("delete", {"path": "Sub/app.py"})),
        ("delete all", change("delete", {"path": "Sub/deeper", "recursive": True})),
    ]
    outside = below(files_of(side).parent / "moved Sub")
    for name, step in steps:
        assert " 200 " not in alike_as_before(side, name, step)
    gone = change("delete", {"path": "drop", "recursive": True})
    alike_as_before(side, "delete the link", gone)
    assert below(files_of(side).parent / "moved Sub") == outside
    assert (files_of(side).parent / "moved drop" / "a.txt").exists()
