"""Hosted sites through the Rust program: what owners change and visitors see is the same."""

import json
import re
import socket
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from front_program import needs_program
from front_sides import (
    SITE,
    TESTER,
    Side,
    alike,
    alike_lines,
    both,
    get,
    kept_files,
    post,
    serving,
    told,
)
from test_webchat_front_gateway import ask, sign_in
from waiting import wait_until

from jarvis import logfiles
from jarvis_host.webchat import site_api

if TYPE_CHECKING:
    from collections import Counter
    from collections.abc import Generator

    from front_sides import Line, Step

pytestmark = needs_program
LIST, UPDATE, DELETE = "/api/sites", "/api/sites/update", "/api/sites/delete"
PAGE = b"<h1>The page</h1>"
FILES = {
    "index.html": PAGE,
    "a b/index.html": b"below",
    "style.css": b"body{}",
    "empty.txt": b"",
    "odd.b/c": b"?",
    "pic.PNG": b"\x89PNG",
}
SITES = {  # each with its owner, who may open it, and the hours it stays online
    "public": ("tester", "public", 12),
    "private": ("tester", "private", 12),
    "over": ("tester", "private", 12),
    "bare": ("tester", "private", 12),
    "owners": ("owner", "public", 12),
    "revoked": ("gone", "public", 12),
}


def change(side: Side, sql: str, *values: object) -> None:
    with closing(sqlite3.connect(side.site.site_store().db_path)) as db, db:
        db.execute(sql, values)


def _seed(side: Side) -> None:
    store = side.site.site_store()
    for name, (who, visibility, hours) in SITES.items():
        made = store.create(
            profile=side.kept[f"{who} profile"],
            rel=name,
            title=f"Site {name}",
            visibility=visibility,
            files=None if name == "bare" else FILES,
            ttl_hours=hours,
        )
        side.kept[name] = made.site_id
    second = store.update(side.kept["public"], files=FILES | {"index.html": PAGE * 2})
    assert (second.version, second.previous) == (2, 1)
    change(side, "UPDATE site SET expires = 1700000000 WHERE rel = 'over'")


@dataclass
class Pair:
    """Both servers with the same sites, the Python one first."""

    sides: tuple[Side, Side]
    answered: int = 0

    def same(self, name: str, step: Step) -> str:
        """Send a step to both, and return the Rust side's answer once the two are the same."""
        before = len(self.sides[1].handed_on)
        replies = [side.send(step(side)) for side in self.sides]
        for reply in replies:
            head, _, sent = reply.partition(b"\r\n\r\n")
            assert f"\r\nContent-Length: {len(sent)}".encode() in head, name
        plain = [
            _apart(reply.decode("latin-1"), side)
            for reply, side in zip(replies, self.sides, strict=True)
        ]
        assert plain[1] == plain[0], name
        kept = [
            {
                file: _apart(words, side)
                for file, words in kept_files(side.site.root).items()
                if file.startswith(("sites", "usage"))
            }
            for side in self.sides
        ]
        assert kept[1] == kept[0], name
        self.answered += len(self.sides[1].handed_on) == before
        return replies[1].decode("latin-1")


def _apart(words: str, side: Side) -> str:
    """Take out the sites' own names, their accounts, and the time to the minute."""
    for name in (*SITES, *(name for name in side.kept if name.endswith("profile"))):
        if side.kept.get(name):
            words = words.replace(side.kept[name], name.upper())
    words = re.sub(r"\b(20\d\d-\d\d-\d\dT[\d:.]+)", "WHEN", words)
    if '"' in words.partition("\r\n\r\n")[2]:  # its times have as many digits as they need
        words = re.sub(r"\r\nContent-Length: \d+", "", words)
    return alike(words)


@pytest.fixture
def pair(tmp_path: Path) -> Generator[Pair]:
    with both(tmp_path) as sides:
        for side in sides:
            for who in ("tester", "owner"):
                sign_in(side, who)
            _seed(side)
        sides[1].handed_on.clear()
        yield Pair(sides)


