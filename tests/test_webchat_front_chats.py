"""Chats through the Rust program: what is listed, opened and changed is the same."""

import json
import logging
import re
import shutil
import sqlite3
import string
import time
from contextlib import closing
from typing import TYPE_CHECKING, cast

import pytest
from front_chats import Served, Working
from front_files import Workspaces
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
    remember,
    serving,
)
from waiting import wait_until

from jarvis import logfiles
from jarvis.model import ModelError
from jarvis.pictures import Picture
from jarvis_host.webchat import maintenance
from jarvis_host.webchat.queue import queue_file
from jarvis_host.webchat.store import Chats

if TYPE_CHECKING:
    from collections import Counter
    from collections.abc import Generator
    from pathlib import Path

    from jarvis_host.webchat.engine import EngineSandbox

pytestmark = needs_program
DAY = 86_400_000


def chat(number: int) -> str:
    return f"{number:032x}"


LONG, SHORT, BARE, DAMAGED, OLD, QUIET = (chat(number) for number in range(1, 7))
WAITING, RUNNING, NOWHERE = chat(101), chat(102), chat(103)


def _step(number: int, **more: object) -> dict[str, object]:
    step = {"step_id": number, "action": "read", "label": "Reading a file", "status": "done"}
    return step | {"detail": "notes.txt", "output": f"line {number}\x07", "seconds": 0.5} | more


def _seed(folder: Path) -> None:
    """Keep chats of every kind: long, with pictures, damaged, unnamed and compressed ones."""
    chats = Chats(folder / "chat.sqlite3")
    stamp = 1_766_000_000_000_000_000
    for turn in range(12):
        steps = [_step(1), _step(2, output="key sk-proj-" + "a1B2" * 8)]
        chats.add(
            LONG,
            "A long “chat”",
            f"question {turn}",
            f"Verified: 1 step.\nanswer {turn}\nVerified: 9 steps.\n",
            stamp + turn,
            session="20260101-101010-abcdef",
            activity=json.dumps(steps) if turn != 3 else "[]",
            sent=DAY + turn,
            timings={"reply_s": 1.0 + turn, "tps": 30.123456789} if turn % 2 else {"tps": 0.0},
            todos=[{"content": "One", "status": "pending", "activeForm": "Doing"}][: turn % 3],
            context={"used": 1000 + turn, "window": 32768, "estimated": turn == 11, "turns": turn},
            request=f"{turn:032x}" if turn != 5 else "",
            stopped=turn == 7,
            site={"id": "s", "title": "É", "size": 1.5} if turn == 9 else None,
            effort="high",
            images=[
                Picture(f"picture {n}", kind, b"\x89PNG" * 9, 1, 1)
                for n, kind in enumerate(("image/png", "image/jpeg", "image/gif"))
            ]
            if turn == 10
            else (),
        )
    chats.add(SHORT, "Short", "hi", "hello", stamp + 100, session="20260101-101011-abcdef")
    chats.add(
        BARE,
        "Being named",
        "x",
        "",
        stamp + 101,
        session="20260101-101012-abcdef",
        title_until=time.time_ns() + 10**15,
    )
    for name in (DAMAGED, OLD, QUIET):
        session = "" if name == OLD else f"20260101-10101{name[-1]}-abcdef"
        chats.add(name, f"Chat {name[-1]}", "q", "a", stamp - int(name[-1]), session=session)
    with closing(sqlite3.connect(folder / "chat.sqlite3")) as db, db:
        db.execute("UPDATE reply_image SET id = printf('%032x', rowid)")
        (turn,) = db.execute("SELECT seq FROM turn WHERE chat = ?", (DAMAGED,)).fetchone()
        db.execute("INSERT INTO turn_activity VALUES (?, '{not json')", (turn,))
        db.execute("INSERT INTO turn_todos VALUES (?, 'null')", (turn,))
        db.execute("INSERT INTO turn_completion VALUES (?, 5, 'soon', -1)", (turn,))
    transcripts = folder / "state" / "jarvis" / "transcripts"
    transcripts.mkdir(parents=True, mode=0o700)
    checks = transcripts.parent / "checks"
    checks.mkdir()
    for number in range(6):
        name = f"20260101-10101{number}-abcdef"
        (transcripts / f"{name}.jsonl").write_text(f"{number}\n")
        (checks / f"{name}.json").write_text("{}")


@pytest.fixture
def sides(tmp_path: Path) -> Generator[tuple[Side, Side]]:
    with both(tmp_path) as servers:
        yield servers


