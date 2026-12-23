"""Making hosted sites and their releases through the Rust program: as the Python server does it."""

import json
import os
import random
import re
import signal
import sqlite3
import threading
import time
from contextlib import closing, contextmanager, nullcontext
from html.entities import html5
from typing import TYPE_CHECKING, Any, cast

import pytest
from front_files import files_of, lend
from front_program import needs_program
from front_sides import SITE, TESTER, Side, both, get, post, serving
from test_webchat_front_gateway import ask, sign_in
from waiting import wait_until

from jarvis_host.webchat import maintenance
from jarvis_host.webchat.site_build import MAX_ASSETS, collect, fingerprint
from jarvis_host.webchat.site_store import MAX_STORAGE, SAID, SiteConflictError

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping
    from pathlib import Path

    from front_files import Workspaces
    from front_sides import Step

pytestmark = needs_program
CREATE, UPDATE, DELETE = "/api/sites/create", "/api/sites/update", "/api/sites/delete"
type Sides = tuple[Side, Side]
type Tree = Mapping[str, str | bytes]


@pytest.fixture
def sides(tmp_path: Path) -> Generator[Sides]:
    with both(tmp_path) as servers:
        for side, name in zip(servers, ("python files", "rust files"), strict=True):
            lend(side, tmp_path / name)
            sign_in(side, "tester")
            side.handed_on.clear()
        yield servers


def write(side: Side, folder: str, files: Tree) -> None:
    for name, content in files.items():
        file = files_of(side) / folder / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content.encode() if isinstance(content, str) else content)


def body(reply: bytes) -> dict[str, Any]:
    return json.loads(reply.partition(b"\r\n\r\n")[2])


def rows(side: Side, sql: str) -> list[tuple[Any, ...]]:
    with closing(sqlite3.connect(side.site.site_store().db_path)) as db:
        return db.execute(sql).fetchall()


STORED = {
    "site": "SELECT rel, profile, title, visibility, created, expires FROM site ORDER BY rel",
    "head": "SELECT rel, version, previous, revision, updated FROM head JOIN site USING(site_id)"
    " ORDER BY rel",
    "asset": "SELECT rel, version, path, data FROM asset JOIN site USING(site_id) ORDER BY 1, 2, 3",
}


def plain(words: str, side: Side) -> str:
    """Take out what no two sites share: their names, and the time to the minute."""
    for (site,) in rows(side, "SELECT site_id FROM site"):
        words = words.replace(site, "SITE")
    words = words.replace(side.kept["tester profile"], "TESTER")
    words = re.sub(r"\r\n(Date|Content-Length): [^\r]+", "", words)
    now = time.time()
    return re.sub(
        r"\b1[78]\d{8}(\.\d+)?\b", lambda at: f"NOW{round((float(at[0]) - now) / 60):+}", words
    )


def same(sides: Sides, name: str, step: Step) -> str:
    """Send a step to both, hold their replies and stores together, and return Rust's reply."""
    replies = [side.send(step(side)) for side in sides]
    ours, theirs = (
        plain(reply.decode("latin-1"), side) for reply, side in zip(replies, sides, strict=True)
    )
    assert theirs == ours, name
    for table, sql in STORED.items():
        kept = [plain(repr(rows(side, sql)), side) for side in sides]
        assert kept[1] == kept[0], (name, table)
    assert sides[1].handed_on == [], name
    return replies[1].decode("latin-1")


def site_of(side: Side, folder: str) -> str:
    return next(
        row.site_id
        for row in side.site.site_store().list_for(side.kept["tester profile"])
        if row.rel == folder
    )


def update(folder: str, change: Mapping[str, object], who: str = "tester") -> Step:
    """Change the site of a folder; "NOW" as the revision is the one that it has."""

    def step(side: Side) -> str:
        site = side.site.site_store().get(site_of(side, folder))
        assert site
        sent = {"id": site.site_id, **change}
        if sent.get("revision") == "NOW":
            sent["revision"] = site.revision
        return post(UPDATE, sent, who)(side)

    return step