def body(reply: str) -> dict[str, Any]:
    return json.loads(reply.partition("\r\n\r\n")[2])


def test_an_owner_sees_their_own_sites_alone(pair: Pair) -> None:
    mine = body(pair.same("mine", get(LIST, "tester")))
    assert [site["path"] for site in mine["sites"]] == ["public", "private", "over", "bare"]
    assert mine["download"]["remaining"] > 0
    assert [site["live"] for site in mine["sites"]] == [True, True, False, False]
    assert body(pair.same("the owner's", get(LIST, "owner")))["download"]["remaining"] is None
    assert body(pair.same("none", get(LIST, "discord")))["sites"] == []
    assert " 401 " in pair.same("nobody", get(LIST))
    assert " 403 " in pair.same("without the terms", get(LIST, "second"))
    computer = body(pair.same("a computer", ask("/gateway/v1/sites")))
    assert computer["sites"][0]["url"].startswith(f"{SITE}/sites/")
    assert " 401 " in pair.same("no computer", ask("/gateway/v1/sites", bearer="Bearer x"))
    assert pair.sides[1].handed_on == []
    assert pair.answered == 7


CHANGES: dict[str, tuple[int, dict[str, object]]] = {
    "a title": (200, {"id": "$public", "title": "  Näme \u3000"}),
    "a long title": (200, {"id": "$public", "title": "é" * 300}),
    "the same": (200, {"id": "$public"}),
    "made private": (200, {"id": "$public", "visibility": "private"}),
    "made public": (200, {"id": "$private", "visibility": "public"}),
    "for longer": (200, {"id": "$public", "ttl_hours": 72}),
    "for a while": (200, {"id": "$public", "ttl_hours": 1.5}),
    "no hours": (200, {"id": "$public", "ttl_hours": None}),
    "hours of an expired one": (200, {"id": "$over", "ttl_hours": 2}),
    "a title of an expired one": (200, {"id": "$over", "title": "Later"}),
    "no release": (200, {"id": "$bare", "title": "Without"}),
    "back": (200, {"id": "$public", "action": "rollback"}),
    "resumed": (200, {"id": "$over", "action": "resume"}),
    "resumed for hours": (200, {"id": "$over", "action": "resume", "ttl_hours": 3}),
    "resumed while online": (200, {"id": "$public", "action": "resume"}),
    "at this revision": (200, {"id": "$public", "title": "T", "revision": 2}),
    "at this one as a float": (200, {"id": "$public", "title": "T", "revision": 2.0}),
    "at the first as true": (200, {"id": "$private", "title": "T", "revision": True}),
    "with its own title": (200, {"id": "$public", "action": "rollback", "title": "Site public"}),
    "what nobody knows": (200, {"id": "$public", "colour": "blue"}),
    "an earlier revision": (409, {"id": "$public", "title": "T", "revision": 1}),
    "no revision": (409, {"id": "$public", "title": "T", "revision": None}),
    "a revision in words": (409, {"id": "$public", "title": "T", "revision": "2"}),
    "no id": (400, {}),
    "a bad id": (400, {"id": "short"}),
    "an id with an end of line": (400, {"id": "a" * 20 + "\n"}),
    "an id that is no text": (400, {"id": 7}),
    "an unknown id": (404, {"id": "a" * 20}),
    "someone else's": (404, {"id": "$owners", "title": "Mine"}),
    "a blank title": (400, {"id": "$public", "title": " \x1c"}),
    "a title that is no text": (400, {"id": "$public", "title": 3}),
    "an odd visibility": (400, {"id": "$public", "visibility": "secret"}),
    "a visibility that is no text": (400, {"id": "$public", "visibility": None}),
    "public after its time": (400, {"id": "$over", "visibility": "public"}),
    "public without a release": (400, {"id": "$bare", "visibility": "public"}),
    "an odd action": (400, {"id": "$public", "action": "explode"}),
    "an action that is no text": (400, {"id": "$public", "action": None}),
    "two things": (400, {"id": "$public", "action": "rollback", "title": "Other"}),
    "too long": (400, {"id": "$public", "ttl_hours": 72.5}),
    "too short": (400, {"id": "$public", "ttl_hours": 0}),
    "hours that are true": (400, {"id": "$public", "ttl_hours": True}),
    "hours in words": (400, {"id": "$public", "ttl_hours": "3"}),
    "nothing before": (400, {"id": "$private", "action": "rollback"}),
    "nothing to resume": (400, {"id": "$bare", "action": "resume"}),
}