@pytest.fixture
def chats(sides: tuple[Side, Side]) -> tuple[Side, Side]:
    """Both servers with the same chats for the tester."""
    first, second = (side.site.root / "profiles" / side.kept["tester profile"] for side in sides)
    _seed(first)
    with closing(sqlite3.connect(first / "chat.sqlite3")) as db:
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    for file in sorted(first.rglob("*")):
        copy = second / file.relative_to(first)
        if file.is_dir():
            copy.mkdir(mode=file.stat().st_mode & 0o777, exist_ok=True)
        else:
            copy.write_bytes(file.read_bytes())
            copy.chmod(file.stat().st_mode & 0o777)
    return sides


def _sent(found: re.Match[str]) -> str:
    """What was sent in this test has no time that is the same on both."""
    return '"sent": NOW' if time.time() - int(found[1]) / 1000 < 60 else found[0]


def _alike_on_both(
    sides: tuple[Side, Side],
    name: str,
    step: Step,
    *,
    handed_on: bool,
    names: list[dict[str, str]] | None = None,
) -> str:
    before = len(sides[1].handed_on)
    replies: list[str] = []
    for side, given in zip(sides, names or ({}, {}), strict=True):
        sent = side.send(step(side))
        length = f"\r\nContent-Length: {len(sent.partition(b'\r\n\r\n')[2])}"
        reply = sent.decode("latin-1")
        assert reply.count(length) == 1, name
        for made_up, known in given.items():
            reply = reply.replace(made_up, known)
        # Its place in the line is an event of a request only when the model was not free at once.
        reply = re.sub(r'("started_at": [^{}]*"seq": )\d+', r"\1N", reply)
        reply = re.sub(r'"sent": (\d{13})', _sent, reply)
        # Whether a new chat still waits for its name depends on when the model was free.
        reply = re.sub(r'("title": "waiting a words"), "title_pending": true', r"\1", reply)
        reply = re.sub(r'"(\w+_s)": [\d.]+', r'"\1": N', reply)
        replies.append(alike(reply.replace(length, "")))  # a time may have a digit less
    python, rust = replies
    assert rust == python, name
    assert python.startswith("HTTP/1.1 "), name
    assert (len(sides[1].handed_on) > before) == handed_on, name
    return python