BUILD: Tree = {
    "index.html": '<link rel="stylesheet" href="a/s.css"><img src="a/dot.png" alt="d">'
    '<script type="module">import "./a/m.mjs"</script><a href="more.html">More</a>',
    "more.html": '<video poster="a/dot.png"></video><a href="./">Back</a>',
    "a/s.css": '@import "t.css"; i{background:url( dot.png )}',
    "a/t.css": "@font-face{src:url('f.woff2')}",
    "a/f.woff2": b"font",
    "a/dot.png": b"\x89PNG",
    "a/m.mjs": 'import {b} from "./n.js";b()',
    "a/n.js": "export function b(){}",
    "draft.html": "not for others",
    ".env": "KEY=1",
}

REQUESTS: dict[str, tuple[int, dict[str, object]]] = {
    "a folder": (200, {"path": "web"}),
    "with a title for all": (200, {"path": "web", "title": " Näme ", "visibility": "public"}),
    "a long title": (200, {"path": "web", "title": "é" * 300}),
    "a blank title": (200, {"path": "web", "title": " \x1c"}),
    "a title that is no text": (200, {"path": "web", "title": 3}),
    "for some hours": (200, {"path": "web", "ttl_hours": 1.5}),
    "no hours": (200, {"path": "web", "ttl_hours": None}),
    "a path with more marks": (200, {"path": " ./web//./ "}),
    "a folder in one": (200, {"path": "in/side"}),
    "what nobody knows": (200, {"path": "web", "action": "release", "revision": 7}),
    "no path": (400, {}),
    "a path that is no text": (400, {"path": 7}),
    "a blank path": (400, {"path": " \x1c "}),
    "the workspace itself": (400, {"path": "."}),
    "a hidden folder": (400, {"path": "web/.git"}),
    "a way out": (400, {"path": "web/../../x"}),
    "an absolute path": (200, {"path": "/web"}),
    "a backslash": (404, {"path": "web\\a"}),
    "a null": (404, {"path": "web\0"}),
    "no such folder": (404, {"path": "nothing"}),
    "a file": (404, {"path": "web/index.html"}),
    "a folder of the disk": (404, {"path": "lost+found"}),
    "a very long path": (404, {"path": "x/" * 3000}),
    "a link to a folder": (404, {"path": "linked"}),
    "an odd visibility": (400, {"path": "web", "visibility": "secret"}),
    "no visibility": (400, {"path": "web", "visibility": None}),
    "too long": (400, {"path": "web", "ttl_hours": 73}),
    "hours that are true": (400, {"path": "web", "ttl_hours": True}),
    "without a page": (400, {"path": "in"}),
    "an empty page": (400, {"path": "empty"}),
    "another build": (409, {"path": "web", "build": "0" * 64}),
    "a build that is no text": (409, {"path": "web", "build": None}),
}


@pytest.mark.parametrize("asks", ["page", "computer"])
def test_a_request_for_a_site_is_answered_the_same(sides: Sides, asks: str) -> None:
    for side in sides:
        write(side, "web", BUILD)
        write(side, "in/side", {"index.html": "in"})
        write(side, "empty", {"index.html": ""})
        write(side, "lost+found", {"index.html": "found"})
        (files_of(side) / "linked").symlink_to("web")
    for name, (status, sent) in REQUESTS.items():
        step = post(CREATE, sent, "tester")
        if asks == "computer":
            step = ask("/gateway/v1/sites/create", sent)
        reply = same(sides, name, step)
        assert f" {status} " in reply, name
        if status == 200:
            url = json.loads(reply.partition("\r\n\r\n")[2])["site"]["url"]
            assert url.startswith(f"{SITE}/sites/" if asks == "computer" else "/sites/")
            same(
                sides,
                name,
                lambda side: post(
                    DELETE, {"id": rows(side, "SELECT site_id FROM site")[0][0]}, "tester"
                )(side),
            )
    assert " 401 " in same(sides, "nobody", post(CREATE, {"path": "web"}))
    assert " 403 " in same(sides, "without the terms", post(CREATE, {"path": "web"}, "second"))
    assert " 404 " in same(sides, "another's folder", post(CREATE, {"path": "web"}, "owner"))
    stranger = ask("/gateway/v1/sites/create", {"path": "web"}, bearer="Bearer x")
    assert all(b" 401 " in side.send(stranger(side))[:15] for side in sides)