@pytest.mark.parametrize("asks", ["page", "computer"])
def test_a_change_does_the_same(pair: Pair, asks: str) -> None:
    before = [_state(side) for side in pair.sides]
    for name, (status, change) in CHANGES.items():
        step = post(UPDATE, change, "tester")
        if asks == "computer":
            step = _from_computer("/gateway/v1/sites/update", change)
        assert f" {status} " in pair.same(name, step), name
        for side, rows in zip(pair.sides, before, strict=True):
            _restore(side, rows)
    assert " 401 " in pair.same("nobody", post(UPDATE, {"id": "$public"}))
    assert pair.sides[1].handed_on == []
    assert pair.answered == len(CHANGES) + 1


def _from_computer(path: str, change: dict[str, object]) -> Step:
    def step(side: Side) -> str:
        named = change.get("id")
        filled = isinstance(named, str) and named.startswith("$")
        sent = change | ({"id": side.kept[str(named)[1:]]} if filled else {})
        return ask(path, sent)(side)

    return step


type Rows = dict[str, list[tuple[object, ...]]]


def _state(side: Side) -> Rows:
    with closing(sqlite3.connect(side.site.site_store().db_path)) as db:
        return {
            "site": db.execute("SELECT * FROM site").fetchall(),
            "head": db.execute("SELECT * FROM head").fetchall(),
        }


def _restore(side: Side, rows: Rows) -> None:
    with closing(sqlite3.connect(side.site.site_store().db_path)) as db, db:
        db.execute("PRAGMA foreign_keys = OFF")
        for table, kept in rows.items():
            db.execute(f"DELETE FROM {table}")  # ruff: ignore[suspicious-sql-string-construction] - a table's own name
            marks = ", ".join("?" * len(kept[0]))
            db.executemany(f"INSERT INTO {table} VALUES ({marks})", kept)  # ruff: ignore[suspicious-sql-string-construction] - a table's own name


def test_a_page_too_large_for_the_hour_is_not_put_online(pair: Pair) -> None:
    for side in pair.sides:
        limit = side.site.usage_store().limits.download_bytes_per_hour
        side.site.usage_store().record_transfer(side.kept["tester profile"], "download", limit - 20)
    for name, change in {
        "published": {"id": "$private", "visibility": "public"},
        "resumed": {"id": "$over", "action": "resume"},
    }.items():
        pair.same(name, post(UPDATE, change, "tester"))
    assert " 429 " in pair.same(
        "back", post(UPDATE, {"id": "$public", "action": "resume"}, "tester")
    )
    assert " 200 " in pair.same("a title", post(UPDATE, {"id": "$public", "title": "T"}, "tester"))
    assert " 200 " in pair.same("one that fits", get("/sites/{private}/", "tester"))
    refused = pair.same("no more", get("/sites/{public}/"))
    assert " 429 " in refused
    assert "Retry-After: " in refused
    assert pair.answered == 6


def test_a_site_that_is_stopped_is_gone_with_its_files(pair: Pair) -> None:
    for name, status, sent in (
        ("another revision", 409, {"id": "$public", "revision": 1}),
        ("someone else's", 404, {"id": "$owners"}),
        ("no id", 400, {"id": None}),
        ("at its revision", 200, {"id": "$public", "revision": 2}),
        ("again", 404, {"id": "$public"}),
        ("any revision", 200, {"id": "$private"}),
    ):
        assert f" {status} " in pair.same(name, post(DELETE, sent, "tester")), name
    gone = _from_computer("/gateway/v1/sites/delete", {"id": "$bare"})
    assert body(pair.same("from a computer", gone)) == {"deleted": True}
    assert " 404 " in pair.same("its page", get("/sites/{public}/"))
    with closing(sqlite3.connect(pair.sides[1].site.site_store().db_path)) as db:
        left = {site for (site,) in db.execute("SELECT site_id FROM asset")}
    assert left == {pair.sides[1].kept[name] for name in ("over", "owners", "revoked")}
    assert pair.answered == 8


