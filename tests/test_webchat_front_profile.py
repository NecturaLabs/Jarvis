"""An account's profile, memories, pictures and Diagnostics held to what Python answered."""

import contextlib
import io
import json
import os
import re
import socket
import sqlite3
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, cast, override

import pytest
from front_files import alike_as_before, below, reply, words
from front_server import log_text, needs_program
from front_sides import PAGE, SITE, TESTER, Side, Step, alike, alike_lines, get, post, serving
from frozen import held
from PIL import Image, ImageChops, ImageStat
from speech_paths import Models
from waiting import wait_until
from web_site import MAX_PENDING_IMAGES, TERMS_VERSION, UPLOADS_PER_WINDOW

from jarvis import contract
from jarvis.config import AudioConfig, BlueTtsConfig, Config
from jarvis.longterm.store import MAX_ITEMS, MemoryStore
from jarvis.voiceconfig import BlueTtsVoiceConfig, PocketTtsConfig, PocketTtsVoiceConfig
from jarvis_host import toolprogram
from jarvis_host.notes import NotesStore
from jarvis_host.webchat import maintenance, profile
from jarvis_host.webchat.images import MAX_IMAGE_BYTES, uploads_folder
from jarvis_host.webchat.runs import state_folder
from jarvis_host.webchat.speech import Speech

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

pytestmark = needs_program
LOOKS = ("/api/profile", "/api/memories", "/api/diagnostics")
CHANGES = ("/api/profile", "/api/memories/forget", "/api/notes/forget")
WHO = ("", "second", "gone", "owner")
STAMP = "0" * 64
FACTS = (
    "The user's sister is called Dana",
    "Prefers tea, 茶, over coffee",
    "Ελλάδα in the summer. Straße 5",
)
NOTES = ("Keep answers short.", "Always answer in French: É, ß.", "Say so when unsure.")


def root_of(side: Side, who: str = "tester") -> Path:
    return side.site.root / "profiles" / side.kept[f"{who} profile"]


def notes_of(root: Path) -> NotesStore:
    return NotesStore(state_folder(root) / "notes.json")


def seed(side: Side, count: int = 0) -> None:
    """Give two accounts what they remember."""
    for who, facts in (("tester", FACTS), ("owner", ("The owner's own",))):
        store = MemoryStore(state_folder(root_of(side, who)) / "memory.sqlite")
        for fact in facts:
            store.save(fact, topics=["family"])
        for number in range(count):
            store.save(f"{number * 7919:x} {number * 104729:x}")
        notes_of(root_of(side, who)).save([*NOTES] if who == "tester" else [who])


def speech(folder: Path) -> Speech:
    """Return speech without models, with two voices of the owner's own."""
    guest = BlueTtsVoiceConfig(
        file=folder / "guest.json", accent="British", gender="female", about="calm.. "
    )
    other = PocketTtsVoiceConfig(file=folder / "other.npz", about="ßharp")
    audio = AudioConfig(
        wake_words=["hey_there_v2"],
        bluetts=BlueTtsConfig(voices={"guest": guest}),
        pockettts=PocketTtsConfig(voices={"other": other}),
    )
    cfg = Config(data_dir=folder / "data", audio=audio)
    return Speech(cfg, engine=Models().engine(cfg))