def test_releases_follow_each_other(sides: Sides) -> None:
    """The one before stays for a way back, and what cannot be built changes nothing."""

    def shown() -> str:
        return same(
            sides, "its page", lambda side: get(f"/sites/{site_of(side, 'web')}/", "tester")(side)
        )

    def released(name: str, status: int, **change: object) -> None:
        reply = same(sides, name, update("web", {"action": "release", **change}))
        assert f" {status} " in reply, name

    for side in sides:
        write(side, "web", BUILD)
    assert (
        "data:text/css;base64," in same(sides, "made", post(CREATE, {"path": "web"}, "tester"))
        or shown()
    )
    for side in sides:
        write(side, "web", {"index.html": "second"})
    assert "second" not in shown()
    released("another revision", 409, revision=9)
    released("two things", 400, title="Other")
    released("another build", 409, build="0" * 64)
    released("the second", 200, revision="NOW")
    assert shown().endswith("second")
    build = fingerprint(collect(files_of(sides[1]), "web"))
    released("the same again, as it was checked", 200, build=build, ttl_hours=3)
    for broken in ("<img src=none.png>", "", '<base href="/">', b"\xff"):
        for side in sides:
            write(side, "web", {"index.html": broken})
        released(f"broken: {broken!r}", 400)
        assert shown().endswith("second")
    for side in sides:
        write(side, "web", {"index.html": "third"})
    released("the third", 200)
    assert " 200 " in same(sides, "back", update("web", {"action": "rollback"}))
    assert shown().endswith("second")
    for side in sides:
        with closing(sqlite3.connect(side.site.site_store().db_path)) as db, db:
            db.execute("UPDATE site SET expires = 1700000000")
    assert " 404 " in shown()
    released("after its time", 200)
    assert shown().endswith("third")
    for name, sent in {
        "the same site": {"path": "web"},
        "another title": {"path": "web", "title": "Other"},
        "for all": {"path": "web", "visibility": "public"},
        "a first one": {"path": "web", "build": fingerprint(collect(files_of(sides[1]), "web"))},
    }.items():
        same(sides, name, post(CREATE, sent, "tester"))
    assert " 404 " in same(sides, "another's", update("web", {"action": "release"}, "owner"))


def test_no_release_while_they_are_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with both(tmp_path) as sides:
        for side, name in zip(sides, ("python files", "rust files"), strict=True):
            lend(side, tmp_path / name)
            write(side, "web", {"index.html": "first"})
            side.handed_on.clear()
        assert " 200 " in same(sides, "made", post(CREATE, {"path": "web"}, "tester"))
        for side in sides:
            _workspaces(side).mounted = False
        same(sides, "no disk", post(CREATE, {"path": "web"}, "tester"))
        assert SAID["unavailable"] in same(sides, "no disk", update("web", {"action": "release"}))
    monkeypatch.setenv("JARVIS_DISABLE_SITE_RELEASES", "1")
    with both(tmp_path / "off") as sides:
        for side, name in zip(sides, ("python off", "rust off"), strict=True):
            lend(side, tmp_path / name)
            write(side, "web", {"index.html": "first"})
            side.site.site_store().create(
                profile=side.kept["tester profile"],
                rel="web",
                title="w",
                visibility="private",
                files={"index.html": b"x"},
            )
            side.handed_on.clear()
        assert SAID["disabled"] in same(sides, "made", post(CREATE, {"path": "web"}, "tester"))
        assert SAID["disabled"] in same(sides, "again", update("web", {"action": "release"}))