@pytest.mark.parametrize("releases", [True, False])
def test_what_makes_a_release_is_left_to_the_python_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, releases: bool
) -> None:
    if not releases:
        monkeypatch.setenv("JARVIS_DISABLE_SITE_RELEASES", "1")
    with both(tmp_path) as sides:
        for side in sides:
            _seed(side)
        sides[1].handed_on.clear()
        pair = Pair(sides)
        said = site_api.SAID
        for name, change, words in (
            ("resumed", {"id": "$over", "action": "resume"}, "disabled"),
            ("published", {"id": "$private", "visibility": "public"}, "unreleased"),
        ):
            reply = pair.same(name, post(UPDATE, change, "tester"))
            assert (said[words] in reply) is not releases, name
        assert sides[1].handed_on == []
        pair.same("released", post(UPDATE, {"id": "$public", "action": "release"}, "tester"))
        pair.same("made", post("/api/sites/create", {"path": "public"}, "tester"))
        assert len(sides[1].handed_on) == 2


VISITS: dict[str, tuple[int, str, str]] = {
    "a public page": (200, "/sites/{public}/", ""),
    "with a query": (200, "/sites/{public}/?a=b", ""),
    "by its name": (200, "/sites/{public}/index.html", ""),
    "its own page": (200, "/sites/{public}/", "tester"),
    "a page of the owner's": (200, "/sites/{owners}/", ""),
    "a private page by its owner": (200, "/sites/{private}/", "tester"),
    "a style": (200, "/sites/{public}/style.css", ""),
    "an empty file": (200, "/sites/{public}/empty.txt", ""),
    "a picture": (200, "/sites/{public}/pic.PNG", ""),
    "a file of no known type": (200, "/sites/{public}/odd.b/c", ""),
    "a folder": (200, "/sites/{public}/a%20b/", ""),
    "a folder without its slash": (301, "/sites/{public}/a%20b", ""),
    "no slash": (301, "/sites/{public}", ""),
    "a private page": (404, "/sites/{private}/", ""),
    "a private page of someone else": (404, "/sites/{private}/", "owner"),
    "an expired page": (404, "/sites/{over}/", "tester"),
    "no release": (404, "/sites/{bare}/", "tester"),
    "a revoked account's": (404, "/sites/{revoked}/", ""),
    "no such file": (404, "/sites/{public}/none.txt", ""),
    "a way out": (404, "/sites/{public}/../../etc/passwd", ""),
    "a hidden way out": (404, "/sites/{public}/%2e%2e%2fx", ""),
    "letters that are none": (404, "/sites/{public}/%ff%zz%", ""),
    "two slashes": (404, "/sites/{public}//index.html", ""),
    "no such site": (404, "/sites/aaaaaaaaaaaaaaaaaaaa/", ""),
    "no name": (404, "/sites/", ""),
    "an odd name": (404, "/sites/%2e%2e/", ""),
}


def test_visitors_see_the_same(pair: Pair) -> None:
    for name, (status, path, who) in VISITS.items():
        assert f" {status} " in pair.same(name, get(path, who)), name
    assert pair.sides[1].handed_on == []
    assert pair.answered == len(VISITS)
    page = pair.same("a page again", get("/sites/{public}/", extra="Origin: https://a.example\r\n"))
    assert page.count("Content-Security-Policy: ") == 1
    assert "sandbox allow-scripts" in page
    assert "allow-same-origin" not in page
    views = body(pair.same("the count", get(LIST, "tester")))["sites"]
    assert [site["views_today"] for site in views] == [6, 1, 0, 0]


