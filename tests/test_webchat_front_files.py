"""Workspace files through the Rust program: what is listed, read, changed and sent is the same."""

import base64
import contextlib
import hashlib
import io
import logging
import os
import re
import socket
import sqlite3
import threading
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest
from front_program import needs_program
from front_sides import (
    Line,
    Side,
    Step,
    alike,
    alike_lines,
    both,
    get,
    kept_files,
    post,
    serving,
    told,
)
from waiting import wait_until

from jarvis import logfiles
from jarvis_host.webchat import maintenance, workspace_api
from jarvis_host.webchat.server import MAX_BODY, MAX_DOCUMENT_BODY, MAX_EDIT_BODY
from jarvis_host.webchat.workspaces import WorkspaceError, file_revision

if TYPE_CHECKING:
    from collections import Counter
    from collections.abc import Generator, Mapping

    from jarvis_host.webchat.sandbox import Sandbox
    from jarvis_host.webchat.usage import UsageStore

pytestmark = needs_program
STAMP = 1_766_000_001
HANDED_ON = "handed on: "


@dataclass
class Workspaces:
    """Folders that stand in for the mounted disks of the accounts."""

    root: Path
    mounted: bool = True
    asked: list[str] = field(default_factory=list[str])

    def mount(self, profile: str) -> Path:
        self.asked.append(profile)
        if not self.mounted:
            raise WorkspaceError
        folder = self.root / profile
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    @staticmethod
    def used(_profile: str) -> int:
        return 4096


@dataclass
class Box:
    """A sandbox, as far as the files need one."""

    workspaces: Workspaces


def _lend(side: Side, folder: Path) -> Workspaces:
    workspaces = Workspaces(folder)
    side.site.chat.sandbox = cast("Sandbox", Box(workspaces))
    return workspaces


def _files(side: Side, who: str = "tester") -> Path:
    assert side.site.chat.sandbox is not None
    return side.site.chat.sandbox.workspaces.mount(side.kept[f"{who} profile"])


WIDE = "Grüße, 世界\n".encode("utf-16")
FILES: dict[str, bytes] = {
    "notes.txt": b"hello\r\nworld\n",
    "empty": b"",
    "Sub/app.py": "print('é')\n".encode(),
    "Sub/deeper/data.json": b"{}\n" * 1000,
    "Sub/deeper/also.txt": b"x",
    "bin.dat": bytes(range(256)) * 8,
    "late-null.txt": b"a" * 9000 + b"\0",
    "wide.txt": WIDE,
    "wide-big.txt": b"\xfe\xff" + "é".encode("utf-16-be") * 3,
    "wide-odd.txt": WIDE + b"x",
    "wide-cut.txt": b"\xff\xfe" + "𝄞".encode("utf-16-le") * 40_000,
    "wide-32.txt": "x".encode("utf-32"),
    "marked.txt": b"\xef\xbb\xbfmarked",
    "latin.txt": b"caf\xe9 \xff\xe2\x82",
    "full.txt": b"x" * 131_072,
    "long.txt": b"a" + "é".encode() * 70_000,
    "Ünï cödé 世界.md": "é".encode(),
    "e\u0301.md": b"decomposed",
    ".hidden/.env": b"A=1",
    "a:b.txt": b"colon",
    "a\\b.txt": b"backslash",
    "%41 b+c&d#e.txt": b"marks",
    "lost+found/found.txt": b"found",
    "artifacts/kept.html": b"<p>",
    "deep/" + "d/" * 24 + "end.txt": b"deep",
    "script.sh": b"#!/bin/sh\n",
    "kept.txt": b"read only",
    "old.txt": b"old",
    "new-year.txt": b"later",
    "drop/a.txt": b"a",
    "drop/b/c.txt": b"c",
    "gone.txt": b"gone",
    "gone too.txt": b"gone",
    "move.txt": b"move",
    "taken.txt": b"taken",
    "twice.txt": b"two names",
    "edit.txt": b"before\n",
    "swap.txt": b"before\n",
} | {f"many/{number:03}.txt": b"" for number in range(205)}