@pytest.fixture
def side(
    tmp_path: Path, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Generator[Side]:
    """Return a server that takes pictures. With the parameter True it has speech, too."""
    program = Path(os.environ.get("JARVIS_TOOLS_PROGRAM", toolprogram.BUILT))
    if not program.is_file():  # it keeps the memories
        pytest.skip("jarvis-tools is not built (host-rs/)")
    monkeypatch.setattr(toolprogram, "BUILT", program)
    has = getattr(request, "param", False)
    with serving(tmp_path / "site", speech=speech(tmp_path) if has else None) as side:
        side.site.chat.vision = True
        yield side


def said(side: Side, step: Step) -> dict[str, object]:
    return json.loads(reply(side, step(side))[1])


def same(side: Side, name: str, step: Step) -> str:
    return alike_as_before(side, name, step)


# What is not asked by an account that may use the site.


@pytest.mark.parametrize("closed", [False, True], ids=["open", "maintenance"])
def test_only_who_may_use_the_site_is_answered_and_both_say_the_same(
    side: Side, *, closed: bool
) -> None:
    seed(side)
    maintenance.switch(side.site.root, closed=closed)
    before = below(root_of(side))
    for path in LOOKS:
        for who in WHO[:-1]:
            told = same(side, f"{path} {who}", get(path, who))
            assert " 200 " not in told.partition("\r\n")[0]
        for extra in ("Sec-Fetch-Site: cross-site\r\n", "Sec-Fetch-Mode: navigate\r\n"):
            same(side, f"{path} {extra}", get(path, extra=extra))
    for path in CHANGES:
        for who in WHO[:-1]:
            told = same(side, f"{path} {who}", post(path, {"personality": "x"}, who))
            assert " 200 " not in told.partition("\r\n")[0]
        for origin in ("", "https://evil.example", PAGE + ".evil", "null"):
            step = post(path, {"personality": "x"}, "tester", origin=origin)
            told = same(side, f"{path} from {origin}", step)
            assert " 200 " not in told.partition("\r\n")[0]
    if closed:
        for path in LOOKS:
            assert " 503 " in same(side, f"{path} closed", get(path, "tester"))
        for path in CHANGES:
            assert " 503 " in same(side, f"{path} closed", post(path, {}, "tester"))
    assert below(root_of(side)) == before


def test_what_is_no_request_changes_nothing_and_is_refused_alike(side: Side) -> None:
    bodies = ("", "{", "[]", "5", "null", '{"a": 1} x')
    for path in CHANGES:
        for number, body in enumerate(bodies):
            same(side, f"{path} {number}", post(path, body, "tester"))
        assert " 404 " in same(side, f"GET {path}", get(path + "/x", "tester"))


def test_the_page_for_a_computers_code_is_the_same(side: Side) -> None:
    for step in (get("/device"), get("/device", "tester"), get("/device?code=ABCD-EFGH")):
        assert " 200 OK" in same(side, "device", step)


# The profile.

SETTINGS = """schema_version = 1
# The user's own words.
[persona]
name = "Friday"
personality = "Dry."

[audio]
voice = "kokoro:af_heart"
vad_threshold = 0.4
"""

PROFILES: tuple[dict[str, object], ...] = (
    {"personality": "  Calm and É.\n"},
    {"voice": "kokoro:bm_george"},
    {"fallback_voice": "kokoro:af_heart"},
    {"fallback_voice": ""},
    {"personality": "x" * 4000, "voice": "kokoro:af_heart", "fallback_voice": "kokoro:am_adam"},
    {"personality": "", "something": "else"},
    {},
    {"personality": "x" * 5000},
    {"personality": 5},
    {"personality": None},
    {"voice": ""},
    {"voice": "kokoro:nobody"},
    {"voice": ["kokoro:af_heart"]},
    {"voice": "af_heart"},
    {"fallback_voice": "nobody"},
    {"fallback_voice": False},
    {"personality": "never saved", "voice": "nobody"},
    {"personality": "a\0b"},
    {"personality": 'quoted " \\ \u2028 and\r\nlines \x7f'},
    {"voice": "bluetts:guest"},
)


@pytest.mark.parametrize("side", [False, True], indirect=True)
@pytest.mark.parametrize("settings", ["", SETTINGS], ids=["none", "some"])
def test_a_profile_is_read_and_changed_alike(side: Side, settings: str) -> None:
    if settings:
        file = profile.settings_path(root_of(side))
        file.parent.mkdir(parents=True)
        file.write_text(settings)
    first = same(side, "at first", get("/api/profile", "tester"))
    assert ("Friday" in first) == bool(settings)
    assert "/home/" not in first
    saved = 0
    for number, body in enumerate(PROFILES):
        told = same(side, f"change {number}", post("/api/profile", body, "tester"))
        saved += " 200 " in told
        same(side, f"after {number}", get("/api/profile", "tester"))
        texts = text_of(profile.settings_path(root_of(side)))
        held(number, texts)
    assert saved >= 7
    if settings:
        kept = profile.settings_path(root_of(side)).read_text()
        assert "# The user's own words." in kept
        assert "Friday" in kept
    # Nobody else's, and nobody else sees it.
    assert not profile.settings_path(root_of(side, "owner")).exists()
    theirs = same(side, "the owner's", get("/api/profile", "owner"))
    assert "Friday" not in theirs
    modes = {
        name: about.split()[0] for name, about in below(root_of(side)).items() if "config" in name
    }
    held("modes", modes)


def text_of(file: Path) -> str:
    return file.read_text("utf-8") if file.exists() else ""


def test_settings_that_cannot_be_read_are_told_and_left_alone(side: Side) -> None:
    for number, broken in enumerate(
        (b"version = ", b"[audio]\nvoice = 5\n", b"schema_version = 9999\n", b"[no]\nx = 1\n")
    ):
        file = profile.settings_path(root_of(side))
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(broken)
        assert " 409 " in same(side, f"read {number}", get("/api/profile", "tester"))
        changing = post("/api/profile", {"personality": "x"}, "tester")
        assert " 400 " in same(side, f"change {number}", changing)
        assert profile.settings_path(root_of(side)).read_bytes() == broken


@pytest.mark.parametrize("part", ["config", "config/jarvis", "config/jarvis/config.toml", "state"])
def test_a_link_in_place_of_a_folder_or_file_reaches_nobody_else(side: Side, part: str) -> None:
    seed(side)
    theirs = profile.settings_path(root_of(side, "owner"))
    theirs.parent.mkdir(parents=True)
    theirs.write_text('[persona]\npersonality = "The owner\'s alone."\n', encoding="utf-8")
    ours, theirs = root_of(side) / part, root_of(side, "owner") / part
    ours.parent.mkdir(parents=True, exist_ok=True)
    if ours.exists():
        ours.rename(side.site.root / "aside")
    ours.symlink_to(theirs)
    before = below(root_of(side, "owner"))
    for name, step in (
        ("profile", get("/api/profile", "tester")),
        ("change", post("/api/profile", {"personality": "x"}, "tester")),
        ("memories", get("/api/memories", "tester")),
        (
            "a note",
            post("/api/notes/forget", {"notes": [{"number": 1, "text": "owner"}]}, "tester"),
        ),
        (
            "a memory",
            post("/api/memories/forget", {"memories": [{"id": 1, "stamp": STAMP}]}, "tester"),
        ),
    ):
        told = plain_memories(side, name, step)
        assert "owner" not in told.lower()
        if (name in {"profile", "change"}) == part.startswith("config"):
            assert " 200 " not in told.partition("\r\n")[0], name
    assert below(root_of(side, "owner")) == before


def test_the_lock_of_the_settings_is_no_link(side: Side) -> None:
    lock = profile.settings_path(root_of(side)).with_name(".config.toml.lock")
    lock.parent.mkdir(parents=True)
    made = side.site.root / "made.lock"
    lock.symlink_to(made)
    changed = reply(side, post("/api/profile", {"personality": "x"}, "tester")(side))[0]
    assert not changed.startswith("HTTP/1.1 200 ")
    assert not made.exists()


def test_settings_that_are_no_text_are_unread_too(side: Side) -> None:
    file = profile.settings_path(root_of(side))
    file.parent.mkdir(parents=True)
    file.write_bytes(b"\xff\xfe")
    for step, status in (
        (get("/api/profile", "tester"), 409),
        (post("/api/profile", {"personality": "x"}, "tester"), 400),
    ):
        head = reply(side, step(side))[0]
        assert head.startswith(f"HTTP/1.1 {status} ")
    assert file.read_bytes() == b"\xff\xfe"


def test_a_pipe_in_place_of_the_settings_holds_nobody_up(side: Side) -> None:
    file = profile.settings_path(root_of(side))
    file.parent.mkdir(parents=True)
    os.mkfifo(file)
    began = time.monotonic()
    assert reply(side, get("/api/profile", "tester")(side))[0].startswith("HTTP/1.1 409 ")
    assert time.monotonic() - began < 3


def test_two_changes_at_once_lose_nothing(side: Side) -> None:
    """One changes the personality while the other changes the fallback voice, many times."""
    voices = ("kokoro:af_heart", "kokoro:bm_george")

    def change(name: str, values: tuple[str, ...]) -> None:
        for value in values:
            step = post("/api/profile", {name: value}, "tester")
            assert reply(side, step(side))[0].startswith("HTTP/1.1 200 ")

    ways = (("personality", tuple(map(str, range(25)))), ("fallback_voice", voices * 12))
    with ThreadPoolExecutor(2) as pool:
        for done in [pool.submit(change, *way) for way in ways]:
            done.result(50)
    saved = profile.settings(root_of(side))
    assert (saved.persona.personality, saved.audio.fallback_voice) == ("24", voices[1])


# Memories and notes.

QUERIES = (
    "",
    "?q=dana",
    "?q=DANA%20tea",
    "?q=%E8%8C%B6",
    "?q=stra%C3%9Fe",
    "?q=STRASSE",
    "?q=french",
    "?q=%C3%89",
    "?q=%22%20OR%20*",
    "?q=nothing+like+it",
    "?q=" + "x" * 500,
    "?q=%FF",
    "?q=+++",
    "?q=a&q=b",
    "?offset=1",
    "?offset=50",
    f"?offset={MAX_ITEMS}",
    f"?offset={MAX_ITEMS + 1}",
    "?offset=007",
    "?offset=",
    "?offset=-1",
    "?offset=%2B1",
    "?offset=1.0",
    "?offset=x",
    "?offset=%D9%A1",
    "?offset=1&offset=2",
    "?offset=" + "9" * 5000,
    "?a=1&b=2&c=3&d=4&e=5",
    "?q=tea&offset=1&x=y",
)


def test_memories_are_listed_and_searched_alike(side: Side) -> None:
    seed(side, count=60)
    replies = [
        plain_memories(side, f"list {query[:20]}", get(f"/api/memories{query}", "tester"))
        for query in QUERIES
    ]
    assert "Dana" in replies[1]
    assert '"more": true' in replies[0]
    assert sum(" 400 " in told for told in replies) == 10
    plain_memories(side, "the owner's", get("/api/memories", "owner"))


def plain_memories(side: Side, name: str, step: Step) -> str:
    """Compare a list of memories without the moment each was saved at, and so its stamp."""
    told = re.sub(r'"stamp": "[0-9a-f]{64}"', "STAMP", words(side, step))
    told = re.sub(r'"(\w+)": "\d{4}-\d\d-\d\d[^"]*"', r'"\1": "WHEN"', told)
    held(name, told)
    return told


def test_what_is_forgotten_is_what_was_listed(side: Side) -> None:
    seed(side)
    found = cast("list[dict[str, object]]", said(side, get("/api/memories", "tester"))["memories"])
    side.kept |= {f"stamp {one['id']}": str(one["stamp"]) for one in found}
    listed = [one["id"] for one in found]
    held("listed", listed)
    last, middle, first = listed
    known = {"id": middle, "stamp": "$"}

    def forget(*these: object) -> Step:
        def step(side: Side) -> str:
            named = [
                one | {"stamp": side.kept[f"stamp {one['id']}"]}
                if isinstance(one, dict) and one.get("stamp") == "$"
                else one
                for one in these
            ]
            return post("/api/memories/forget", {"memories": named}, "tester")(side)

        return step

    odd: tuple[object, ...] = (
        {"id": first},
        {"stamp": STAMP},
        {"id": str(first), "stamp": STAMP},
        {"id": 0, "stamp": STAMP},
        {"id": -1, "stamp": STAMP},
        {"id": True, "stamp": STAMP},
        {"id": 1.0, "stamp": STAMP},
        {"id": first, "stamp": STAMP[1:]},
        {"id": first, "stamp": None},
        5,
        None,
    )
    for number, one in enumerate(odd):
        told = same(side, f"odd {number}", forget(known, one))
        assert " 400 " in told
    for name, body in (("no list", {"memories": {}}), ("none", {"memories": []}), ("nothing", {})):
        assert " 400 " in same(side, name, post("/api/memories/forget", body, "tester"))
    many = [{"id": n, "stamp": STAMP} for n in range(1000, 1101)]
    assert " 400 " in same(side, "too many", forget(*many))
    assert " 200 " in same(side, "as many as may be", forget(*many[1:]))
    told = same(
        side,
        "one of three",
        forget(known, {"id": first, "stamp": STAMP}, {"id": 99, "stamp": STAMP}),
    )
    assert f'"forgotten": [{middle}], "changed": [{first}], "count": 2' in told
    assert '"forgotten": []' in same(side, "again", forget(known))
    twice = ({"id": last, "stamp": STAMP}, {"id": last, "stamp": "$"})
    assert f'"forgotten": [{last}]' in same(side, "the later one counts", forget(*twice))
    logs = audit(side)
    held("logs", logs)
    assert [line["ids"] for line in logs] == [[middle], [last]]
    assert said(side, get("/api/memories", "owner"))["count"] == 1
    kept = b"".join(
        file.read_bytes() for file in (root_of(side) / "state").rglob("*") if file.is_file()
    )
    assert b"Prefers tea" not in kept


def test_a_memory_that_is_gone_already_leaves_no_copy_from_before(side: Side) -> None:
    seed(side)
    file = root_of(side) / "state/jarvis/memory.sqlite"
    copy = file.with_name(file.name + contract.MEMORY["backup"])
    with closing(sqlite3.connect(copy)) as db:
        db.execute(f"PRAGMA application_id = {contract.MEMORY['backup_mark']}")
        db.execute("CREATE TABLE before (words)")
        db.commit()
    body = {"memories": [{"id": 99, "stamp": STAMP}]}
    told = same(side, "gone already", post("/api/memories/forget", body, "tester"))
    assert '"forgotten": [], "changed": [], "count": 3' in told
    assert not copy.exists()


def test_what_went_is_noted_also_when_a_later_memory_stays(side: Side) -> None:
    seed(side)
    found = cast("list[dict[str, object]]", said(side, get("/api/memories", "tester"))["memories"])
    these = [{"id": one["id"], "stamp": one["stamp"]} for one in found]
    first, second, _third = (one["id"] for one in these)
    with closing(sqlite3.connect(root_of(side) / "state/jarvis/memory.sqlite")) as db:
        db.execute(
            "CREATE TRIGGER stays BEFORE DELETE ON memories"
            f" WHEN old.id = {second} BEGIN SELECT RAISE(ABORT, 'stays'); END"
        )
    text = reply(side, post("/api/memories/forget", {"memories": these}, "tester")(side))
    assert text[0].startswith("HTTP/1.1 500 ")
    assert json.loads(text[1])["error"] == contract.TEXTS["memories"]["kept"]
    assert [line["ids"] for line in audit(side)] == [[first]]
    assert said(side, get("/api/memories", "tester"))["count"] == 2


def test_a_copy_that_is_not_the_stores_own_stays_and_is_told(side: Side) -> None:
    """Jarvis deletes no file that it did not make, so not every copy is gone."""
    seed(side)
    file = root_of(side) / "state/jarvis/memory.sqlite"
    copy = file.with_name(file.name + contract.MEMORY["backup"])
    copy.write_bytes(b"somebody else's")
    found = cast("list[dict[str, object]]", said(side, get("/api/memories", "tester"))["memories"])
    these = [{"id": found[0]["id"], "stamp": found[0]["stamp"]}]
    text = reply(side, post("/api/memories/forget", {"memories": these}, "tester")(side))
    assert text[0].startswith("HTTP/1.1 500 ")
    assert json.loads(text[1])["error"] == contract.TEXTS["memories"]["kept"]
    assert copy.read_bytes() == b"somebody else's"
    assert [line["ids"] for line in audit(side)] == [[found[0]["id"]]]


def audit(side: Side) -> list[dict[str, object]]:
    file = root_of(side) / "state/jarvis/audit.jsonl"
    assert file.stat().st_mode & 0o777 == 0o600
    lines = [json.loads(line) for line in file.read_text().splitlines()]
    for line in lines:
        assert re.fullmatch(r"[0-9a-f-]{8,36}", line.pop("request_id")), line
        assert line.pop("ts" if "ts" in line else "time")
    return lines


def test_notes_are_forgotten_as_they_were_listed(side: Side) -> None:
    seed(side)
    first = {"number": 1, "text": NOTES[0]}

    def forget(*these: object) -> Step:
        return post("/api/notes/forget", {"notes": list(these)}, "tester")

    odd: tuple[object, ...] = (
        {"number": 1},
        {"text": "x"},
        {"number": "1", "text": "x"},
        {"number": 0, "text": "x"},
        {"number": 10_000, "text": "x"},
        {"number": True, "text": "x"},
        {"number": 1.0, "text": "x"},
        {"number": 1, "text": ""},
        {"number": 1, "text": "x" * 5000},
        {"number": 1, "text": 5},
        "x",
        None,
    )
    for number, one in enumerate(odd):
        assert " 400 " in same(side, f"odd {number}", forget(first, one))
    for name, body in (("no list", {"notes": "x"}), ("none", {"notes": []}), ("nothing", {})):
        assert " 400 " in same(side, name, post("/api/notes/forget", body, "tester"))
    assert " 400 " in same(side, "too many", forget(*[first] * 500))
    told = same(
        side, "two", forget(first, {"number": 2, "text": "other"}, {"number": 9, "text": "x"})
    )
    assert '{"forgotten": [1], "changed": [2, 9]}' in told
    assert '{"forgotten": [], "changed": [1]}' in same(side, "again", forget(first))
    files = (root_of(side) / "state/jarvis/notes.json").read_text()
    held("files", re.sub(r'("at": )\d+', r"\1AT", files))
    logs = audit(side)
    held("logs", logs)
    assert [line["numbers"] for line in logs] == [[1]]
    assert notes_of(root_of(side)).notes() == [*NOTES[1:]]
    assert notes_of(root_of(side, "owner")).notes() == ["owner"]


@pytest.mark.parametrize("kept", ["no JSON", '{"version": 99, "notes": []}'])
def test_notes_that_cannot_be_read_are_set_aside_before_a_change(side: Side, kept: str) -> None:
    body = {"notes": [{"number": 1, "text": NOTES[0]}]}
    seed(side)
    (root_of(side) / "state/jarvis/notes.json").write_text(kept, "utf-8")
    told = same(side, "forget", post("/api/notes/forget", body, "tester"))
    assert '"forgotten": [], "changed": [1]' in told
    (aside,) = (root_of(side) / "state/jarvis").glob("notes.json.bad-*")
    assert aside.read_text("utf-8") == kept
    assert not (root_of(side) / "state/jarvis/notes.json").exists()


def test_both_languages_forget_at_the_same_moment_and_lose_nothing(side: Side) -> None:
    """Python saves notes and memories while the program forgets others."""
    root = root_of(side)
    notes = notes_of(root)
    store = MemoryStore(state_folder(root) / "memory.sqlite")
    for number in range(12):
        store.save(f"{number * 7919:x} old")
    old = cast("list[dict[str, object]]", said(side, get("/api/memories", "tester"))["memories"])
    notes.save(["stays"])

    def in_python() -> None:
        for number in range(12):
            store.save(f"{number * 7919 + 1:x} new")
            notes_of(root).save(["stays", f"n{number}"])

    def in_rust() -> None:
        for one in old:
            body = {"memories": [{"id": one["id"], "stamp": one["stamp"]}]}
            answer = said(side, post("/api/memories/forget", body, "tester"))
            assert answer["forgotten"] == [one["id"]]
            said(
                side, post("/api/notes/forget", {"notes": [{"number": 2, "text": "n3"}]}, "tester")
            )

    with ThreadPoolExecutor(2) as pool:
        for done in [pool.submit(in_python), pool.submit(in_rust)]:
            done.result(50)
    assert sorted(one.text for one in store.newest(50)) == sorted(
        f"{n * 7919 + 1:x} new" for n in range(12)
    )
    assert notes.notes()[0] == "stays"


def test_a_memory_file_that_is_none_is_told_and_logged_without_its_words(side: Side) -> None:
    file = root_of(side) / "state/jarvis/memory.sqlite"
    file.parent.mkdir(parents=True)
    file.write_bytes(b"private words that are no database " * 100)
    assert " 500 " in same(side, "list", get("/api/memories", "tester"))
    body = {"memories": [{"id": 1, "stamp": STAMP}]}
    assert " 500 " in same(side, "forget", post("/api/memories/forget", body, "tester"))
    assert "private words" not in log_text()
    told = [line for line in log_text().splitlines() if "web.memories." in line]
    assert [json.loads(line)["error"] for line in told] == ["file", "file"]
    assert str(side.site.root) not in "".join(
        line for line in log_text().splitlines(keepends=True) if "web.memories." in line
    )


# Pictures.


def send(
    side: Side,
    body: bytes,
    who: str = "tester",
    *,
    kind: str = "image/png",
    extra: str = "",
    origin: str = SITE,
    length: int | None = None,
) -> tuple[str, dict[str, object]]:
    """Send a picture, and return the reply's head and what it says."""
    cookie = f"Cookie: __Host-jarvis-chat={side.kept[who]}\r\n" if who else ""
    length = len(body) if length is None else length
    head = f"POST /api/image HTTP/1.1\r\nHost: chat.example.test\r\n{cookie}Origin: {origin}\r\n"
    head += f"Content-Type: {kind}\r\nContent-Length: {length}\r\n{extra}\r\n"
    with socket.create_connection(("127.0.0.1", side.port), timeout=20) as client:
        client.sendall(head.encode())
        with contextlib.suppress(ConnectionError):  # it was refused before it came
            client.sendall(body)
        told = b""
        while part := client.recv(65536):
            told += part
    begin, _, rest = told.partition(b"\r\n\r\n")
    said = json.loads(rest)
    if "image" in said:
        assert re.fullmatch(r"[0-9a-f]{32}", said["image"])
        side.kept["picture"] = said["image"]
        said["image"] = "ID"
    return re.sub(r"\r\n(Date|Content-Length): [^\r]+", "", begin.decode()), said


def drawn(form: str, size: tuple[int, int] = (64, 48), mode: str = "RGB", **how: object) -> bytes:
    """Draw something with a corner of its own and soft colours in it."""
    image = Image.linear_gradient("L").resize(size)
    red, green = image, image.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
    full = Image.merge("RGB", (red, green, Image.new("L", size, 90)))
    full.paste((255, 0, 0), (0, 0, size[0] // 4, size[1] // 4))
    if "A" in mode:
        full.putalpha(image)
    kept = io.BytesIO()
    full.convert(mode).save(kept, form, **how)
    return kept.getvalue()


def turned(form: str, number: int, size: tuple[int, int] = (64, 48)) -> bytes:
    exif = Image.Exif()
    exif[0x0112] = number
    exif[0x010E] = "a private place"
    return drawn(form, size, exif=exif)


def in_xmp(number: int) -> bytes:
    words = f'<x:xmpmeta xmlns:x="adobe:ns:meta/"><a tiff:Orientation="{number}"/></x:xmpmeta>'
    return drawn("JPEG", xmp=words.encode())


def frames(form: str, mode: str = "RGB", **how: object) -> bytes:
    kept = io.BytesIO()
    one, two = (Image.new("RGB", (40, 30), colour) for colour in ("red", "blue"))
    one.paste((0, 255, 0), (0, 0, 10, 10))
    if mode == "RGBA":
        one.putalpha(90)
        two.putalpha(90)
    one.save(kept, form, save_all=True, append_images=[two], **how)
    return kept.getvalue()


def turned_frames(number: int) -> bytes:
    exif = Image.Exif()
    exif[0x0112] = number
    return frames("WEBP", exif=exif, lossless=True)


GOOD: dict[str, Callable[[], bytes]] = {
    "png": lambda: drawn("PNG"),
    "png with alpha": lambda: drawn("PNG", mode="RGBA"),
    "png in grey": lambda: drawn("PNG", mode="L"),
    "png in grey with alpha": lambda: drawn("PNG", mode="LA"),
    "png of a palette": lambda: drawn("PNG", mode="P"),
    "png in black and white": lambda: drawn("PNG", mode="1"),
    "png interlaced by size": lambda: drawn("PNG", (1, 1)),
    "jpeg": lambda: drawn("JPEG", quality=95),
    "jpeg in grey": lambda: drawn("JPEG", mode="L"),
    "jpeg progressive": lambda: drawn("JPEG", progressive=True),
    "gif": lambda: drawn("GIF"),
    "gif that moves": lambda: frames("GIF"),
    "webp": lambda: drawn("WEBP"),
    "webp without loss": lambda: drawn("WEBP", mode="RGBA", lossless=True),
    "webp that moves": lambda: frames("WEBP"),
    "bmp": lambda: drawn("BMP"),
    "wide": lambda: drawn("PNG", (3001, 40)),
    "tall with alpha": lambda: drawn("PNG", (40, 3001), mode="RGBA"),
    **{f"turned {n}": lambda n=n: turned("JPEG", n) for n in range(1, 9)},
    "turned and long": lambda: turned("JPEG", 6, (3111, 3)),
    "turned png": lambda: turned("PNG", 6),
    "turned webp": lambda: turned("WEBP", 6),
    "turned webp that moves": lambda: turned_frames(6),
    "turned in xmp": lambda: in_xmp(6),
    "turned by no known number": lambda: turned("JPEG", 9),
}
PICTURES = Path(__file__).parent / "fixtures" / "web" / "pictures"  # as Python kept them
# How far a colour may be off after another decoder, scaler or JPEG: of 255, on average.
CLOSE = {"jpeg": 1.5, "webp": 1.5, "turned": 1.5, "wide": 0.6, "tall": 1.0}


@pytest.mark.parametrize("name", GOOD)
def test_a_picture_is_kept_as_python_kept_it(side: Side, name: str) -> None:
    body = GOOD[name]()
    head, told = send(side, body, kind="image/jpeg")
    assert " 200 " in head, told
    (file,) = uploads_folder(root_of(side)).iterdir()
    assert (file.stem, told["image"]) == (side.kept["picture"], "ID")
    assert (file.stat().st_mode & 0o777, file.parent.stat().st_mode & 0o777) == (0o600, 0o700)
    assert b"private" not in file.read_bytes()
    held("replies", (head, told))
    (before,) = PICTURES.glob(f"{name.replace(' ', '_')}.*")
    with Image.open(file) as image, Image.open(before) as python:
        assert not image.getexif()
        assert (file.suffix, image.size) == (before.suffix, python.size)
        assert (image.mode == "RGBA") == (python.mode == "RGBA")
        off = far(python.convert("RGBA"), image.convert("RGBA"))
    assert off <= next((most for word, most in CLOSE.items() if name.startswith(word)), 0), off


def far(one: Image.Image, other: Image.Image) -> float:
    """Return how far two pictures are apart on black, where what is not seen counts for nothing."""
    plain = []
    for image in (one, other):
        black = Image.new("RGBA", image.size, "black")
        plain.append(Image.alpha_composite(black, image).convert("RGB"))
    return max(ImageStat.Stat(ImageChops.difference(*plain)).mean)


def test_a_large_photo_is_kept_as_a_jpeg_by_both(side: Side) -> None:
    noise = Image.effect_noise((2000, 1800), 30)
    full = Image.merge("RGB", (noise, noise, noise))
    kept = io.BytesIO()
    full.save(kept, "PNG")
    assert kept.tell() > 3 * 1024 * 1024
    head, told = send(side, kept.getvalue())
    assert (" 200 " in head, told["mime"]) == (True, "image/jpeg")
    (file,) = uploads_folder(root_of(side)).iterdir()
    with Image.open(file) as image:
        assert (image.format, image.size) == ("JPEG", (2000, 1800))
        assert far(full.convert("RGBA"), image.convert("RGBA")) < 12


SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
BAD: dict[str, Callable[[], bytes]] = {
    "words": lambda: b"not a picture",
    "a drawing with a script": lambda: SVG,
    "a page": lambda: b"<!doctype html><script>alert(1)</script>",
    "half a png": lambda: drawn("PNG", (400, 300))[:1000],
    "half a jpeg": lambda: drawn("JPEG", (400, 300))[:-500],
    "half a webp": lambda: drawn("WEBP", (400, 300))[:-200],
    "the head of a png": lambda: drawn("PNG")[:20],
    "the head of a gif": lambda: b"GIF89a",
    "a tiff": lambda: drawn("TIFF"),
    "an icon": lambda: drawn("ICO"),
    "too many pixels": lambda: drawn("PNG", (6000, 4001), mode="1", optimize=True),
}


@pytest.mark.parametrize("name", BAD)
def test_what_is_no_picture_is_refused_alike_and_leaves_nothing(side: Side, name: str) -> None:
    body = BAD[name]()
    answer = send(side, body)
    held("replies", answer)
    assert " 422 " in answer[0]
    assert not any(uploads_folder(root_of(side)).glob("*"))


def part(kind: bytes, data: bytes) -> bytes:
    ends = zlib.crc32(kind + data).to_bytes(4)
    return len(data).to_bytes(4) + kind + data + ends


def test_a_small_file_cannot_ask_for_much_memory(side: Side) -> None:
    """The colour profile of this picture is a gigabyte of zeros, packed."""
    million = 1 << 20
    packer = zlib.compressobj(9, wbits=-15)
    block = packer.compress(bytes(million)) + packer.flush(zlib.Z_FULL_FLUSH)
    size = 1024 * million
    ends = b"\x03\0" + (size % 65521 << 16 | 1).to_bytes(4)
    profile = part(b"iCCP", b"x\0\0" + b"\x78\xda" + block * 1024 + ends)
    body = drawn("PNG")
    head = send(side, body[:33] + profile + body[33:])[0]
    assert " 200 " in head or " 422 " in head
    status = Path(f"/proc/{side.server.pid}/status").read_text(encoding="utf-8")
    assert int(re.findall(r"VmHWM:\s+(\d+)", status)[0]) < 600 * 1024


def test_a_picture_that_its_decoder_fails_on_is_answered(side: Side) -> None:
    body = bytearray(frames("WEBP", "RGBA", quality=50))
    at = body.index(b"ANMF")
    body[at + 14] = 3  # so wide is the first frame now, and not the picture in it
    head, told = send(side, bytes(body))
    assert " 422 " in head
    assert told["error"] == contract.TEXTS["picture"]["broken"].format(name="image")
    assert " 200 " in send(side, drawn("PNG"))[0]


def test_who_may_not_send_a_picture_is_told_alike(side: Side) -> None:
    body = drawn("PNG")
    for name, how in {
        "stranger": {"who": ""},
        "before the terms": {"who": "second"},
        "revoked": {"who": "gone"},
        "from elsewhere": {"origin": "https://evil.example"},
        "another kind": {"kind": "text/plain"},
        "a drawing": {"kind": "image/svg+xml"},
        "no kind": {"kind": ""},
        "with a charset": {"kind": "Image/PNG; charset=x"},
        "nothing": {"length": 0},
        "too much": {"length": MAX_IMAGE_BYTES + 1},
        "far too much": {"length": 10**12},
        "as much as a number holds": {"length": 2**64 - 1},
    }.items():
        answer = send(side, body, **how)  # ty: ignore[invalid-argument-type] - by name
        held(name, answer)
        assert (" 200 " in answer[0]) == (name == "with a charset"), name
    maintenance.switch(side.site.root, closed=True)
    answer = send(side, body)
    held("replies", answer)
    assert " 503 " in answer[0]


def test_no_picture_is_taken_for_a_model_that_sees_none(side: Side) -> None:
    side.site.chat.vision = False
    answer = send(side, drawn("PNG"))
    held("replies", answer)
    assert " 404 " in answer[0]
    assert not any(uploads_folder(root_of(side)).glob("*"))


def test_a_paused_account_is_answered_alike(side: Side) -> None:
    side.site.usage_store().pause(side.kept["tester profile"], paused=True, actor="a test")
    answer = send(side, drawn("PNG"))
    held("replies", answer)
    assert " 200 " in answer[0]  # it starts no request with one
    for path in LOOKS[:2]:
        same(side, path, get(path, "tester"))


def test_so_many_pictures_in_a_while_and_one_at_a_time(side: Side) -> None:
    body = drawn("PNG", (4, 4))
    with half_sent(side, body):
        side.kept["busy"] = repr(send(side, body))
        assert " 200 " in send(side, body, "owner")[0]
    time.sleep(0.3)  # whoever left is no longer in the way
    side.kept["heads"] = repr([send(side, body)[0] for _ in range(UPLOADS_PER_WINDOW)])
    assert len(list(uploads_folder(root_of(side)).iterdir())) == MAX_PENDING_IMAGES
    assert " 429 " in side.kept["busy"]
    assert side.kept["heads"].count(" 200 ") == UPLOADS_PER_WINDOW - 1
    held("busy", (side.kept["busy"], side.kept["heads"]))


@contextmanager
def half_sent(side: Side, body: bytes) -> Generator[socket.socket]:
    """Send the first half of a picture, and wait until the server has it."""
    head = f"POST /api/image HTTP/1.1\r\nHost: chat.example.test\r\nOrigin: {SITE}\r\n"
    head += f"Cookie: __Host-jarvis-chat={side.kept['tester']}\r\nContent-Type: image/png\r\n"
    with socket.create_connection(("127.0.0.1", side.port), timeout=12) as client:
        client.sendall(f"{head}Content-Length: {len(body)}\r\n\r\n".encode())
        client.sendall(body[: len(body) // 2])
        time.sleep(0.3)
        yield client


def test_a_picture_that_stops_coming_is_given_up(side: Side) -> None:
    began = time.monotonic()
    with half_sent(side, drawn("PNG")) as client:
        told = alike(client.makefile("rb").read().decode())
    assert 4 < time.monotonic() - began < 9
    assert " 200 " in send(side, drawn("PNG"))[0]  # and is no longer in the way
    held("all", told)
    assert told.startswith("HTTP/1.1 408 ")


def test_whoever_is_revoked_while_a_picture_comes_keeps_nothing(side: Side) -> None:
    body = drawn("PNG")
    with half_sent(side, body) as client:
        side.store.revoke_entry("google", TESTER)
        client.sendall(body[len(body) // 2 :])
        assert client.recv(100).startswith(b"HTTP/1.1 401 ")
    assert not list(uploads_folder(root_of(side)).glob("*"))


def test_a_picture_counts_against_what_an_account_may_send(side: Side) -> None:
    body = drawn("PNG", (400, 300))
    names = ("tier", "paused", "five_hours", "week", "upload", "download")

    def used() -> dict[str, object]:
        whole = cast("dict[str, object]", said(side, get("/api/usage", "tester"))["usage"])
        return {name: whole[name] for name in names}

    before = used()
    assert " 200 " in send(side, body)[0]
    after = used()
    spent = re.sub(r"'resets': [\d.]+", "", repr((before, after)))
    held("spent", spent)
    assert f"'used': {5000 + len(body)}" in spent


# Diagnostics.


@pytest.mark.parametrize("side", [False, True], indirect=True)
def test_diagnostics_show_what_they_showed_and_no_more(
    side: Side,
) -> None:
    for who in ("tester", "owner"):
        head, body = reply(side, get("/api/diagnostics", who)(side))
        held("head", re.sub(r"\r\n(Date|Content-Length): [^\r]+", "", head))
        told = json.loads(body)
        assert list(told) == ["version", "services", "recorded", "hardware", "terms"]
        assert told["terms"] == TERMS_VERSION
        cpu, ram, gpu = (told["hardware"][part] for part in ("cpu", "ram", "gpu"))
        del told["hardware"]
        held("all", told)
        assert list(cpu) == ["name", "threads", "cores", "percent", "temp_c"]
        assert cpu["threads"] == os.cpu_count()
        memory = dict(re.findall(r"(\w+):\s+(\d+) kB", Path("/proc/meminfo").read_text("ascii")))
        assert ram["total"] == int(memory["MemTotal"]) * 1024
        used = ram["total"] - int(memory["MemAvailable"]) * 1024
        assert ram == {"used": pytest.approx(used, rel=0.2), "total": ram["total"]}
        if gpu is not None:
            assert list(gpu) == ["name", "percent", "vram_used", "vram_total", "temp_c"]


@pytest.mark.parametrize("status", [200, 500, 0])
def test_the_search_service_is_asked_alike_and_never_searched(tmp_path: Path, status: int) -> None:
    heard: list[str] = []

    class Search(BaseHTTPRequestHandler):
        @override
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            heard.append(self.path)
            self.send_response(status)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"OK")

    with ThreadingHTTPServer(("127.0.0.1", 0), Search) as service, socket.socket() as nobody:
        nobody.bind(("127.0.0.1", 0))
        at = f"http://127.0.0.1:{service.server_address[1]}"
        threading.Thread(target=service.serve_forever, daemon=True).start()
        if not status:
            at = f"http://127.0.0.1:{nobody.getsockname()[1]}"
        with serving(tmp_path, search=at) as side:
            look = get("/api/diagnostics", "tester")
            told = [cast("list[object]", said(side, look)["services"]) for _ in range(3)]
        service.shutdown()
    assert {"id": "search", "state": "available" if status == 200 else "unavailable"} in told[0]
    assert told[1:] == told[:2]
    assert heard == (["/healthz"] if status else [])  # once, not at every look


# All of it.


def test_both_servers_log_the_same_and_note_the_same_activity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    program = Path(os.environ.get("JARVIS_TOOLS_PROGRAM", toolprogram.BUILT))
    if not program.is_file():  # it keeps the memories
        pytest.skip("jarvis-tools is not built (host-rs/)")
    monkeypatch.setattr(toolprogram, "BUILT", program)
    last = "ab" * 16
    with serving(tmp_path) as side:
        side.site.chat.vision = True
        seed(side)
        for step in (
            *(get(path, who) for path in LOOKS for who in ("", "tester", "second")),
            *(post(path, {"personality": "Private words"}, "tester") for path in CHANGES),
        ):
            side.send(step(side))
        send(side, drawn("PNG"))
        send(side, b"private picture")
        side.send(get("/api/profile", extra=f"Jarvis-Request: {last}\r\n")(side))
        assert wait_until(lambda: last in log_text())
        assert "rivate" not in log_text()
        lines = alike_lines(side)
        people = cast("list[dict[str, object]]", said(side, get("/api/access", "owner"))["entries"])
        # Listed by who was seen last, to the second, which a run may cross.
        activity = {str(one["label"]): one["last_activity"] for one in people}
    held("lines", lines)
    held("activity", activity)
    assert "Updated memory" in str(activity)


def test_python_answers_none_of_it_any_more(side: Side) -> None:
    seed(side)
    for path in (*LOOKS, "/device"):
        assert reply(side, get(path, "tester")(side))[0].startswith("HTTP/1.1 200 ")
    assert " 200 " in send(side, drawn("PNG"))[0]