def test_the_types_of_files_are_the_same(pair: Pair) -> None:
    names = {f"f{end}": b"x" for end in (*site_api.CONTENT_TYPES, ".unknown", "")}
    for side in pair.sides:
        side.site.site_store().update(side.kept["public"], files=FILES | names)
    for name in names:
        pair.same(name, get("/sites/{public}/" + name))
    assert pair.answered == len(names)


def test_a_link_is_never_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(caplog.handler, "formatter", logfiles.JsonFormatter("web"))
    caplog.set_level("DEBUG")
    lines: list[Counter[Line]] = []
    for rust in (False, True):
        caplog.clear()
        with serving(tmp_path / str(rust), rust=rust) as side:
            _seed(side)
            side.send(get("/sites/{private}/", "tester")(side))
            side.send(get("/sites/{public}/none")(side))
            assert wait_until(lambda: len(told(caplog)) >= 2, 5)
            lines.append(alike_lines(side, caplog))
            assert side.kept["private"] not in caplog.text
            assert side.kept["public"] not in caplog.text
    assert lines[1] == lines[0]
    assert {dict(line)["route"] for line in lines[0]} == {"/sites/*"}


def test_visitors_who_take_nothing_share_one_copy(pair: Pair) -> None:
    side = pair.sides[1]
    assert side.front
    large = b"x" * (8 << 20)
    side.site.site_store().update(
        side.kept["owners"], files={"index.html": PAGE, "large.pdf": large}
    )
    pid = side.front.pid

    def held() -> int:
        words = Path(f"/proc/{pid}/status").read_text(encoding="utf-8")
        found = re.search(r"VmRSS:\s+(\d+) kB", words)
        assert found
        return int(found[1]) << 10

    before = held()
    visitors = [socket.create_connection(("127.0.0.1", side.port), timeout=8) for _ in range(24)]
    try:
        for visitor in visitors[1:]:  # the first one reads all of it at the end
            visitor.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        for visitor in visitors:
            visitor.sendall(get("/sites/{owners}/large.pdf")(side).encode())
        for visitor in visitors:
            assert visitor.recv(12) == b"HTTP/1.1 200"
        grown = held() - before
        assert grown < 6 * len(large), f"{grown >> 20} MiB for {len(visitors)} visitors"
        first = visitors[0]
        got = b""
        while part := first.recv(1 << 20):
            got += part
        assert got.endswith(large[: 1 << 20])
        assert len(got) > len(large)
    finally:
        for visitor in visitors:
            visitor.close()


@pytest.mark.parametrize("how", ["deleted", "private", "revoked", "over", "another release"])
def test_what_is_still_being_sent_to_someone_is_gone_for_everyone_else(
    pair: Pair, how: str
) -> None:
    """Its bytes are in memory then, and no later visitor may get them."""
    side = pair.sides[1]
    page = b"the first" + b"x" * (8 << 20)
    side.site.site_store().update(side.kept["public"], files={"index.html": page})
    seen = get("/sites/{public}/")(side)
    with socket.create_connection(("127.0.0.1", side.port), timeout=8) as slow:
        slow.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        slow.sendall(seen.encode())
        assert slow.recv(12) == b"HTTP/1.1 200"
        if how == "deleted":
            side.send(post(DELETE, {"id": "$public"}, "tester")(side))
        elif how == "private":
            side.send(post(UPDATE, {"id": "$public", "visibility": "private"}, "tester")(side))
        elif how == "revoked":
            side.store.revoke_entry("google", TESTER)
        elif how == "over":
            change(side, "UPDATE site SET expires = 1700000000 WHERE rel = 'public'")
        else:
            side.site.site_store().update(side.kept["public"], files={"index.html": b"the second"})
        reply = side.send(seen)
    if how == "another release":
        assert reply.endswith(b"\r\n\r\nthe second")
    else:
        assert reply.startswith(b"HTTP/1.1 404 ")
    assert b"the first" not in reply


def test_a_revoked_accounts_sites_go_dark(pair: Pair) -> None:
    assert " 200 " in pair.same("before", get("/sites/{public}/"))
    for side in pair.sides:
        side.store.revoke_entry("google", TESTER)
    assert " 404 " in pair.same("after", get("/sites/{public}/"))