def _seed(folder: Path) -> None:
    for name, content in FILES.items():
        file = folder / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content)
        os.utime(file, (STAMP, STAMP))
    (folder / "script.sh").chmod(0o755)
    (folder / "kept.txt").chmod(0o444)
    (folder / "edit.txt").chmod(0o640)
    os.utime(folder / "old.txt", (5, 5))
    os.utime(folder / "new-year.txt", (6_000_000_000, 6_000_000_000))
    (folder / "second name.txt").hardlink_to(folder / "twice.txt")
    outside = folder.parent / "outside"
    outside.mkdir(exist_ok=True)
    (outside / "secret.txt").write_text("top secret")
    (folder / "link").symlink_to(outside / "secret.txt")
    (folder / "links").symlink_to(outside)
    (folder / "Sub" / "inner").symlink_to("app.py")
    os.mkfifo(folder / "pipe")
    odd = folder / "odd"
    odd.mkdir()
    (odd / "plain.txt").write_text("plain")
    (Path(os.fsdecode(os.fsencode(odd) + b"/\xff.txt"))).write_bytes(b"odd")
    for path, _, _ in os.walk(folder, topdown=False):
        os.utime(path, (STAMP, STAMP))


def _below(folder: Path) -> dict[str, str]:
    """Return everything in a folder: what it is, who may read it, and what it holds."""
    found: dict[str, str] = {}
    for path in sorted(folder.rglob("*")):
        info = path.lstat()
        if path.is_symlink():
            holds = "a link"
        elif path.is_file():
            holds = hashlib.sha256(path.read_bytes()).hexdigest()
        else:
            holds = ""
        found[os.fsencode(path.relative_to(folder)).decode("latin-1")] = (
            f"{info.st_mode:o} {info.st_nlink} {holds}"
        )
    return found


@pytest.fixture
def sides(tmp_path: Path) -> Generator[tuple[Side, Side]]:
    with both(tmp_path) as servers:
        for side, name in zip(servers, ("python files", "rust files"), strict=True):
            _lend(side, tmp_path / name)
            _seed(_files(side))
            side.site.computers().prepare()  # as the program has it done when it starts
        yield servers


def change(path: str, body: Mapping[str, object], who: str = "tester", *, extra: str = "") -> Step:
    """Ask for a change; "NOW" as the revision is the one its file has at that moment."""

    def step(side: Side) -> str:
        sent = dict(body)
        if sent.get("revision") == "NOW":
            sent["revision"] = file_revision((_files(side) / str(body["path"])).lstat())
        return post(f"/api/files/{path}", sent, who, extra=extra)(side)

    return step


def _reply(side: Side, request: str) -> tuple[str, bytes]:
    """Send a request, and return the head and the body of the reply, its chunks put together."""
    head, _, body = side.send(request).partition(b"\r\n\r\n")
    if b"\r\nTransfer-Encoding: chunked" in head:
        whole, left = b"", body
        while True:
            size, _, left = left.partition(b"\r\n")
            if not (length := int(size, 16)):
                assert left == b"\r\n"
                break
            whole += left[:length]
            assert left[length : length + 2] == b"\r\n"
            left = left[length + 2 :]
        body = whole
    elif found := re.search(rb"\r\nContent-Length: (\d+)", head):
        assert len(body) == int(found[1])
    return head.decode("latin-1"), body