CHAT, IMAGE = "/api/chat?chat=", "/api/reply-image?id="
RENAME, EFFORT = "/api/chats/rename", "/api/chats/effort"
DELETE, MANY = "/api/chats/delete", "/api/chats/delete-many"
HANDED_ON = "handed on: "
STEPS: list[tuple[str, Step]] = [
    ("the list", get("/api/chats", "tester")),
    (HANDED_ON + "no chats yet", get("/api/chats", "owner")),
    ("no chats", get("/api/chats", "owner")),
    ("the list of a stranger", get("/api/chats")),
    ("the list before the terms", get("/api/chats", "second")),
    ("a chat", get(CHAT + LONG, "tester")),
    ("a chat in parts", get(CHAT + LONG + "&paged=1", "tester")),
    ("a chat not in parts", get(CHAT + LONG + "&paged=1&paged=1", "tester")),
    ("steps of a reply", get(f"{CHAT}{LONG}&activity={2:032x}", "tester")),
    ("steps of an older reply", get(f"{CHAT}{LONG}&activity=legacy-6", "tester")),
    ("steps of no reply", get(f"{CHAT}{LONG}&activity=x", "tester")),
    ("steps of nothing", get(f"{CHAT}{LONG}&activity=", "tester")),
    ("steps twice", get(f"{CHAT}{LONG}&activity=a&activity=b", "tester")),
    ("steps of an odd chat", get(f"{CHAT}x&activity=a", "tester")),
    *(
        (f"open {odd or 'nothing'}", get(f"/api/chat{odd}", "tester"))
        for odd in (
            "",
            "?chat=",
            "?chat=x",
            f"?chat={LONG}&chat={LONG}",
            f"?chat={LONG.upper()}A",
            f"?chat={NOWHERE}",
            f"?chat={SHORT}&a&b&c",
            f"?chat={SHORT}&a&b&c&d",
            f"?chat=%30{SHORT[1:]}",
        )
    ),
    ("a chat of another", get(CHAT + LONG, "second")),
    ("a chat that is being named", get(CHAT + BARE, "tester")),
    (HANDED_ON + "a damaged chat", get(CHAT + DAMAGED, "tester")),
    (HANDED_ON + "a chat without a transcript", get(CHAT + OLD, "tester")),
    ("a chat that got one", get(CHAT + OLD, "tester")),
    *((f"picture {number}", get(f"{IMAGE}{number:032x}", "tester")) for number in (1, 2, 3, 4)),
    ("picture of another", get(f"{IMAGE}{1:032x}", "owner")),
    ("picture x", get(IMAGE + "x", "tester")),
    ("picture twice", get(f"{IMAGE}{1:032x}&id={1:032x}", "tester")),
    ("no picture", get("/api/reply-image", "tester")),
    # What the page asks for first.
    ("all at once", get("/api/me?init=1", "tester")),
    ("all at once with a chat", get(f"/api/me?init=1&paged=1&chat={LONG}", "tester")),
    ("all at once with no chat", get(f"/api/me?init=1&chat={NOWHERE}", "tester")),
    ("all at once, a stranger", get("/api/me?init=1")),
    ("all at once, before the terms", get("/api/me?init=1", "second")),
    ("not all at once", get(f"/api/me?init=2&chat={LONG}", "tester")),
    ("too much at once", get("/api/me?init=1&a&b&c&d", "tester")),
    # Changes.
    ("rename", post(RENAME, {"chat": LONG, "title": " A\u00a0 new\n\u200bna\u0007me "}, "tester")),
    ("rename one being named", post(RENAME, {"chat": BARE, "title": "É" * 72}, "tester")),
    *(
        (f"rename {body}", post(RENAME, body, "tester"))
        for body in (
            {"chat": NOWHERE, "title": "x"},
            {"chat": "x", "title": "x"},
            {"chat": 1, "title": "x"},
            {"title": "x"},
            {"chat": SHORT, "title": ""},
            {"chat": SHORT, "title": "\u200b \t"},
            {"chat": SHORT, "title": "x" * 73},
            {"chat": SHORT, "title": " " * 289},
            {"chat": SHORT, "title": 5},
        )
    ),
    *(
        (f"effort {body}", post(EFFORT, body, "tester"))
        for body in (
            {"chat": SHORT, "effort": "low"},
            {"chat": LONG, "effort": "none"},
            {"chat": SHORT, "effort": "huge"},
            {"chat": SHORT},
            {"chat": NOWHERE, "effort": "low"},
            {"chat": "x", "effort": "low"},
        )
    ),
    ("the list, changed", get("/api/chats", "tester")),
    ("a chat, changed", get(CHAT + SHORT, "tester")),
    ("delete", post(DELETE, {"chat": SHORT}, "tester")),
    ("delete again", post(DELETE, {"chat": SHORT}, "tester")),
    ("delete x", post(DELETE, {"chat": "x"}, "tester")),
    ("delete another's", post(DELETE, {"chat": LONG}, "owner")),
    *(
        (f"delete many {number}", post(MANY, {"chats": chats}, "tester"))
        for number, chats in enumerate(
            (None, [], "x", [LONG, "x"], [LONG, 1], [NOWHERE] * 101, [NOWHERE] * 100)
        )
    ),
    ("delete two", post(MANY, {"chats": [BARE, NOWHERE, LONG, BARE]}, "tester")),
    ("a chat, deleted", get(CHAT + LONG, "tester")),
    ("a picture, deleted", get(f"{IMAGE}{1:032x}", "tester")),
    ("the list, shorter", get("/api/chats", "tester")),
]


def test_every_step_with_chats_is_the_same_on_both(chats: tuple[Side, Side]) -> None:
    assert len(dict(STEPS)) == len(STEPS)
    for name, step in STEPS:
        _alike_on_both(chats, name, step, handed_on=name.startswith(HANDED_ON))
    python, rust = (kept_files(side.site.root / "profiles") for side in chats)
    for kept in (python, rust):  # the transcript the server named has another name in each
        for name, words in kept.items():
            kept[name] = re.sub(r"\b(?!20260101)20\d{6}-\d{6}-[0-9a-f]{6}\b", "NAMED", words)
    assert rust == python
    left = chats[1].site.root / "profiles" / chats[1].kept["tester profile"]
    aside = left / "state" / "jarvis" / "transcripts" / "deleted"
    assert len(list(aside.iterdir())) == 3