def _odd_pages() -> Generator[str]:
    """Pages that a reader of HTML may take in more than one way."""
    names = [name for name in html5 if name.isascii()]
    for start in range(0, len(names), 400):
        yield "".join(f"<i style='--a:\"&{name}\"' >" for name in names[start : start + 400])
        yield "".join(
            f"<i style='--a:\"&{name.rstrip(';')}=&{name.rstrip(';')}1\"'>"
            for name in names[start : start + 400]
        )
    numbers = [
        0,
        9,
        13,
        38,
        46,
        0x7F,
        *range(0x80, 0xA0),
        0xD800,
        0xFDD0,
        0xFFFE,
        0x10FFFF,
        0x110000,
    ]
    yield "".join(f"<i style='--a:&#{n};&#x{n:x};&#X{n:X}g&#{n}=&#{n}a'>" for n in numbers)
    yield f"<i style='&#{'0' * 4297}65;'>"
    yield f"<i alt='&#{'0' * 4299}65;'>"
    for tag in (
        "<img src=dot.png>",
        "<IMG SRC='dot.png'/>",
        "<img/src=dot.png/>",
        "<img src = dot.png >",
        "<img src= 'dot.png>",
        "<img src='dot.png' src=none.png>",
        "<img src=none.png src=dot.png>",
        '<img alt="a"src="dot.png">',
        "<img =src=dot.png>",
        "<img a'src=dot.png>",
        "<img src=dot.png",
        '<img alt=">" src="dot.png">',
        "<img srcset='dot.png 1x,, dot.png  2x' src>",
        "<img src=''>",
        "<!--><img src=dot.png>-->",
        "<!---><img src=dot.png>",
        "<!-- --!><img src=dot.png>",
        "<!-----><img src=dot.png>",
        "<!-- <img src=none.png>",
        "<!x><img src=dot.png>",
        "<![CDATA[><img src=none.png>]]><img src=dot.png>",
        "<?x <img src=none.png><img src=dot.png>",
        "</ <img src=none.png><img src=dot.png>",
        "</p a='<img src=none.png>'><img src=dot.png>",
        "<script>'<img src=none.png>'</script ><img src=dot.png>",
        "<script/><img src=dot.png>",
        "<script></scripts><img src=none.png></script><img src=dot.png>",
        "<script>import 'dot.png'",
        "<style>i{background:URL('dot.png')}</STYLE/x><img src=dot.png>",
        "<style>@\u0131mport 'dot.png'",
        "<title><img src=none.png></title><img src=dot.png>",
        "<textarea><img src=none.png>",
        "<plaintext><img src=none.png>",
        "<xmp/><img src=dot.png>",
        "<lin\u212a rel=icon href=dot.png>",
        "<link href=none.png><link rel=icon href=dot.png>",
        "<link rel='icon x' href=none.png src=dot.png>",
        "<a href=?x#y><a href=#x><a href='//h/x'><a href='mailto:a'>",
        "<a href='dot.png'>",
        "<a href='none/'>",
        "<img src='%64ot.png?v=1#x'>",
        "<img src='q/../dot.png'>",
        "<img src='../web/dot.png'>",
        "<img src='&#100;ot&period;png'>",
        "<img src='data:image/png;base64,AA=='>",
        "<img src='\\dot.png'>",
        "<img src='.git/dot.png'>",
        "<img src='//[x/dot.png'>",
        "<img src='\tdot.png '>",
        "<img src='/dot.png'>",
        "<script>prefetch(1);a.fetching()</script>",
        "<script>fetch (1)</script>",
        "<script>a.fetch(1)</script>",
        "<script>\u00b2from 'none.js'; \u0301from 'dot.png'</script>",
        "<form action=''><form>",
        "<form action=x>",
        "<img src=page.pdf>",
        "<a href=page.pdf>",
        "<img src=notes.txt>",
        "<img src=client_secret.json>",
        "<a href='id_rsa.html'>",
        "<script src=loop.js></script>",
        "<video poster=dot.png src=dot.png>",
        "\ufeff<img src=dot.png>\r\n<img\nsrc=dot.png\x00>",
        "<img alt='\u00e9' src=dot.png>\u00e9<b>",
    ):
        yield tag
        yield f"<p>&lt;</p>{tag}<p title='a&b'>after"


