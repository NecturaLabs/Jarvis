"""The gateway for computers through the Rust program: who is let in, and what each gets."""

import contextlib
import json
import logging
import re
import select
import socket
import sqlite3
import ssl
import threading
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict, Unpack

import pytest
import rust_reports
from front_files import (
    FILES,
    FOLDERS,
    HANDED_ON,
    NAVIGATE,
    OLD,
    READ,
    alike_on_both,
    below,
    files_of,
    in_base64,
    lend,
    quoted,
    seed,
    words,
)
from front_program import needs_program, program
from front_sides import Side, Step, alike, both, get, kept_files, post, serving
from h2.config import H2Configuration
from h2.connection import H2Connection
from h2.events import ResponseReceived
from waiting import settle, wait_until

from jarvis import contract, logfiles
from jarvis.config import ModelConfig
from jarvis.files import alone_in, write_atomic_bytes
from jarvis.model import StrataModel
from jarvis_host.reports import BuiltReports
from jarvis_host.toolprogram import CRASHES, ToolProgram
from jarvis_host.webchat import (
    artifact_api,
    front,
    gateway_workspace,
    maintenance,
    workspace_api,
)
from jarvis_host.webchat.devices import Tokens
from jarvis_host.webchat.gateway import COMPLETIONS
from jarvis_host.webchat.server import Server
from jarvis_host.webchat.terms import TERMS_VERSION
from jarvis_host.webchat.transport import ensure_self_signed_cert
from jarvis_host.webchat.usage import Spent
from jarvis_host.webchat.workspaces import MAX_UPLOAD_BYTES, file_revision

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping

pytestmark = needs_program
WORKSPACE = "/gateway/v1/workspace/"
MIB = 1024 * 1024
USAGE = "/gateway/v1/usage"
WHO = ("owner", "tester", "second", "gone")


def sign_in(side: Side, who: str) -> None:
    """Sign a computer in, and remember its access token."""
    store = side.site.computers()
    device, code = store.start("laptop", "Linux", "1.0")
    assert store.decide(code, "a session", side.kept[f"{who} profile"], allow=True)
    tokens = store.poll(device)
    assert isinstance(tokens, Tokens)
    side.kept[f"{who} computer"] = tokens.access


@pytest.fixture
def sides(tmp_path: Path) -> Generator[tuple[Side, Side]]:
    with both(tmp_path) as servers:
        for side, name in zip(servers, ("python files", "rust files"), strict=True):
            lend(side, tmp_path / name)
            seed(files_of(side))
            (files_of(side, "owner") / "notes.txt").write_bytes(b"the owner's")
            for who in WHO:
                sign_in(side, who)
        yield servers


