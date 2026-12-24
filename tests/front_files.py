"""Workspaces with the same made-up files on two servers, for tests that compare them."""

import base64
import hashlib
import io
import os
import re
import sqlite3
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest
from front_sides import Side, Step, alike, get, post
from frozen import held
from waiting import wait_until

from jarvis_host.webchat.workspaces import WorkspaceError

if TYPE_CHECKING:
    from collections.abc import Generator

    from web_site import Artifacts

    from jarvis_host.webchat.engine import EngineSandbox


STAMP = 1_766_000_001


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


def lend(side: Side, folder: Path) -> Workspaces:
    """Give a server workspaces in `folder`."""
    workspaces = Workspaces(folder)
    side.site.chat.sandbox = cast("EngineSandbox", Box(workspaces))
    return workspaces


def files_of(side: Side, who: str = "tester") -> Path:
    """Return the workspace of an account."""
    assert side.site.chat.sandbox is not None
    return side.site.chat.sandbox.workspaces.mount(side.kept[f"{who} profile"])


@contextmanager
def changing(side: Side) -> Generator[None]:
    """Keep a change of the tester's files under way: its upload cannot be counted yet."""
    create = post("/api/files/create", {"path": "meanwhile", "content": "x"}, "tester")
    other = post("/api/files/delete", {"path": "none"}, "tester")
    assert " 200 " in words(side, get("/api/usage", "tester"))  # its week has begun: no more writes
    usage = closing(sqlite3.connect(side.site.root / "usage.sqlite3", isolation_level=None))
    with ThreadPoolExecutor(1) as pool, usage as db:
        for _ in range(20):
            db.execute("BEGIN IMMEDIATE")
            made = pool.submit(words, side, create)
            try:
                if wait_until(lambda: " 409 " in words(side, other), 1):
                    yield
                    break
            finally:
                db.execute("ROLLBACK")
            # A look came first: the change is refused, but only once its upload is counted. Or the
            # change did not even arrive in that time, and is made now.
            made.result(8)
            (files_of(side) / "meanwhile").unlink(missing_ok=True)
        else:
            pytest.fail("the change never came before a look")
        assert " 200 " in made.result(8)
    (files_of(side) / "meanwhile").unlink()


def count_as_older(store: Artifacts, *, older: bool = True) -> None:
    """Make every artifact so far one from before reports were built, or none of them."""
    store.prepare()
    with closing(sqlite3.connect(store.file)) as db, db:
        db.execute("UPDATE built_since SET at = ?", (time.time() + 3600 if older else 0,))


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


def seed(folder: Path) -> None:
    """Fill a workspace with every kind of file, with links, a pipe and a name that is no text."""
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
    for file in odd.iterdir():
        os.utime(file, (STAMP, STAMP))  # a zip would tell in which two seconds it was made
    for path, _, _ in os.walk(folder, topdown=False):
        os.utime(path, (STAMP, STAMP))


def below(folder: Path) -> dict[str, str]:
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


def reply(side: Side, request: str) -> tuple[str, bytes]:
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


def unzipped(body: bytes) -> str:
    """Return what an archive holds, without the bytes that a compressor may choose."""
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


def _whichever(said: str) -> str:
    """Name the listed ones of too many files by their place.

    The first that the disk tells are listed, and each kind of disk has an order of its own.
    """
    names = re.findall(r'"name": "([^"]+)"', said)
    assert names == sorted(set(names) & {name.removeprefix("many/") for name in FILES})
    for place, name in enumerate(names):
        said = said.replace(f'"{name}"', f'"FILE {place}"').replace(f"many/{name}", f"FILE {place}")
    return said


def words(side: Side, step: Step) -> str:
    """Return the reply to a step, without what differs between two runs."""
    head, body = reply(side, step(side))
    if "\r\nContent-Type: application/zip" in head:
        said = unzipped(body)
    elif "\r\nContent-Type: application/json" in head:
        said = re.sub(r'"revision": "[0-9a-f]{64}"', "REVISION", body.decode())
    else:
        said = body.decode("latin-1")
    said = re.sub(r'("kind": "dir", "size": )\d+', r"\1OF THE DISK", said)  # each has its own
    if '"path": "many", "entries": ' in said:
        said = _whichever(said)
    head = re.sub(r"\r\nContent-Length: \d+", "", head)  # a time may have a digit less
    return alike(f"{head}\r\n\r\n{said}")


def alike_as_before(side: Side, name: object, step: Step) -> str:
    """Take a step, hold the answer to what Python's server said, and return it."""
    said = words(side, step)
    held(name, said)
    assert said.startswith("HTTP/1.1 "), name
    return said


def in_base64(words: bytes) -> str:
    """Return bytes as Base64 text."""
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


def quoted(name: str) -> str:
    """Return a name for a query, each byte of it escaped."""
    return "".join(f"%{byte:02X}" for byte in name.encode())


OLD = "0" * 64