def _random_pages(count: int) -> Generator[str]:
    chance = random.Random(20261223)  # ruff: ignore[suspicious-non-cryptographic-random-usage] - the same pages each time
    bits = (
        "<",
        ">",
        "</",
        "/>",
        "<!--",
        "-->",
        "--!>",
        "-",
        "'",
        '"',
        "=",
        " ",
        "\n",
        "&",
        "&amp",
        ";",
        "<img ",
        "src=",
        "href=",
        "style=",
        "dot.png",
        "s.css",
        "m.js",
        "<link rel=icon ",
        "<a ",
        "<script>",
        "</script>",
        "<style>",
        "</style>",
        "url(",
        ")",
        "import ",
        "from ",
        "x",
        "<![CDATA[",
        "]]>",
        "<title>",
        "</title>",
        "srcset=",
        ",",
        "&#46;",
    )
    for _ in range(count):
        yield "".join(chance.choices(bits, k=chance.randrange(3, 24)))


def test_a_page_is_built_the_same_whatever_is_in_it(sides: Sides) -> None:
    """Each page is stored and served byte for byte as Python would, or refused in its words."""
    beside: Tree = {
        "dot.png": b"\x89PNG",
        "page.pdf": b"%PDF",
        "notes.txt": "not for others",
        "client_secret.json": "{}",
        "id_rsa.html": "key",
        "s.css": "i{background:url(dot.png)}",
        "m.js": "import './n.js'",
        "n.js": "",
        "loop.js": "import './loop.js'",
    }
    for side in sides:
        write(side, "web", beside)
    outcomes: dict[str, int] = {}
    for page in [*_odd_pages(), *_random_pages(150)]:
        for side in sides:
            write(side, "web", {"index.html": page})
        reply = same(sides, page[:200], post(CREATE, {"path": "web"}, "tester"))
        said = json.loads(reply.partition("\r\n\r\n")[2]).get("error", "made")
        outcomes[said] = outcomes.get(said, 0) + 1
        if said == "made":
            assert " 200 " in same(
                sides,
                page[:200],
                lambda side: get(f"/sites/{site_of(side, 'web')}/", "tester")(side),
            )
            for side in sides:
                side.site.site_store().delete(site_of(side, "web"))
    assert outcomes["made"] > 100
    assert len(outcomes) >= 6


def test_files_from_elsewhere_and_secrets_stay_out(sides: Sides, tmp_path: Path) -> None:
    outside = tmp_path / "outside.css"
    outside.write_text("i{color:red}")

    def link(file: Path) -> None:
        file.symlink_to(outside)

    def folder(file: Path) -> None:
        site = file.parent.parent
        (site / "real").mkdir()
        (site / "real/s.css").write_text("x")
        file.parent.symlink_to("real")

    ways: dict[str, tuple[str, Callable[[Path], object]]] = {
        "a link": ("s.css", link),
        "a second name": ("s.css", lambda file: os.link(outside, file)),
        "a pipe": ("s.css", os.mkfifo),
        "a folder": ("s.css", lambda file: file.mkdir()),
        "a linked folder": ("a/s.css", folder),
        "nothing": ("s.css", lambda _file: None),
        "too large": (
            "s.css",
            lambda file: os.truncate(os.open(file, os.O_CREAT | os.O_WRONLY), 20 * 1024 * 1024 + 1),
        ),
        "keys": ("id_rsa.js", lambda file: file.write_text("")),
        "a login": ("id_ed25519.css", lambda file: file.write_text("")),
    }
    for at, (name, (path, make)) in enumerate(ways.items()):
        tag = f'<link rel="stylesheet" href="{path}">'
        for side in sides:
            write(side, f"web{at}", {"index.html": tag})
            make(files_of(side) / f"web{at}" / path)
        reply = same(sides, name, post(CREATE, {"path": f"web{at}"}, "tester"))
        assert " 400 " in reply, name
    for side in sides:
        many = "".join(f"<img src={at}.png>" for at in range(MAX_ASSETS))
        write(side, "many", {"index.html": many, **{f"{at}.png": b"" for at in range(MAX_ASSETS)}})
        write(side, "node_modules/.git/x", {"index.html": "x"})
    assert SAID["unsupported"] in same(sides, "many", post(CREATE, {"path": "many"}, "tester"))