@pytest.fixture
def handed_on(monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
    """The start of each request the Python server gets."""
    seen: list[bytes] = []
    take = Server.process_request

    def counted(self: Server, request: socket.socket, address: tuple[str, int]) -> None:
        seen.append(request.recv(200, socket.MSG_PEEK))
        take(self, request, address)

    monkeypatch.setattr(Server, "process_request", counted)
    return seen


def _kept(side: Side) -> dict[str, str]:
    """Return what the site keeps, without the token a computer had before its first."""
    kept = kept_files(side.site.root)
    return {name: re.sub(r"'new:[0-9a-f]{16}'", "NEW", words) for name, words in kept.items()}


def ask(
    path: str,
    body: object = None,
    who: str = "tester",
    *,
    extra: str = "",
    bearer: str = "",
) -> Step:
    """Ask as the computer of `who`; "NOW" as the revision is the one its file has then."""

    def step(side: Side) -> str:
        words = ""
        head = f"Authorization: {bearer or 'Bearer ' + side.kept.get(f'{who} computer', '')}\r\n"
        if body is not None:
            sent = body
            if isinstance(body, dict) and body.get("revision") == "NOW":
                now = file_revision((files_of(side) / str(body["path"])).lstat())
                sent = {**body, "revision": now}
            words = sent if isinstance(sent, str) else json.dumps(sent)
            head += f"Content-Type: application/json\r\nContent-Length: {len(words.encode())}\r\n"
        asked = get(path, extra=head + extra)(side)
        return (asked if body is None else asked.replace("GET ", "POST ", 1)) + words

    return step


class More(TypedDict, total=False):
    """What else a step may say of its request."""

    who: str
    extra: str
    bearer: str


def _change(path: str, body: Mapping[str, object], **more: Unpack[More]) -> Step:
    return ask(WORKSPACE + path, body, **more)


LOOKS: list[tuple[str, Step]] = [
    *((f"list {path}", ask(f"{WORKSPACE}files?path={path}")) for path in FOLDERS),
    ("list all", ask(WORKSPACE + "files")),
    ("sizes are not asked for here", ask(WORKSPACE + "files?path=Sub&totals=1")),
    ("sizes, twice", ask(WORKSPACE + "files?totals=1&totals=1")),
    ("list for a page", ask(WORKSPACE + "files?path=nothing", extra=NAVIGATE)),
    (HANDED_ON + "a name that is no text", ask(WORKSPACE + "files?path=odd")),
    *((f"read {name!r}", ask(f"{WORKSPACE}file?path={quoted(name)}")) for name in READ),
    *((f"take {name!r}", ask(f"{WORKSPACE}download?path={quoted(name)}")) for name in READ),
    ("take a folder", ask(WORKSPACE + "download?format=zip&path=Sub")),
    ("take it otherwise", ask(WORKSPACE + "download?format=tar&path=notes.txt")),
    ("only ask", ask(WORKSPACE + "download?format=zip&path=Sub&check=1")),
    ("take", ask(WORKSPACE + "download?path=notes.txt", extra="Sec-Fetch-Site: cross-site\r\n")),
    ("read another's", ask(WORKSPACE + "file?path=notes.txt", who="owner")),
    ("use", ask(USAGE)),
    ("the owner's use", ask(USAGE, who="owner")),
    (HANDED_ON + "use with a query", ask(USAGE + "?a=1")),
    (HANDED_ON + "use with an empty query", ask(USAGE + "?")),
    (HANDED_ON + "use with a fragment", ask(USAGE + "#a")),
    (HANDED_ON + "send to what is read", ask(USAGE, {})),
    (HANDED_ON + "read what is sent to", ask(WORKSPACE + "create")),
    (HANDED_ON + "no such address", ask("/gateway/v1/nothing")),
    ("its sites", ask("/gateway/v1/sites")),
]
CHANGES: list[tuple[str, Step]] = [
    *(
        (f"update {number}", _change("update", body))
        for number, body in enumerate(
            (
                {"path": "edit.txt", "content": "after é\n", "revision": "NOW"},
                {"path": "edit.txt", "content": "again"},
                {"path": "edit.txt", "content": "a\0b", "revision": "NOW", "version": 2},
                {"path": "edit.txt", "content": "again", "version": 2},
                {"path": "edit.txt", "content": "again", "revision": OLD},
                {"path": "edit.txt", "content": "again", "revision": "x"},
                {"path": "edit.txt", "content": "again", "revision": ""},
                {"path": "edit.txt", "content": "again", "revision": None},
                {"path": "edit.txt", "content": "again", "version": 3},
                {"path": "edit.txt", "content": "again", "complete": False},
                {"path": "edit.txt", "content": in_base64(b"\0\xff"), "encoding": "base64"},
                {"path": "edit.txt", "content": "Q", "encoding": "base64"},
                {"path": "edit.txt", "content": 5},
                {"path": "edit.txt"},
                {"content": "x"},
                {"path": "bin.dat", "content": "x", "revision": "NOW", "version": 2},
                {"path": "bin.dat", "content": "x", "revision": "NOW"},
                {"path": "long.txt", "content": "x", "revision": "NOW", "version": 2},
                {"path": "e\u0301.md", "content": "x", "revision": "NOW", "version": 2},
                {"path": "script.sh", "content": "x"},
                {"path": "kept.txt", "content": "x"},
                {"path": "twice.txt", "content": "x"},
                {"path": "nothing", "content": "x"},
                {"path": "nothing", "content": "x", "revision": OLD, "version": 2},
                {"path": "no/such/folder", "content": "x"},
                {"path": "Sub", "content": "x"},
                {"path": "link", "content": "x"},
                {"path": "links/secret.txt", "content": "x"},
                {"path": "../outside/secret.txt", "content": "x"},
                {"path": "artifacts", "content": "x"},
                {"path": "", "content": "x"},
            )
        )
    ),
    *(
        (f"create {number}", _change("create", body))
        for number, body in enumerate(
            (
                {"path": "made.txt", "content": "made é"},
                {"path": "made.txt", "content": "again"},
                {"path": "made.txt", "content": "again", "overwrite": True},
                {"path": "new/folder/made", "content": in_base64(b"\0\xff"), "encoding": "base64"},
                {"path": "made.txt", "content": "again", "revision": OLD},
                {"path": "../made", "content": "x"},
                {},
            )
        )
    ),
    ("create a large one", _change("create", {"path": "large", "content": "x" * 3_000_000})),
    *(
        (f"rename {number}", _change("rename", body))
        for number, body in enumerate(
            (
                {"path": "move.txt", "name": "moved.txt", "revision": "NOW"},
                {"path": "moved.txt", "name": "taken.txt", "revision": "NOW"},
                {"path": "moved.txt", "name": "x", "revision": OLD},
                {"path": "moved.txt", "name": "x"},
            )
        )
    ),
    *(
        (f"{path} {number}", _change(path, body))
        for path in ("delete-if-current", "delete")
        for number, body in enumerate(
            (
                {"path": "gone.txt", "revision": OLD},
                {"path": "gone.txt", "revision": "x"},
                {"path": "gone.txt", "revision": ""},
                {"path": "gone.txt", "revision": None},
                {"path": "gone too.txt"},
                {"path": "gone too.txt", "version": 2},
                {"revision": OLD},
                {"path": f"{path}.txt", "revision": "NOW", "version": 2},
                {"path": f"{path}.txt", "revision": OLD},
                {"path": "drop", "revision": OLD, "recursive": True},
                {"path": "drop"},
                {"path": "drop", "recursive": True},
                {},
            )
        )
    ),
    (HANDED_ON + "a body that is no object", ask(WORKSPACE + "create", "[]")),
    (HANDED_ON + "a body that is no JSON", ask(WORKSPACE + "create", "{")),
    (HANDED_ON + "a body for another query", ask(WORKSPACE + "create?a=1", {})),
    ("change from another site", _change("rename", {}, extra="Origin: https://other.test\r\n")),
]
PLACES = (USAGE, WORKSPACE + "files", WORKSPACE + "download?path=notes.txt")


def test_a_computer_sees_the_same_files_and_use(sides: tuple[Side, Side]) -> None:
    for name, step in LOOKS:
        alike_on_both(sides, name, step, handed_on=name.startswith(HANDED_ON))
    python, rust = (_kept(side) for side in sides)
    assert rust == python


def test_a_computer_makes_the_same_changes(sides: tuple[Side, Side]) -> None:
    for side in sides:
        for name in ("delete.txt", "delete-if-current.txt"):
            (files_of(side) / name).write_bytes(FILES["gone.txt"])
    for name, step in CHANGES:
        alike_on_both(sides, name, step, handed_on=name.startswith(HANDED_ON))
        assert below(files_of(sides[1])) == below(files_of(sides[0])), name
    python, rust = (_kept(side) for side in sides)
    assert rust == python
    transfers = rust["usage.sqlite3 transfer"]
    assert "'cli')" in transfers
    assert "'web')" not in transfers


REPORT = {
    "kind": "report",
    "title": "Tides",
    "sections": [{"name": "Answer", "icon": "summary", "content": "High at **noon**."}],
}
TIDES, OLD_PAGE = "artifacts/research/tides.html", "artifacts/html/page.html"
NOTE = "artifacts/notes/b.md"
CHECKED = {"status": "Checked"}
# What the client sent before the servers built the page (`mutate` in its workspace.rs).
BY_AN_OLD_CLIENT = (
    ("create", {"path": "artifacts/html/b.html", "content": "<p>x", "overwrite": False}),
    ("update", {"path": TIDES, "revision": "NOW", "content": "<p>x"}),
)
REPORTS: list[tuple[str, Step]] = [
    ("make one", _change("create", {"path": TIDES, "report": REPORT, "overwrite": False})),
    ("make it again", _change("create", {"path": TIDES, "report": REPORT})),
    ("read it", ask(f"{WORKSPACE}file?path={TIDES}")),
    ("change it", _change("update", {"path": TIDES, "report": CHECKED, "revision": "NOW"})),
    ("read it changed", ask(f"{WORKSPACE}file?path={TIDES}")),
    *(
        (f"no page {number}", _change(change, body))
        for number, (change, body) in enumerate(
            (
                ("update", {"path": TIDES, "report": CHECKED}),
                ("update", {"path": TIDES, "report": CHECKED, "revision": OLD}),
                ("update", {"path": TIDES, "report": {"titel": "x"}, "revision": "NOW"}),
                ("update", {"path": TIDES, "report": [], "revision": "NOW"}),
                ("update", {"path": "artifacts/plans/no.html", "report": {}, "revision": OLD}),
                ("update", {"path": OLD_PAGE, "report": CHECKED, "revision": "NOW"}),
                ("create", {"path": OLD_PAGE, "report": {**REPORT, "kind": "page"}}),
                ("create", {"path": "artifacts/html/b.html", "report": {**REPORT, "sections": []}}),
                ("create", {"path": "artifacts/html/b.html", "report": REPORT, "content": "x"}),
                ("create", {"path": "artifacts//html/b.HTM", "content": "x", "encoding": "base64"}),
                ("create", {"path": "artifacts/b.html", "report": REPORT}),
                ("create", {"path": "artifacts/notes/b.md", "report": REPORT}),
                ("create", {"path": "site/index.html", "report": REPORT}),
                ("create", {"path": "artifacts/../b.html", "content": "x"}),
                *(
                    ("rename", {"path": NOTE, "name": name, "revision": "NOW"})
                    for name in ("b.html", "b.HTM")
                ),
                ("rename", {"path": "artifacts//notes/b.md", "name": "b.html", "revision": "NOW"}),
            )
        )
    ),
    *(
        (f"no page by an old client: {change}", _change(change, body))
        for change, body in BY_AN_OLD_CLIENT
    ),
    ("a page elsewhere", _change("create", {"path": "site/index.html", "content": "<p>x"})),
    ("an old page is read as it is", ask(f"{WORKSPACE}file?path={OLD_PAGE}")),
    *(
        (f"a {kind} is renamed", _change("rename", {"path": path, "name": name, "revision": "NOW"}))
        for kind, path, name in (("page", OLD_PAGE, "b2.html"), ("note", NOTE, "b2.md"))
    ),
]


needs_reports = pytest.mark.skipif(
    not rust_reports.PROGRAM, reason="JARVIS_TOOLS_PROGRAM names no jarvis-tools"
)


@needs_reports
def test_a_computer_makes_the_same_reports(sides: tuple[Side, Side]) -> None:
    for side in sides:
        page = files_of(side) / OLD_PAGE
        page.parent.mkdir(parents=True, exist_ok=True)
        page.write_text("<p>Made before</p>")
        note = files_of(side) / NOTE
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_text("<script>1</script>")
    for name, step in REPORTS:
        answer = alike_on_both(sides, name, step, handed_on=False)
        assert not (name.startswith("no page") and "200 OK" in answer), name
        if "old client" in name:
            assert "Tell the user to run jarvis update" in answer, name
        assert not (name.startswith("a ") and "200 OK" not in answer), name
    pages = [(files_of(side) / TIDES).read_text() for side in sides]
    assert pages[0] == pages[1]
    assert "Checked" in pages[0]
    kept = {path.name for path in (files_of(sides[1]) / "artifacts").rglob("b*")}
    assert kept == {"b2.html", "b2.md"}


def _report(size: int) -> dict[str, object]:
    """Return a report whose text is `size` characters long."""
    parts = range(-(-size // 30_000))
    section = {"icon": "summary", "content": "word " * (size // len(parts) // 5)}
    return {**REPORT, "sections": [{**section, "name": f"Part {n}"} for n in parts]}


@needs_reports
def test_a_large_report_is_taken_and_one_that_is_too_long_told_so(
    sides: tuple[Side, Side],
) -> None:
    most: int = contract.LIMITS["report"]["all_bytes"]
    create, update = {"path": TIDES}, {"path": TIDES, "revision": "NOW"}
    for name, step, status in (
        ("one of 70,000", _change("create", {**create, "report": _report(70_000)}), 200),
        ("read it", ask(f"{WORKSPACE}file?path={TIDES}"), 200),
        ("one of 90,000", _change("update", {**update, "report": _report(90_000)}), 400),
        (
            "the same without its kind",
            _change("update", {**update, "report": {"sections": _report(90_000)["sections"]}}),
            200,
        ),
        ("too long", _change("create", {**create, "report": _report(most)}), 400),
        ("too long a change", _change("update", {**update, "report": _report(most)}), 400),
        (
            "too long for any",
            _change("create", {**create, "report": {**REPORT, "status": [0] * most * 4}}),
            400,
        ),
        (
            "a large one of another form",
            _change("create", {**create, "report": [_report(70_000)]}),
            400,
        ),
    ):
        said = alike_on_both(sides, name, step, handed_on=False)
        assert f" {status} " in said.splitlines()[0], name
        assert (f"longer than {most} bytes. Shorten it" in said) == name.startswith("too long"), (
            name
        )
    pages = [(files_of(side) / TIDES).read_text() for side in sides]
    assert pages[0] == pages[1]
    assert pages[0].count("word") > 90_000 // 5


@needs_reports
def test_no_page_is_built_for_a_change_that_is_refused_in_any_case(
    sides: tuple[Side, Side],
) -> None:
    for side in sides:
        assert " 200 " in words(side, _change("create", {"path": TIDES, "report": REPORT}))
    # The builder would refuse it: another answer shows that it was not asked.
    wrong = {"path": TIDES, "report": {"titel": "x"}}
    now = {**wrong, "revision": "NOW"}
    refused = [
        ("create", {**wrong, "version": 3}, 400),
        ("create", {**wrong, "revision": OLD}, 400),
        ("update", {**now, "version": 3}, 400),
        ("update", {**now, "complete": False}, 409),
        ("update", {**wrong, "version": 2}, 428),
    ]
    form = "do not have the form of the tool"
    for change, body, status in refused:
        said = alike_on_both(sides, str(body), _change(change, body), handed_on=False)
        assert f" {status} " in said.splitlines()[0], body
        assert form not in said
    for change, body in (("create", wrong), ("update", now)):
        assert form in alike_on_both(sides, change, _change(change, body), handed_on=False)
    for side in sides:
        usage, profile = side.site.usage_store(), side.kept["tester profile"]
        usage.record_transfer(profile, "upload", usage.limits.upload_bytes_per_hour)
    for change, body in (("create", wrong), ("update", now)):
        said = alike_on_both(sides, f"{change}, no more", _change(change, body), handed_on=False)
        assert " 429 " in said.splitlines()[0]


@needs_reports
def test_a_page_is_one_however_its_path_is_written(sides: tuple[Side, Side]) -> None:
    for side in sides:
        assert " 200 " in words(side, _change("create", {"path": TIDES, "report": REPORT}))
        note = files_of(side) / NOTE
        note.parent.mkdir(parents=True)
        note.write_text("<p>x")
    before = [(files_of(side) / TIDES).read_text() for side in sides]
    page = {"content": "<p>x"}
    for end in ("/", "//", "///"):
        for change, body in (
            ("create", {"path": f"artifacts/research/x.html{end}"}),
            ("create", {"path": f"artifacts/research/x.HTML{end}"}),
            ("create", {"path": f"artifacts//research/x.htm{end}"}),
            ("create", {"path": TIDES + end, "overwrite": True}),
            ("update", {"path": TIDES + end, "revision": "NOW"}),
        ):
            step = _change(change, {**page, **body})
            said = alike_on_both(sides, f"{change} {body}", step, handed_on=False)
            assert " 400 " in said.splitlines()[0], body
            assert "too old for reports and plans" in said, body
        named = _change("rename", {"path": NOTE + end, "name": "b.html", "revision": "NOW"})
        assert "can only be a report or plan" in alike_on_both(sides, end, named, handed_on=False)
    # No file can be saved at these: they are told what any other is.
    for path in ("artifacts/" + "d/" * 40 + "x.html", f"artifacts/{'x' * 5000}.html"):
        said = alike_on_both(
            sides, path[:20], _change("create", {**page, "path": path}), handed_on=False
        )
        assert contract.TEXTS["files"]["create_invalid"] in said
    for side in sides:
        assert not {path.name for path in files_of(side).rglob("*")} & {
            "x.html",
            "x.HTML",
            "x.htm",
            "b.html",
        }
    assert [(files_of(side) / TIDES).read_text() for side in sides] == before


def _downloaded(side: Side) -> int:
    """Return the bytes of the tester's downloads."""
    with closing(sqlite3.connect(side.site.usage_store().file)) as db:
        found = db.execute(
            "SELECT download_used FROM account WHERE profile = ?", (side.kept["tester profile"],)
        ).fetchone()
    return int(found[0]) if found else 0


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("update", {"content": "mine"}),
        ("rename", {"name": "moved.txt"}),
        ("delete-if-current", {}),
    ],
)
def test_a_change_waits_for_the_one_before(
    sides: tuple[Side, Side], path: str, body: dict[str, object]
) -> None:
    change = _change(path, {"path": "edit.txt", "revision": "NOW", **body})
    for side in sides:
        file = files_of(side) / "edit.txt"
        with ThreadPoolExecutor(1) as pool:
            with alone_in(file.parent):  # as a tool that is at work there
                late = pool.submit(words, side, change)
                assert not wait([late], 0.5).done
                write_atomic_bytes(file, b"the first change")
            assert " 409 " in late.result(10).splitlines()[0]
        assert file.read_bytes() == b"the first change"
        assert not (file.parent / "moved.txt").exists()


def test_a_folder_that_stays_held_is_said_to_be_busy(sides: tuple[Side, Side]) -> None:
    change = _change("update", {"path": "edit.txt", "revision": "NOW", "content": "mine"})
    folders = [files_of(side) for side in sides]
    before = [(folder / "edit.txt").read_bytes() for folder in folders]
    with alone_in(folders[0]), alone_in(folders[1]), ThreadPoolExecutor(2) as pool:
        said = list(pool.map(words, sides, [change, change]))
    for answer in said:
        assert " 409 " in answer.splitlines()[0]
        assert contract.TEXTS["files"]["busy"] in answer
    assert [(folder / "edit.txt").read_bytes() for folder in folders] == before


def test_a_whole_folder_is_deleted_after_the_change_in_it(sides: tuple[Side, Side]) -> None:
    delete = _change("delete", {"path": "Sub", "recursive": True})
    for side in sides:
        folder = files_of(side) / "Sub"
        with ThreadPoolExecutor(1) as pool:
            with alone_in(folder / "deeper"):
                late = pool.submit(words, side, delete)
                assert not wait([late], 0.5).done
            assert " 200 " in late.result(10).splitlines()[0]
        assert not folder.exists()


@needs_reports
def test_what_a_report_was_made_from_counts_before_it_is_sent(sides: tuple[Side, Side]) -> None:
    read = ask(f"{WORKSPACE}file?path={TIDES}")
    for side in sides:
        made = _change("create", {"path": TIDES, "report": {**_report(70_000), "status": "Größe"}})
        assert " 200 " in words(side, made)
    alike_on_both(sides, "read it", read, handed_on=False)
    assert _downloaded(sides[0]) == _downloaded(sides[1])
    before = _downloaded(sides[0])
    file = json.loads(sides[0].send(read(sides[0])).partition(b"\r\n\r\n")[2])
    report = json.dumps(file["report"], ensure_ascii=False, separators=(",", ":"))
    size = len(file["content"].encode()) + len(report.encode())
    assert len(report) > 70_000
    assert _downloaded(sides[0]) - before == before == size
    for side in sides:
        usage, profile = side.site.usage_store(), side.kept["tester profile"]
        most = usage.limits.download_bytes_per_hour
        usage.record_transfer(profile, "download", most - _downloaded(side) - size + 1)
    full = [_downloaded(side) for side in sides]
    said = alike_on_both(sides, "one byte too many", read, handed_on=False)
    assert " 429 " in said.splitlines()[0]
    assert "word word" not in said
    assert [_downloaded(side) for side in sides] == full  # nothing was sent, so nothing counts


@needs_reports
def test_a_report_is_read_from_the_text_of_its_page_alone(sides: tuple[Side, Side]) -> None:
    read = ask(f"{WORKSPACE}file?path={TIDES}")
    for side in sides:
        assert " 200 " in words(side, _change("create", {"path": TIDES, "report": REPORT}))
    page = (files_of(sides[0]) / TIDES).read_text()
    assert '"report"' in alike_on_both(sides, "as it was", read, handed_on=False)
    ours = rust_reports.shown(page)

    def forged(mark: str) -> bytes:
        return rust_reports.forged(page, ours.replace("<head>", f"<head>{mark}")).encode()

    bad = forged("\ufffd").replace("\ufffd".encode(), b"\xff")
    for name, content in (("binary", forged("\0")), ("no text", bad)):
        for side in sides:
            (files_of(side) / TIDES).write_bytes(content)
        said = alike_on_both(sides, name, read, handed_on=False)
        assert " 200 " in said.splitlines()[0], name
        assert '"report"' not in said, name
    change = _change("update", {"path": TIDES, "report": CHECKED, "revision": "NOW"})
    said = alike_on_both(sides, "change it", change, handed_on=False)
    assert " 404 " in said.splitlines()[0]
    assert {(files_of(side) / TIDES).read_bytes() for side in sides} == {bad}


@needs_reports
def test_a_file_behind_a_link_is_none_whatever_is_there(sides: tuple[Side, Side]) -> None:
    for side in sides:
        elsewhere = files_of(side, "owner") / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "there.html").write_text("a secret")
        (files_of(side) / "artifacts").mkdir(exist_ok=True)
        (files_of(side) / "artifacts/research").symlink_to(elsewhere)
    answers = set()
    for name in ("there", "nowhere"):
        body = {"path": f"artifacts/research/{name}.html", "report": CHECKED, "revision": OLD}
        said = alike_on_both(sides, name, _change("update", body), handed_on=False)
        assert " 404 " in said.splitlines()[0], name
        answers.add(said)
    assert len(answers) == 1


@pytest.mark.parametrize("size", [100, 70_000])
def test_a_part_never_replaces_the_whole_file(sides: tuple[Side, Side], size: int) -> None:
    for side in sides:
        (files_of(side) / "long.txt").write_text("a" * 100_000)
    body = {"path": "long.txt", "content": "b" * size, "revision": "NOW", "complete": False}

    def save(side: Side) -> str:
        now = file_revision((files_of(side) / "long.txt").lstat())
        return post("/api/files/save", {**body, "revision": now}, "tester")(side)

    for name, step in (("computer", _change("update", body)), ("page", save)):
        said = alike_on_both(sides, name, step, handed_on=False)
        assert " 409 " in said.splitlines()[0], name
        assert "incomplete_read" in said, name
    for side in sides:
        assert (files_of(side) / "long.txt").read_text() == "a" * 100_000


@pytest.mark.parametrize("encoding", [{}, [], ["utf-8"], None, 1, "latin-1"])
def test_an_encoding_that_is_none_is_told_so(sides: tuple[Side, Side], encoding: object) -> None:
    body = {"path": "a.txt", "content": "x", "encoding": encoding}
    said = alike_on_both(sides, str(encoding), _change("create", body), handed_on=False)
    assert " 400 " in said.splitlines()[0]
    assert contract.TEXTS["files"]["content"] in said


@needs_reports
def test_the_encoding_beside_a_report_is_not_that_of_its_page(sides: tuple[Side, Side]) -> None:
    more = {"path": TIDES, "encoding": "base64"}
    for change, body in (
        ("create", {**more, "report": REPORT}),
        ("update", {**more, "report": CHECKED, "revision": "NOW"}),
    ):
        said = alike_on_both(sides, change, _change(change, body), handed_on=False)
        assert " 200 " in said.splitlines()[0], change
    for side in sides:
        assert "Checked" in (files_of(side) / TIDES).read_text()


@needs_reports
@pytest.mark.parametrize("bad", ["NaN", "1e400", "9" * 400, "[" * 200 + "]" * 200, r'"\ud800"'])
def test_a_report_nobody_can_read_leaves_the_builder_to_others(
    sides: tuple[Side, Side], bad: str
) -> None:
    used = ToolProgram(Path(rust_reports.PROGRAM))
    with contextlib.closing(used), pytest.MonkeyPatch.context() as patched:
        patched.setattr(artifact_api, "builder", lambda: BuiltReports(lambda: used))
        good = _change("create", {"path": TIDES, "report": REPORT})
        assert " 200 " in words(sides[0], good)
        first = used.pid
        body = json.dumps({"path": OLD_PAGE, "report": {**REPORT, "status": "BAD"}})
        step = ask(WORKSPACE + "create", body.replace('"BAD"', bad))
        for _ in range(CRASHES + 1):
            said = alike_on_both(sides, bad[:9], step, handed_on=True)
            assert " 400 " in said.splitlines()[0]
            assert "The report was not saved." in said
        for side in sides:
            other = _change("create", {"path": NOTE + ".html", "report": REPORT}, who="owner")
            assert " 200 " in words(side, other)
        assert used.pid == first


def test_who_is_let_in_is_the_same(sides: tuple[Side, Side]) -> None:
    def everywhere(name: str, status: int, **more: Unpack[More]) -> None:
        for path in PLACES:
            said = alike_on_both(sides, f"{name}: {path}", ask(path, **more), handed_on=False)
            assert f" {status} " in said.splitlines()[0], (name, path)
        # What it would send is not read, so the Python server says why.
        step = _change("create", {"path": f"by {name}", "content": "x"}, **more)
        said = alike_on_both(sides, name, step, handed_on=status != 200)
        assert f" {status} " in said.splitlines()[0], name

    for bearer in ("Bearer wrong", "bearer x", "Basic eDp5", "Bearer", "Bearer  wrong"):
        everywhere(f"sent {bearer!r}", 401, bearer=bearer)
    # The program leaves a header that ends in a space to the Python server.
    nothing = alike_on_both(sides, "nothing", ask(USAGE, bearer="Bearer "), handed_on=True)
    assert " 401 " in nothing.splitlines()[0]
    twice = f"Authorization: Bearer {'x' * 43}\r\n"
    everywhere("sent two", 401, extra=twice)
    alike_on_both(sides, "a cookie", get(USAGE, "tester"), handed_on=False)
    everywhere("before the terms", 403, who="second")
    for path in PLACES:  # a refusal does not take the place of a page, but for the model's use
        step = ask(path, bearer="Bearer wrong", extra=NAVIGATE)
        said = alike_on_both(sides, f"a page: {path}", step, handed_on=False)
        assert (" 401 " if path == USAGE else " 204 ") in said.splitlines()[0]
    for side in sides:
        side.site.usage_store().pause(side.kept["tester profile"], paused=True, actor="a test")
    everywhere("paused", 403)
    for side in sides:
        maintenance.switch(side.site.root, closed=True)
    everywhere("closed", 503)
    everywhere("closed for its owner", 200, who="owner")
    python, rust = (_kept(side) for side in sides)
    assert rust == python


def test_a_revoked_account_is_told_once_and_its_computer_signed_out(
    sides: tuple[Side, Side],
) -> None:
    first = alike_on_both(sides, "the first", ask(USAGE, who="gone"), handed_on=False)
    assert "This account no longer has access." in first
    then = alike_on_both(sides, "then", ask(USAGE, who="gone"), handed_on=False)
    assert "Sign in again with jarvis login." in then
    for side in sides:
        assert not side.site.computers().computers(side.kept["gone profile"])


def test_an_old_token_and_an_idle_computer_are_no_sign_in(sides: tuple[Side, Side]) -> None:
    def everyone(statement: str) -> None:
        for side in sides:
            with closing(sqlite3.connect(side.site.computers().file, timeout=5)) as db, db:
                db.execute(statement)

    everyone("UPDATE computer SET seen = seen - 100")
    for name, statement, status in (
        ("seen a while ago", "UPDATE computer SET seen = seen - 0", 200),
        ("an old token", "UPDATE access SET expires = 5", 401),
        ("again a good one", "UPDATE access SET expires = 1 << 40", 200),
        ("idle for long", "UPDATE computer SET seen = 5", 401),
        ("in use", "UPDATE computer SET seen = 1 << 40", 200),
        ("not renewed", "UPDATE computer SET refresh_expires = 5", 401),
    ):
        everyone(statement)
        said = alike_on_both(sides, name, ask(USAGE), handed_on=False)
        assert f" {status} " in said.splitlines()[0], name
    python, rust = (_kept(side) for side in sides)
    assert rust == python


def test_the_hours_limit_is_one_for_the_page_and_the_computers(sides: tuple[Side, Side]) -> None:
    for side in sides:
        usage, profile = side.site.usage_store(), side.kept["tester profile"]
        most = usage.limits.upload_bytes_per_hour
        usage.record_transfer(profile, "upload", most - 5010, source="web")
        most = usage.limits.download_bytes_per_hour
        usage.record_transfer(profile, "download", most - 10, source="web")
    for name, step, status in (
        ("the last that fits", _change("create", {"path": "a", "content": "x" * 10}), 200),
        ("one more", _change("create", {"path": "b", "content": "x"}), 429),
        ("a new content", _change("update", {"path": "a", "content": "x"}), 429),
        ("no content", _change("create", {"path": "c", "content": ""}), 200),
        ("a file", ask(WORKSPACE + "download?path=notes.txt"), 429),
        ("a preview", ask(WORKSPACE + "file?path=notes.txt"), 429),
    ):
        said = alike_on_both(sides, name, step, handed_on=False)
        assert f" {status} " in said.splitlines()[0], name


def test_a_file_larger_than_any_is_refused_before_it_counts(sides: tuple[Side, Side]) -> None:
    content = "x" * (MAX_UPLOAD_BYTES + 1)
    for path in ("create", "update"):
        step = _change(path, {"path": "notes.txt", "content": content})
        said = alike_on_both(sides, path, step, handed_on=False)
        assert " 413 " in said.splitlines()[0]
    over = f"Content-Length: {gateway_workspace.MAX_BODY + 1}\r\n"
    step = _change("create", {})

    def longer(side: Side) -> str:
        return re.sub(r"Content-Length: \d+\r\n", over, step(side))

    assert " 400 " in alike_on_both(sides, "a longer body", longer, handed_on=True)
    for side in sides:
        (_seeded,) = side.site.usage_store().transfers(side.kept["tester profile"])


def _started(side: Side, step: Step, size: int, *, sends: int = 1) -> socket.socket:
    """Send the head of a body of `size` bytes, and the first ones of it."""
    head = step(side).partition("\r\n\r\n")[0]
    client = socket.create_connection(("127.0.0.1", side.port), timeout=8)
    client.sendall(re.sub(r"(?<=Content-Length: )\d+", str(size), head).encode() + b"\r\n\r\n{")
    client.sendall(b" " * (sends - 1))
    return client


def _reply(client: socket.socket) -> bytes:
    """All that is answered to a client that still sends."""
    reply = b""
    while part := client.recv(65536):
        reply += part
    return reply


def test_few_large_bodies_are_held_at_once(tmp_path: Path) -> None:
    with serving(tmp_path / "state", rust=True) as side, contextlib.ExitStack() as opened:
        lend(side, tmp_path / "files")
        for who in WHO:
            sign_in(side, who)
        side.site.terms().accept(side.kept["second profile"], TERMS_VERSION)

        def start(step: Step, size: int) -> socket.socket:
            """Send all but the last byte."""
            return opened.enter_context(_started(side, step, size, sends=size - 1))

        # One account's, from its computer and from the page: there is room for either alone.
        large, page = ask(WORKSPACE + "create", {}), post("/api/files/create", {}, "tester")
        clients = [start(large, 60 * MIB), start(page, 20 * MIB)]
        ready, _, _ = select.select(clients, [], [], 5)
        assert len(ready) == 1  # whichever came last
        head, _, body = _reply(ready[0]).partition(b"\r\n\r\n")
        assert head.startswith(b"HTTP/1.1 429 ")
        assert b"\r\nRetry-After: 2" in head
        assert body == b'{"error": "The server is busy. Try again shortly."}'
        # Another account has room of its own.
        other = ask(WORKSPACE + "create", {"path": "x", "content": "x" * (3 * MIB)}, "second")
        assert " 200 " in words(side, other)
        # A second large call hears that it did not begin: its computer then tries again.
        start(ask(COMPLETIONS, {}), 24 * MIB)
        settle(0.2)
        call = _reply(start(ask(COMPLETIONS, {}), 24 * MIB))
        assert call.startswith(b"HTTP/1.1 503 ")
        assert b"\r\nJarvis-Dispatch: not-started" in call
        assert b'"The server is busy. Try again shortly."' in call
        for name in ("a", "b"):  # a small one needs none
            step = ask(WORKSPACE + "create", {"path": name, "content": "x"})
            assert " 200 " in words(side, step)
        assert not side.handed_on
        opened.close()
        step = ask(WORKSPACE + "update", {"path": "a", "content": "x" * (60 * MIB)})
        assert wait_until(lambda: " 413 " in words(side, step))  # read whole, and then too large


@contextlib.contextmanager
def streams(side: Side, tls: Path) -> Generator[tuple[H2Connection, ssl.SSLSocket, int]]:
    """Serve what `side` keeps over HTTPS, and connect to it with HTTP/2."""
    cert, key = ensure_self_signed_cert(tls)
    with front.serve_https(program(), 0, replace(side.site, origin=""), cert, key) as running:
        threading.Thread(target=running.serve_forever, daemon=True).start()
        with another(tls, running.port) as (connection, client):
            yield connection, client, running.port
        running.shutdown()


@contextlib.contextmanager
def another(tls: Path, port: int) -> Generator[tuple[H2Connection, ssl.SSLSocket]]:
    """Connect once more to the server on `port` whose certificate is in `tls`."""
    context = ssl.create_default_context(cafile=str(ensure_self_signed_cert(tls)[0]))
    context.set_alpn_protocols(["h2"])
    raw = socket.create_connection(("127.0.0.1", port), timeout=8)
    with context.wrap_socket(raw, server_hostname="127.0.0.1") as client:
        connection = H2Connection(H2Configuration(client_side=True))
        connection.initiate_connection()
        yield connection, client


def _call_head(side: Side, port: int, size: int) -> list[tuple[str, str]]:
    return [
        (":method", "POST"),
        (":scheme", "https"),
        (":authority", f"127.0.0.1:{port}"),
        (":path", COMPLETIONS),
        ("authorization", f"Bearer {side.kept['tester computer']}"),
        ("content-type", "application/json"),
        ("content-length", str(size)),
    ]


@pytest.fixture
def kept(tmp_path: Path) -> Side:
    """What a server left that is over: accounts and a computer, for one that asks a real model."""
    with serving(tmp_path / "state", rust=False) as side:
        sign_in(side, "tester")
    config = ModelConfig(base_url="http://127.0.0.1:9/v1", model="m")
    side.site.chat.model = StrataModel(config, "k")
    return side


def test_the_streams_of_a_connection_hold_one_large_call(
    tmp_path: Path, kept: Side, handed_on: list[bytes]
) -> None:
    with streams(kept, tmp_path / "tls") as (connection, client, port):
        for stream in (1, 3):
            connection.send_headers(stream, _call_head(kept, port, 24 * MIB))
            connection.send_data(stream, b"{")
        client.sendall(connection.data_to_send())
        said: list[bytes] = []
        while not said:
            said.extend(
                dict(event.headers)[b":status"]
                for event in connection.receive_data(client.recv(65536))
                if isinstance(event, ResponseReceived)
            )
        assert said == [b"503"]
        assert not handed_on


def test_a_stream_that_is_reset_leaves_the_line(
    tmp_path: Path, kept: Side, handed_on: list[bytes]
) -> None:
    chat, key = kept.site.chat, f"{kept.kept['tester profile']}:cli"
    body = json.dumps({"stream": True, "messages": [{"role": "user", "content": "x"}]}).encode()
    before = kept.site.usage_store().calls()
    with (
        streams(kept, tmp_path / "tls") as (connection, client, port),
        chat.claim("another", "0" * 32, threading.Event()),
    ):
        connection.send_headers(1, _call_head(kept, port, len(body)))
        connection.send_data(1, body, end_stream=True)
        client.sendall(connection.data_to_send())
        assert wait_until(lambda: chat.holds(key))
        connection.reset_stream(1)
        client.sendall(connection.data_to_send())
        assert wait_until(lambda: not chat.holds(key))
    assert kept.site.usage_store().calls() == before
    assert not handed_on


def test_a_body_of_many_small_values_takes_no_more_memory_than_itself(tmp_path: Path) -> None:
    with serving(tmp_path / "state", rust=True) as side:
        lend(side, tmp_path / "files")
        sign_in(side, "tester")
        assert side.front is not None
        status = Path(f"/proc/{side.front.pid}/status")

        def peak() -> int:
            found = re.findall(r"VmHWM:\s+(\d+) kB", status.read_text(encoding="ascii"))
            return int(found[0]) // 1024

        before = peak()
        many = '{"":0},' * (20 * MIB // 7)
        create = WORKSPACE + "create"
        body = f'{{"path": "a", "x": [{many} 0], "content": "x"'
        assert " 200 " in words(side, ask(create, body + "}"))
        assert " 400 " in words(side, ask(create, body))
        assert (files_of(side) / "a").read_text(encoding="utf-8") == "x"
        assert not side.handed_on
        assert peak() - before < 150


def test_bodies_that_only_say_they_are_large_keep_nobody_out(tmp_path: Path) -> None:
    call = {"messages": [{"role": "user", "content": "x" * 100_000}]}
    with serving(tmp_path / "state", rust=True) as side, contextlib.ExitStack() as opened:
        lend(side, tmp_path / "files")
        for who in WHO:
            sign_in(side, who)
        for who in ("tester", "owner"):
            for path, size in (*((COMPLETIONS, 24),) * 3, (WORKSPACE + "create", 68)):
                opened.enter_context(_started(side, ask(path, {}, who), size * MIB))
        side.site.terms().accept(side.kept["second profile"], TERMS_VERSION)
        settle(0.3)
        # Another account is let in, and one of these may still send files.
        said = side.send(ask(COMPLETIONS, call, "second")(side))
        assert b"The server is busy" not in said
        for who in ("tester", "second"):
            step = ask(WORKSPACE + "create", {"path": who, "content": "x" * MIB}, who)
            assert b" 200 " in side.send(step(side))[:20]


def test_nothing_changes_while_a_request_of_the_account_runs(sides: tuple[Side, Side]) -> None:
    bodies: dict[str, dict[str, object]] = {
        "create": {"path": "a", "content": "x"},
        "update": {"path": "edit.txt", "content": "x"},
        "rename": {"path": "move.txt", "name": "x", "revision": "NOW"},
        "delete": {"path": "gone.txt"},
    }
    python, rust = sides
    with (
        python.site.chat.workspace_change(python.kept["tester profile"]),
        rust.site.chat.workspace_change(rust.kept["tester profile"]),
    ):
        for path, body in bodies.items():
            said = alike_on_both(sides, path, _change(path, body), handed_on=False)
            assert " 409 " in said.splitlines()[0]
    for side in sides:  # and the page's large download is one of the computers' too
        assert workspace_api.LARGE.take(side.kept["tester profile"])
        with (files_of(side) / "huge").open("wb") as file:
            file.truncate(workspace_api.MAX_DOWNLOAD_BYTES + 1)
        try:
            assert " 429 " in words(side, ask(WORKSPACE + "download?path=huge"))
        finally:
            workspace_api.LARGE.free(side.kept["tester profile"])


def test_a_refusal_is_logged_by_its_code_and_the_account_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(caplog.handler, "formatter", logfiles.JsonFormatter("web"))
    caplog.set_level(logging.DEBUG)
    seen: list[list[tuple[object, ...]]] = []
    for rust in (False, True):
        caplog.clear()
        with serving(tmp_path / str(rust), rust=rust) as side:
            lend(side, tmp_path / f"files {rust}")
            for who in WHO:
                sign_in(side, who)
            for step in (
                ask(USAGE, bearer="Bearer wrong"),
                ask(USAGE, who="second"),
                ask(WORKSPACE + "files", who="gone"),
                ask(WORKSPACE + "files"),
            ):
                side.send(step(side))
        names = {who: name for name, who in side.kept.items() if name.endswith("profile")}
        lines = [json.loads(line) for line in caplog.text.splitlines()]
        kept = [line for line in lines if line.get("event") == "web.refused"]
        seen.append(
            [
                (
                    *(line[name] for name in ("what", "reason", "outcome", "level")),
                    names.get(line.get("account", "")),
                )
                for line in kept
            ]
        )
        assert all(re.fullmatch(r"[0-9a-f]{8,32}", line["request"]) for line in kept)
        assert not any(token in caplog.text for token in side.kept.values() if len(token) == 43)
    assert seen[0] == seen[1]
    assert [why for _, why, *_ in seen[1]] == ["invalid_token", "terms", "invalid_token"]


def test_use_of_the_model_is_told_with_its_windows(sides: tuple[Side, Side]) -> None:
    for side in sides:
        side.site.usage_store().record(side.kept["second profile"], Spent(5, 5, 0))
    said = alike_on_both(sides, "use", ask(USAGE), handed_on=False)
    head, _, body = said.partition("\r\n\r\n")
    assert '"warn_at": ' in body
    assert "Content-Security-Policy" not in head
    assert alike(head).count("\r\n") == 4


def test_a_large_artifact_needs_a_place_too(tmp_path: Path) -> None:
    with serving(tmp_path / "state", rust=True) as side, contextlib.ExitStack() as opened:
        lend(side, tmp_path / "files")
        sign_in(side, "tester")
        steps = (  # the files alone leave 50,000 bytes
            (ask(WORKSPACE + "create", {}), 68 * MIB),
            (post("/api/files/create", {}, "tester"), 4 * MIB - 50_000),
            (post("/api/artifacts/create", {}, "tester"), 100_000),
        )
        clients = [
            opened.enter_context(_started(side, step, size, sends=size - 1)) for step, size in steps
        ]
        ready, _, _ = select.select(clients, [], [], 5)
        assert len(ready) == 1  # whichever came last
        assert _reply(ready[0]).startswith(b"HTTP/1.1 429 ")