def _unzipped(body: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        assert archive.testzip() is None
        return repr(
            [
                (
                    one.filename,
                    one.date_time,
                    one.external_attr,
                    one.compress_type,
                    one.file_size,
                    hashlib.sha256(archive.read(one)).hexdigest(),
                )
                for one in archive.infolist()
            ]
        )


def _words(side: Side, step: Step) -> str:
    head, body = _reply(side, step(side))
    if "\r\nContent-Type: application/zip" in head:
        said = _unzipped(body)
    elif "\r\nContent-Type: application/json" in head:
        said = re.sub(r'"revision": "[0-9a-f]{64}"', "REVISION", body.decode())
    else:
        said = body.decode("latin-1")
    head = re.sub(r"\r\nContent-Length: \d+", "", head)  # a time may have a digit less
    return alike(f"{head}\r\n\r\n{said}")


def _alike_on_both(sides: tuple[Side, Side], name: str, step: Step, *, handed_on: bool) -> str:
    before = len(sides[1].handed_on)
    python, rust = (_words(side, step) for side in sides)
    assert rust == python, name
    assert python.startswith("HTTP/1.1 "), name
    assert (len(sides[1].handed_on) > before) == handed_on, name
    return python


def _text(words: bytes) -> str:
    return base64.b64encode(words).decode()


FOLDERS = (
    "",
    "Sub",
    "Sub/deeper",
    "Sub/",
    "/Sub",
    "Sub//deeper",
    "Sub/../Sub",
    ".",
    "..",
    "./Sub",
    ".hidden",
    "many",
    "links",
    "link",
    "notes.txt",
    "pipe",
    "nothing",
    "lost%2Bfound",
    "artifacts",
    "deep/" + "d/" * 23 + "d",
    "a%5Cb",
    "Sub%00",
    "%FF",
    "Sub&path=Sub",
    "Sub&a&b&c=1&d=1&e=1",
    "x" * 300,
    "x/" * 40 + "x",
)
READ = [name for name in FILES if not name.startswith("many/")]
READ += ["link", "links/secret.txt", "Sub/inner", "pipe", "Sub", "", "nothing", "../outside"]
READ += ["second name.txt", "../outside/secret.txt", "Sub/../notes.txt", "/etc/passwd"]
CROSS, SAME = ("Sec-Fetch-Site: cross-site\r\n", "Sec-Fetch-Site: same-origin\r\n")
NAVIGATE = "Sec-Fetch-Mode: navigate\r\n"


def _quoted(name: str) -> str:
    return "".join(f"%{byte:02X}" for byte in name.encode())


LOOKS: list[tuple[str, Step]] = [
    *((f"list {path}", get(f"/api/files?path={path}", "tester")) for path in FOLDERS),
    *((f"count {path}", get(f"/api/files?path={path}&totals=1", "tester")) for path in FOLDERS),
    ("list all", get("/api/files", "tester")),
    ("do not count", get("/api/files?totals=2", "tester")),
    ("count twice", get("/api/files?totals=1&totals=1", "tester")),
    ("list for a page", get("/api/files?path=nothing", "tester", extra=NAVIGATE)),
    (HANDED_ON + "a name that is no text", get("/api/files?path=odd", "tester")),
    ("list another's", get("/api/files", "owner")),
    ("list as a stranger", get("/api/files")),
    ("list before the terms", get("/api/files", "second")),
    *((f"read {name!r}", get(f"/api/file?path={_quoted(name)}", "tester")) for name in READ),
    ("read nothing", get("/api/file", "tester")),
    ("read another's", get("/api/file?path=notes.txt", "owner")),
    ("read as a stranger", get("/api/file?path=notes.txt")),
    *((f"take {name!r}", get(f"/api/download?path={_quoted(name)}", "tester")) for name in READ),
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
OLD = "0" * 64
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
                    "content": _text(b"\0\xff"),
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
            "create", {"path": "larger", "content": _text(b"xyz" * 700_000), "encoding": "base64"}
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
    (HANDED_ON + "no JSON", post("/api/files/create", "{", "tester")),
    (HANDED_ON + "no object", post("/api/files/save", "[]", "tester")),
    (HANDED_ON + "half a letter", post("/api/files/create", '{"path": "\\ud800"}', "tester")),
    ("the list after it", get("/api/files", "tester")),
    ("the use after it", get("/api/usage", "tester")),
]


def _all(sides: tuple[Side, Side], steps: list[tuple[str, Step]]) -> None:
    assert len(dict(steps)) == len(steps)
    for name, step in steps:
        _alike_on_both(sides, name, step, handed_on=name.startswith(HANDED_ON))


def test_every_look_at_the_files_is_the_same_on_both(sides: tuple[Side, Side]) -> None:
    before = [_below(_files(side)) for side in sides]
    _all(sides, LOOKS)
    assert [_below(_files(side)) for side in sides] == before
    python, rust = (kept_files(side.site.root) for side in sides)
    assert rust == python


def test_every_change_to_the_files_is_the_same_on_both(sides: tuple[Side, Side]) -> None:
    _all(sides, CHANGES)
    python, rust = (_below(_files(side).parent) for side in sides)
    names = [
        {name.replace(side.kept[f"{who} profile"], who): kept for name, kept in found.items()}
        for side, found in zip(sides, (python, rust), strict=True)
        for who in ("tester",)
    ]
    assert names[1] == names[0]
    assert "tester/new/folders/here/file.bin" in names[1]
    assert not [name for name in names[1] if ".jarvis-update" in name]
    python, rust = (kept_files(side.site.root) for side in sides)
    assert rust == python


def test_both_servers_log_the_same_of_each_step_with_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(caplog.handler, "formatter", logfiles.JsonFormatter("web"))
    caplog.set_level(logging.DEBUG)
    said: list[Counter[Line]] = []
    page = "ab" * 16
    for rust in (False, True):
        caplog.clear()
        with serving(tmp_path / str(rust), rust=rust) as side:
            _lend(side, tmp_path / f"{rust} files")
            _seed(_files(side))
            for _name, step in LOOKS[-30:] + CHANGES:
                side.send(step(side))
            side.send(get("/api/files", extra=f"Jarvis-Request: {page}\r\n")(side))
            assert wait_until(lambda: page in caplog.text)
        for private in ("notes.txt", "gone too", "outside", "made"):
            assert private not in caplog.text
        said.append(alike_lines(side, caplog))
    python, own = said
    assert own == python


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


def test_files_without_a_workspace_are_refused_alike(sides: tuple[Side, Side]) -> None:
    for side in sides:
        assert side.site.chat.sandbox is not None
        cast("Workspaces", side.site.chat.sandbox.workspaces).mounted = False
    steps = [step for step in EACH if step[0] != "save" and step[0] != "rename"]
    said = [_alike_on_both(sides, name, step, handed_on=False) for name, step in steps]
    assert sum(" 503 " in reply for reply in said) == 5
    for side in sides:
        side.site.chat.sandbox = None
    # The program knows by now that there are workspaces: this one is just gone.
    steps = [step for step in steps if "nothing" not in step[0]]
    said = [_alike_on_both(sides, name, step, handed_on=False) for name, step in steps]
    assert all(" 404 " in reply for reply in said)


def test_a_server_without_workspaces_says_so(tmp_path: Path) -> None:
    with both(tmp_path) as sides:
        for name, step in EACH:
            if name not in {"save", "rename"}:
                reply = _alike_on_both(sides, name, step, handed_on=False)
                assert " 404 " in reply


def test_a_file_changes_only_while_nothing_else_of_the_account_runs(
    sides: tuple[Side, Side],
) -> None:
    changes = [step for step in EACH if step[0] in {"save", "create", "rename", "delete"}]
    before = [_below(_files(side)) for side in sides]
    with contextlib.ExitStack() as held:
        for side in sides:
            held.enter_context(side.site.chat.workspace_change(side.kept["tester profile"]))
        for name, step in changes:
            assert " 409 " in _alike_on_both(sides, f"busy: {name}", step, handed_on=False)
        look = get("/api/file?path=edit.txt", "tester")
        assert " 200 " in _alike_on_both(sides, "a look", look, handed_on=False)
    assert [_below(_files(side)) for side in sides] == before
    for name, step in changes:
        assert " 200 " in _alike_on_both(sides, name, step, handed_on=False)
    for side in sides:
        assert not side.site.chat.holds(side.kept["tester profile"])


def test_the_workspace_is_kept_until_a_change_is_made(tmp_path: Path) -> None:
    with serving(tmp_path / "state", rust=True) as side:
        _lend(side, tmp_path / "files")
        _seed(_files(side))
        profile = side.kept["tester profile"]
        create = change("create", {"path": "made", "content": "x"})
        said: list[str] = []
        request = threading.Thread(target=lambda: said.append(_words(side, create)))
        usage = side.site.root / "usage.sqlite3"
        with contextlib.closing(sqlite3.connect(usage, isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")  # the upload cannot be counted yet
            request.start()
            assert wait_until(lambda: side.site.chat.holds(profile))
            for _ in range(20):
                assert side.site.chat.holds(profile)
                time.sleep(0.01)
            assert " 409 " in _words(side, change("delete", {"path": "gone.txt"}))
            assert not (_files(side) / "made").exists()
            db.execute("ROLLBACK")
        request.join(8)
        assert " 200 " in said[0]
        assert (_files(side) / "made").exists()
        assert not side.site.chat.holds(profile)


def test_a_folder_of_any_depth_is_deleted_whole(sides: tuple[Side, Side]) -> None:
    for side in sides:
        folder = os.open(_files(side), os.O_RDONLY)
        for _ in range(600):
            os.mkdir("d", dir_fd=folder)
            below = os.open("d", os.O_RDONLY, dir_fd=folder)
            os.close(folder)
            folder = below
        os.close(folder)
    delete = change("delete", {"path": "d", "recursive": True})
    assert " 200 " in _alike_on_both(sides, "delete", delete, handed_on=True)
    assert not any((_files(side) / "d").exists() for side in sides)


def test_a_program_that_ends_gives_the_workspace_back(tmp_path: Path) -> None:
    with serving(tmp_path / "state", rust=True) as side:
        workspaces = _lend(side, tmp_path / "files")
        _seed(_files(side))
        profile = side.kept["tester profile"]
        reached, on = threading.Event(), threading.Event()
        mount = workspaces.mount

        def slow(who: str) -> Path:
            reached.set()
            on.wait(5)
            return mount(who)

        workspaces.mount = slow  # ty: ignore[invalid-assignment] - for this test alone
        request = change("create", {"path": "made", "content": "x"})(side)
        with socket.create_connection(("127.0.0.1", side.port), timeout=8) as client:
            client.sendall(request.encode())
            assert reached.wait(5)
            assert side.site.chat.holds(profile)
            assert side.front is not None
            os.kill(side.front.pid, 9)
            on.set()
            assert wait_until(lambda: not side.site.chat.holds(profile))
        assert not (workspaces.root / profile / "made").exists()


def test_the_hour_has_a_limit_on_both(
    sides: tuple[Side, Side],
) -> None:
    now = time.time()
    for side in sides:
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
    said = {name: _alike_on_both(sides, name, step, handed_on=False) for name, step in steps}
    limited = {name for name, reply in said.items() if " 429 " in reply}
    assert limited == {"ask for much", "take much", "read much", "create much", "save much"}


def test_a_large_body_is_read_for_an_account_alone(sides: tuple[Side, Side]) -> None:
    large = {"path": "made", "content": "x" * MAX_BODY}
    for who, status in (("", " 401 "), ("second", " 403 ")):  # who has not accepted the terms
        create = change("create", large, who)
        assert status in _alike_on_both(sides, f"create as {who}", create, handed_on=True)
    for side in sides:
        maintenance.switch(side.site.root, closed=True)
    create = change("create", large)
    assert " 503 " in _alike_on_both(sides, "create while closed", create, handed_on=True)
    for side in sides:
        maintenance.switch(side.site.root, closed=False)
    for name, most in (("save", MAX_EDIT_BODY), ("create", MAX_DOCUMENT_BODY)):
        head = f"Content-Type: application/json\r\nContent-Length: {most + 1}\r\n"
        step = post(f"/api/files/{name}", "{}", "tester")

        def over(side: Side, step: Step = step, head: str = head) -> str:
            return re.sub(r"Content-Type: [^\r]+\r\nContent-Length: \d+\r\n", head, step(side))

        assert " 400 " in _alike_on_both(sides, f"too large to {name}", over, handed_on=True)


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
    sides: tuple[Side, Side],
) -> None:
    large, small = (get(f"/api/download?path={name}", "tester") for name in ("huge", "notes.txt"))
    ask = get("/api/download?path=huge&check=1", "tester")
    for side in sides:
        with (_files(side) / "huge").open("wb") as file:
            file.truncate(workspace_api.MAX_DOWNLOAD_BYTES + 1)
        assert " 200 " in _words(side, ask)  # asking keeps no place
        client, _ = _opened(side, large)
        with client:
            for step in (large, ask):
                assert " 429 " in _words(side, step)
            assert " 200 " in _words(side, small)
            # A computer of the account downloads through the Python server, and counts with it.
            assert not workspace_api.LARGE.take(side.kept["tester profile"])
        assert wait_until(lambda side=side: " 200 " in _words(side, ask))


def test_a_download_that_cannot_end_is_cut_short(sides: tuple[Side, Side]) -> None:
    for side in sides:
        file = _files(side) / "huge"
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


def test_a_download_is_logged_once_it_is_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(caplog.handler, "formatter", logfiles.JsonFormatter("web"))
    caplog.set_level(logging.DEBUG)
    with serving(tmp_path / "state", rust=True) as side:
        _lend(side, tmp_path / "files")
        with (_files(side) / "huge").open("wb") as file:
            file.truncate(20_000_000)
        client, _ = _opened(side, get("/api/download?path=huge", "tester"))
        with client:
            time.sleep(0.3)
            assert not told(caplog)
        assert wait_until(lambda: told(caplog))
        (line,) = told(caplog)
    assert (line["route"], line["status"], line["outcome"]) == ("/api/download", 200, "ok")
    assert line["duration_ms"] >= 300


def test_neither_follows_a_workspace_that_became_a_link(sides: tuple[Side, Side]) -> None:
    for side in sides:
        folder = _files(side)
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
    outside = [_below(_files(side).parent / "moved Sub") for side in sides]
    for name, step in steps:
        assert " 200 " not in _alike_on_both(sides, name, step, handed_on=False)
    gone = change("delete", {"path": "drop", "recursive": True})
    _alike_on_both(sides, "delete the link", gone, handed_on=False)
    assert [_below(_files(side).parent / "moved Sub") for side in sides] == outside
    assert all((_files(side).parent / "moved drop" / "a.txt").exists() for side in sides)