def test_a_page_too_large_for_the_hour_is_no_release(sides: Sides) -> None:
    for side in sides:
        write(side, "web", {"index.html": "x" * 10})
        limit = side.site.usage_store().limits.download_bytes_per_hour
        side.site.usage_store().record_transfer(side.kept["tester profile"], "download", limit - 50)
    assert " 200 " in same(sides, "one that fits", post(CREATE, {"path": "web"}, "tester"))
    for side in sides:
        write(side, "web", {"index.html": "x" * 60})
    assert " 429 " in same(sides, "a larger one", update("web", {"action": "release"}))


@pytest.fixture
def rust(tmp_path: Path) -> Generator[Side]:
    with serving(tmp_path / "state", rust=True) as side:
        lend(side, tmp_path / "files")
        sign_in(side, "tester")
        write(side, "web", {"index.html": "first"})
        assert b" 200 " in side.send(post(CREATE, {"path": "web"}, "tester")(side))
        yield side
        assert not side.handed_on


def test_a_full_account_gets_no_more(rust: Side) -> None:
    store = rust.site.site_store()
    site = site_of(rust, "web")
    with closing(sqlite3.connect(store.db_path)) as db, db:
        left = MAX_STORAGE - 5 - 8  # the first release stays beside the second
        db.execute(
            "INSERT INTO site VALUES ('x', ?, 'full', '', 'private', 1, 0)",
            (rust.kept["tester profile"],),
        )
        db.execute("INSERT INTO asset VALUES ('x', 1, 'large.mp4', zeroblob(?))", (left,))
        db.execute("INSERT INTO asset VALUES (?, 9, 'older', 'goes with the next')", (site,))
    write(rust, "web", {"index.html": "a second!"})
    assert SAID["full"] in rust.send(update("web", {"action": "release"})(rust)).decode()
    assert rows(rust, "SELECT count(*) FROM asset WHERE path = 'older'") == [(1,)]
    write(rust, "web", {"index.html": "a second"})
    assert b" 200 " in rust.send(update("web", {"action": "release"})(rust))
    store.db_path.unlink()


def _workspaces(side: Side) -> Workspaces:
    assert side.site.chat.sandbox
    return cast("Workspaces", side.site.chat.sandbox.workspaces)


