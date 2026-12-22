"""The gateway for computers through the Rust program: who is let in, and what each gets."""

import contextlib
import json
import logging
import re
import socket
import sqlite3
import ssl
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from typing import TYPE_CHECKING, TypedDict, Unpack

import pytest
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
from waiting import wait_until

from jarvis import logfiles
from jarvis_host.webchat import front, gateway_workspace, maintenance, workspace_api
from jarvis_host.webchat.devices import Tokens
from jarvis_host.webchat.server import Server
from jarvis_host.webchat.transport import ensure_self_signed_cert
from jarvis_host.webchat.usage import Spent
from jarvis_host.webchat.workspaces import MAX_UPLOAD_BYTES, file_revision

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping
    from pathlib import Path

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
    (HANDED_ON + "sites", ask("/gateway/v1/sites")),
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


def _started(side: Side, step: Step, size: int) -> socket.socket:
    """Send the head of a body of `size` bytes, and its first byte."""
    head = step(side).partition("\r\n\r\n")[0]
    client = socket.create_connection(("127.0.0.1", side.port), timeout=8)
    client.sendall(re.sub(r"(?<=Content-Length: )\d+", str(size), head).encode() + b"\r\n\r\n{")
    return client


def test_few_large_bodies_are_held_at_once(tmp_path: Path) -> None:
    large = ask(WORKSPACE + "create", {})
    with serving(tmp_path / "state", rust=True) as side, contextlib.ExitStack() as opened:
        lend(side, tmp_path / "files")
        for who in WHO:
            sign_in(side, who)

        def start(step: Step, size: int) -> None:
            opened.enter_context(_started(side, step, size))

        # One account's, from its computer and from the page: there is room for either alone.
        start(large, 60 * MIB)
        start(post("/api/files/create", {}, "tester"), 20 * MIB)
        assert wait_until(lambda: len(side.handed_on) == 1)
        # Another account has room of its own, and a third finds all of it taken.
        start(ask(WORKSPACE + "create", {}, "second"), 60 * MIB)
        start(ask(WORKSPACE + "create", {}, "owner"), 60 * MIB)
        assert wait_until(lambda: len(side.handed_on) == 2)
        for name in ("a", "b"):  # a small one needs none
            step = ask(WORKSPACE + "create", {"path": name, "content": "x"})
            assert " 200 " in words(side, step)
        assert len(side.handed_on) == 2
        opened.close()

        def is_answered_here() -> bool:
            before = len(side.handed_on)
            step = ask(WORKSPACE + "update", {"path": "a", "content": "x" * (3 * MIB)})
            words(side, step)
            return len(side.handed_on) == before

        assert wait_until(is_answered_here)


def test_the_streams_of_a_connection_hold_few_large_bodies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    handed_on: list[bytes] = []
    take = Server.process_request

    def counted(self: Server, request: socket.socket, address: tuple[str, int]) -> None:
        handed_on.append(request.recv(200, socket.MSG_PEEK))
        take(self, request, address)

    monkeypatch.setattr(Server, "process_request", counted)
    with serving(tmp_path / "state", rust=False) as side:
        sign_in(side, "tester")
    cert, key = ensure_self_signed_cert(tmp_path / "tls")
    context = ssl.create_default_context(cafile=str(cert))
    context.set_alpn_protocols(["h2"])
    with front.serve_https(program(), 0, replace(side.site, origin=""), cert, key) as running:
        threading.Thread(target=running.serve_forever, daemon=True).start()
        raw = socket.create_connection(("127.0.0.1", running.port), timeout=8)
        with context.wrap_socket(raw, server_hostname="127.0.0.1") as client:
            connection = H2Connection(H2Configuration(client_side=True))
            connection.initiate_connection()
            for stream in (1, 3, 5):
                head = [
                    (":method", "POST"),
                    (":scheme", "https"),
                    (":authority", f"127.0.0.1:{running.port}"),
                    (":path", WORKSPACE + "create"),
                    ("authorization", f"Bearer {side.kept['tester computer']}"),
                    ("content-type", "application/json"),
                    ("content-length", str(30 * MIB)),
                ]
                connection.send_headers(stream, head)
                connection.send_data(stream, b"{")
            client.sendall(connection.data_to_send())
            assert wait_until(lambda: len(handed_on) == 1), handed_on  # two fit
        running.shutdown()


def test_an_accounts_page_and_computers_walk_one_folder_at_a_time(tmp_path: Path) -> None:
    with serving(tmp_path / "state", rust=True) as side:
        lend(side, tmp_path / "files")
        sign_in(side, "tester")
        for above in range(200):  # empty folders: long to walk, and nothing to send
            folder = files_of(side) / "wide" / str(above)
            folder.mkdir(parents=True)
            for name in range(400):
                (folder / str(name)).mkdir()
        query = "download?path=wide&format=zip&check=1"
        steps = [ask(WORKSPACE + query), get(f"/api/{query}", "tester")] * 16
        assert all(" 200 " in words(side, step) for step in steps[:2])
        with ThreadPoolExecutor(len(steps)) as several:
            asked = [several.submit(side.send, step(side)) for step in steps]
        said = {reply.result().partition(b"\r\n")[0] for reply in asked}
        # Each waits for the others of its account for a while, and is then told to try again.
        assert said == {b"HTTP/1.1 200 OK", b"HTTP/1.1 429 Too Many Requests"}
        assert not side.handed_on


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