def test_both_servers_log_the_same_of_each_step_with_chats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(caplog.handler, "formatter", logfiles.JsonFormatter("web"))
    caplog.set_level(logging.DEBUG)
    said: list[Counter[Line]] = []
    page = "ab" * 16
    for rust in (False, True):
        caplog.clear()
        with serving(tmp_path / str(rust), rust=rust) as side:
            _seed(side.site.root / "profiles" / side.kept["tester profile"])
            for _name, step in STEPS:
                side.send(step(side))
            side.send(get("/api/chats", extra=f"Jarvis-Request: {page}\r\n")(side))
            assert wait_until(lambda: page in caplog.text)
        for private in (LONG, "Chat 4", "Short", "transcripts/"):
            assert private not in caplog.text
        said.append(alike_lines(side, caplog))
    python, own = said
    assert own == python


class _Pair:
    """Both servers with a worker each. What they name by themselves has one name on both."""

    def __init__(self, chats: tuple[Side, Side], files: Path) -> None:
        self.chats = chats
        self.servers = [Served(side, Working(Workspaces(files))) for side in chats]
        self.names: list[dict[str, str]] = [{}, {}]
        for server in self.servers:
            server.side.site.chat.sandbox = cast("EngineSandbox", server.worker)

    def ask(self, path: str, **body: object) -> None:
        for server in self.servers:
            assert server.ask(path, body).status_code == 200

    def works_on(self, words: str) -> None:
        for server in self.servers:
            server.works_on(words)

    def end(self, words: str, said: str | Exception = "Done.") -> None:
        for server in self.servers:
            server.end(words, said)

    def name(self) -> None:
        for server, names in zip(self.servers, self.names, strict=True):
            for kept in (WAITING, RUNNING, LONG):
                said = server.chat(kept)
                for item in [*said.get("steers", []), *said.get("queue", {}).get("items", [])]:
                    names.setdefault(item["id"], f"<{item['text'][:20]}>")
                for number, message in enumerate(said.get("messages", [])):
                    request = message.get("request", "")
                    if request.strip(string.digits):  # not one of those both were given
                        names.setdefault(request, f"<message {number}>")
                if run := said.get("running"):
                    names.setdefault(run["request"], f"<request {run['message']}>")

    def look(self, name: str) -> list[str]:
        """Compare all that a page is shown of the chats."""
        self.name()
        paths = ("/api/chats", "/api/me?init=1", "/api/me", CHAT + LONG, CHAT + WAITING)
        paths += (CHAT + RUNNING, CHAT + SHORT, f"/api/me?init=1&chat={RUNNING}")
        return [self.alike(f"{name}: {path}", get(path, "tester")) for path in paths]

    def alike(self, name: str, step: Step) -> str:
        return _alike_on_both(self.chats, name, step, handed_on=False, names=self.names)


def test_what_runs_and_waits_is_the_same_on_both(chats: tuple[Side, Side], tmp_path: Path) -> None:
    pair = _Pair(chats, tmp_path / "files")
    pair.ask("/api/queue/add", chat=RUNNING, message="What is\nthe time?")
    pair.works_on("What is\nthe time?")
    for name, chosen in (("a", WAITING), ("b", WAITING), ("c", LONG)):
        pair.ask("/api/queue/add", chat=chosen, message=f"waiting {name}\n  words")
    listed = pair.look("a new chat runs")[0]
    assert listed.index(RUNNING) < listed.index(WAITING) < listed.index(LONG)
    for body in ({"chat": LONG}, {"chat": NOWHERE}):
        refused = pair.alike("busy", post(DELETE, body, "tester"))
        assert " 409 " in refused
    many = post(MANY, {"chats": [LONG]}, "tester")
    assert " 409 " in pair.alike("busy", many)
    pair.ask("/api/stop", chat=RUNNING)
    pair.works_on("waiting a\n  words")
    assert pair.look("a waiting chat runs")[0].count(WAITING) == 1
    for name in ("a", "b"):
        pair.end(f"waiting {name}\n  words")
    pair.works_on("waiting c\n  words")
    pair.ask("/api/steer", chat=LONG, message="also")
    assert '"steers": [{' in pair.look("a kept chat runs")[3]
    pair.ask("/api/queue/add", chat=WAITING, message="last")
    for words in ("waiting c\n  words", "last"):
        pair.end(words, ModelError("it is gone"))
    for server in pair.servers:
        assert wait_until(lambda server=server: not server.is_busy())
    pair.look("both are held")
    # What only waits goes with its chat.
    many = post(MANY, {"chats": [SHORT, WAITING, LONG]}, "tester")
    gone = pair.alike("with a queue", many)
    assert " 200 " in gone
    again = post(DELETE, {"chat": WAITING}, "tester")
    assert " 404 " in pair.alike("gone", again)
    for side in chats:
        assert not queue_file(side.site.root / "profiles" / side.kept["tester profile"]).exists()