@contextmanager
def _held(side: Side, change: str = "") -> Generator[None]:
    """Keep the sites from being changed: a request gets no further than its last question.

    At the end `change` has happened to them.
    """
    with closing(sqlite3.connect(side.site.site_store().db_path, isolation_level=None)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE")
        try:
            yield
            db.execute(change)
        finally:
            db.execute("COMMIT" if change else "ROLLBACK")


def _pause(side: Side) -> None:
    side.site.usage_store().pause(side.kept["tester profile"], paused=True, actor="owner")


def _sign_out(side: Side) -> None:
    side.store.close(side.kept["tester"])


def _close(side: Side) -> None:
    maintenance.switch(side.site.root, closed=True)


LEAVING: dict[str, tuple[str, int, Callable[[Side], object]]] = {
    "signed out": ("page", 401, _sign_out),
    "removed": ("page", 401, lambda side: side.store.revoke_entry("google", TESTER)),
    "removed, from a computer": (
        "computer",
        401,
        lambda side: side.store.revoke_entry("google", TESTER),
    ),
    "paused": ("computer", 403, _pause),
    "maintenance": ("page", 503, _close),
    "maintenance, from a computer": ("computer", 503, _close),
}


@pytest.mark.parametrize("why", LEAVING)
@pytest.mark.parametrize("what", ["create", "release"])
def test_who_may_no_longer_gets_no_release(rust: Side, why: str, what: str) -> None:
    asks, status, leave = LEAVING[why]
    write(rust, "next", {"index.html": "next"})
    write(rust, "web", {"index.html": "second"})
    sent: dict[str, object] = {"path": "next"}
    if what == "release":
        sent = {"id": site_of(rust, "web"), "action": "release"}
    where = {"create": "create", "release": "update"}[what]
    step = post(f"/api/sites/{where}", sent, "tester")
    if asks == "computer":
        step = ask(f"/gateway/v1/sites/{where}", sent)
    before = [rows(rust, sql) for sql in STORED.values()]
    asked = _workspaces(rust).asked
    replies: list[bytes] = []
    with _held(rust):
        count = len(asked)
        thread = threading.Thread(target=lambda: replies.append(rust.send(step(rust))))
        thread.start()
        assert wait_until(lambda: len(asked) > count, 5)
        leave(rust)
    thread.join(10)
    assert f" {status} ".encode() in replies[0]
    assert [rows(rust, sql) for sql in STORED.values()] == before


@pytest.mark.parametrize(
    ("change", "status", "shown"),
    [
        ("DELETE FROM site", 400, 404),
        ("UPDATE head SET revision = revision + 1", 409, 200),
    ],
    ids=["stopped", "changed"],
)
def test_what_its_owner_does_meanwhile_stays(
    rust: Side, change: str, status: int, shown: int
) -> None:
    """A release that was being built brings no site back, and nothing over a later change."""
    write(rust, "web", {"index.html": "second"})
    page = get(f"/sites/{site_of(rust, 'web')}/", "tester")(rust)
    step = update("web", {"action": "release"})(rust)
    asked, replies = _workspaces(rust).asked, list[bytes]()
    with _held(rust, change):
        count = len(asked)
        thread = threading.Thread(target=lambda: replies.append(rust.send(step)))
        thread.start()
        assert wait_until(lambda: len(asked) > count, 5)
        time.sleep(0.1)  # it is built, and waits for the store
    thread.join(10)
    assert f" {status} ".encode() in replies[0][:15]
    seen = rust.send(page)
    assert f" {shown} ".encode() in seen[:15]
    assert seen.endswith(b"first") is (shown == 200)
    assert len(rows(rust, STORED["asset"])) == (shown == 200)


def test_a_kill_leaves_the_release_before_or_the_next(rust: Side) -> None:
    page = get(f"/sites/{site_of(rust, 'web')}/", "tester")(rust)
    names = [f"{at}.png" for at in range(8)]
    asked = _workspaces(rust).asked
    for at in range(4):  # the program is not started more often than that
        ((before,),) = rows(rust, "SELECT version FROM head")
        mark = f"<!--{at}-->"
        tags = "".join(f'<a href="{name}">' for name in names)
        pictures = dict.fromkeys(names, mark.encode() * 50_000)
        write(rust, "web", {"index.html": mark + tags, **pictures})
        request, count = update("web", {"action": "release"})(rust), len(asked)
        thread = threading.Thread(target=_lost, args=(rust, request))
        # The first never comes to its first change.
        with _held(rust) if at == 0 else nullcontext():
            thread.start()
            assert wait_until(lambda count=count: len(asked) > count, 5)
            time.sleep(0.005 * at)
            assert rust.front
            killed = rust.front.pid
            os.kill(killed, signal.SIGKILL)
            thread.join(10)
        assert wait_until(lambda killed=killed: _is_new(rust, killed), 10)
        version, shown = _whole(rust, names)
        assert version - before in ({0} if at == 0 else {0, 1})
        assert wait_until(lambda shown=shown: _lost(rust, page).endswith(shown), 10)


def _is_new(side: Side, killed: int) -> bool:
    return side.front is not None and side.front.pid != killed


def _whole(side: Side, names: list[str]) -> tuple[int, bytes]:
    """Return the release that is shown and its page, once it is found to be all of one build."""
    ((version, previous),) = rows(side, "SELECT version, previous FROM head")
    shown = dict(rows(side, "SELECT path, data FROM asset JOIN head USING(site_id, version)"))
    page = shown.pop("index.html")
    assert set(shown) == (set() if page == b"first" else set(names))
    assert all(data.startswith(page[:8]) for data in shown.values())
    kept = {version for (version,) in rows(side, "SELECT DISTINCT version FROM asset")}
    assert kept == {version, previous} - {0}
    return version, page


def _lost(side: Side, request: str) -> bytes:
    try:
        return side.send(request)
    except OSError:
        return b""


def test_both_languages_release_the_same_site(rust: Side) -> None:
    """No change is lost, none is made twice, and each release is whole."""
    store, site = rust.site.site_store(), site_of(rust, "web")
    made: list[int] = []

    def in_python() -> None:
        for at in range(40):
            now = store.get(site)
            assert now
            try:
                data = {"index.html": f"python {at}".encode()}
                made.append(store.update(site, files=data, expected=now.revision).revision)
            except SiteConflictError:
                pass

    thread = threading.Thread(target=in_python)
    thread.start()
    for at in range(40):
        write(rust, "web", {"index.html": f"rust {at}"})
        reply = rust.send(update("web", {"action": "release", "revision": "NOW"})(rust))
        if b" 200 " in reply[:15]:
            made.append(body(reply)["site"]["revision"])
        else:
            assert SAID["changed"] in body(reply)["error"]
    thread.join(20)
    assert sorted(made) == list(range(2, len(made) + 2))
    assert len(made) > 40
    assert rows(rust, "SELECT count(*) FROM asset") == [(2,)]


def test_a_file_that_changes_while_it_is_read_is_never_half_of_each(rust: Side) -> None:
    size = 1 << 20
    file = files_of(rust) / "web/index.html"
    file.write_bytes(b"a" * size)
    stop = threading.Event()

    def turn() -> None:
        with file.open("r+b", buffering=0) as out:
            while not stop.is_set():
                for letter in b"ba":
                    os.pwrite(out.fileno(), bytes([letter]) * size, 0)
                    time.sleep(0.002)

    thread = threading.Thread(target=turn)
    thread.start()
    try:
        for _ in range(40):
            rust.send(update("web", {"action": "release"})(rust))
            ((page,),) = rows(rust, "SELECT data FROM asset JOIN head USING(site_id, version)")
            assert page == b"first" or page in {b"a" * size, b"b" * size}
    finally:
        stop.set()
        thread.join()


def test_one_account_builds_one_site_at_a_time(rust: Side) -> None:
    for at in range(6):
        write(rust, f"many{at}", {"index.html": "<img src=a.png>" * 50, "a.png": b"x" * 100_000})
    replies: list[bytes] = []
    threads = [
        threading.Thread(
            target=lambda at=at: replies.append(
                rust.send(post(CREATE, {"path": f"many{at}"}, "tester")(rust))
            )
        )
        for at in range(6)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
    assert all(b" 200 " in reply[:15] or b" 429 " in reply[:15] for reply in replies)
    assert sum(b" 200 " in reply[:15] for reply in replies) >= 2