def test_a_compressed_transcript_is_ready_once_its_chat_is_opened(
    chats: tuple[Side, Side], monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[tuple[str, str]] = []
    from jarvis_host.webchat import run_control  # ruff: ignore[import-outside-top-level]

    monkeypatch.setattr(
        run_control,
        "thaw_transcript",
        lambda file: asked.append((file.name, logfiles.current()["account"])),
    )
    rust = chats[1]
    folder = rust.site.root / "profiles" / rust.kept["tester profile"] / "state/jarvis/transcripts"
    name = f"20260101-10101{QUIET[-1]}-abcdef.jsonl"
    (folder / f"{name}.zst").write_bytes(b"compressed")
    rust.send(get(CHAT + SHORT, "tester")(rust))
    assert asked == []
    rust.send(get(CHAT + QUIET, "tester")(rust))
    assert asked == [(name, rust.kept["tester profile"])]


def _chosen(theme: str) -> dict[str, object]:
    return {"subject": "$subject", "preferences": {"theme": theme}}


@pytest.mark.parametrize(
    "part",
    [
        "chat.sqlite3",
        "web-preferences.json",
        "state",
        "state/jarvis/checks",
        "state/jarvis/transcripts",
        "state/jarvis/transcripts/deleted",
    ],
)
def test_neither_follows_a_link_in_a_profile(chats: tuple[Side, Side], part: str) -> None:
    behind = []
    for side in chats:
        mine = side.site.root / "profiles" / side.kept["tester profile"]
        remember(side, "", side.send(get("/api/me", "tester")(side)).decode())
        side.send(post("/api/preferences", _chosen("light"), "tester")(side))
        for name in ("state/jarvis/checks", "state/jarvis/transcripts/deleted"):
            (mine / name).mkdir(parents=True, exist_ok=True)
        session = f"20260101-10101{QUIET[-1]}-abcdef"
        (mine / f"state/jarvis/checks/{session}.json").write_text("{}")
        (mine / f"state/jarvis/transcripts/{session}.jsonl").write_text("said\n")
        theirs = side.site.root / "elsewhere"
        shutil.copytree(mine, theirs)
        shutil.rmtree(mine / part) if (mine / part).is_dir() else (mine / part).unlink()
        (mine / part).symlink_to(theirs / part)
        behind.append((theirs, kept_files(theirs)))
    refused = {"chat.sqlite3": "/api/chats", "web-preferences.json": "/api/preferences"}.get(part)
    for path, step in (
        ("/api/chats", get("/api/chats", "tester")),
        ("/api/chats", get(CHAT + QUIET, "tester")),
        ("/api/chats", post("/api/chats/rename", {"chat": LONG, "title": "New"}, "tester")),
        ("/api/preferences", post("/api/preferences", _chosen("dark"), "tester")),
        ("/api/chats", post(DELETE, {"chat": QUIET}, "tester")),
    ):
        is_refused = path == refused
        deletes = DELETE in step(chats[1])  # the program says by itself that nothing was deleted
        handed_on = is_refused and not deletes
        told = _alike_on_both(chats, f"{part}: {path}", step, handed_on=handed_on)
        # Settings that cannot be read are set aside and begun anew, a link itself too.
        assert (" 500 " in told) == (is_refused and part == "chat.sqlite3"), told
    for theirs, before in behind:
        assert kept_files(theirs) == before


def test_chats_are_closed_during_maintenance(chats: tuple[Side, Side]) -> None:
    for side in chats:
        maintenance.switch(side.site.root, closed=True)
    for path in ("/api/chats", CHAT + LONG, "/api/me?init=1", f"{IMAGE}{1:032x}"):
        told = _alike_on_both(chats, path, get(path, "tester"), handed_on=False)
        assert " 503 " in told
    kept = post(DELETE, {"chat": LONG}, "tester")
    assert " 503 " in _alike_on_both(chats, "delete", kept, handed_on=False)


def test_a_long_queue_is_told_whole(chats: tuple[Side, Side], tmp_path: Path) -> None:
    pair = _Pair(chats, tmp_path / "files")
    pair.ask("/api/queue/add", chat=RUNNING, message="Runs")
    pair.works_on("Runs")
    for number in range(20):
        pair.ask("/api/queue/add", chat=LONG, message=f"{number} " + "\u00e9" * 9_990)
    pair.name()
    assert len(pair.alike("large", get(CHAT + LONG, "tester"))) > 20 * 9_990 * 6
    pair.end("Runs")
