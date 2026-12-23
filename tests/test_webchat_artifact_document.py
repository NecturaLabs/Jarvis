"""HTML artifacts as documents of their own: only the scripts of Jarvis's reports run (ADR 0070)."""

import json
import os
import re
import sqlite3
import time
from contextlib import closing
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import pytest
import rust_reports
from front_files import count_as_older, files_of, lend
from front_program import needs_program
from front_sides import PAGE, SITE, TESTER, Side, get, post, serving

from jarvis import contract
from jarvis.artifacts import MAX_ARTIFACT_BYTES, NotBuiltError
from jarvis_host.reports import BuiltReports
from jarvis_host.toolprogram import ToolProgram
from jarvis_host.webchat import artifact_api
from jarvis_host.webchat.pagefiles import CSP
from jarvis_host.webchat.workspaces import file_revision

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

HOSTILE = (
    '<!doctype html><meta http-equiv="refresh" content="0;url=https://a.example/">'
    '<style>body{color:red}</style><h1 onclick="parent.x=1">Grüße</h1>'
    '<script>parent.x=1</script><a href="javascript:parent.x=1">a</a></iframe><script>x</script>'
).encode()
SENT = HOSTILE.replace(b"<meta", b"<!meta")  # it would go elsewhere
FILES = {
    "public": ("artifacts/html/page.html", HOSTILE),
    "private": ("artifacts/html/private.html", b"mine"),
    "listed": ("artifacts/html/listed.html", b"for a few"),
    "replaced": ("artifacts/html/replaced.html", b"before"),
    "bytes": ("artifacts/html/bytes.html", b"\xff\xfe"),
    "markdown": ("artifacts/notes/a.md", b"# A"),
}
FRAMED = "Sec-Fetch-Dest: iframe\r\n"
SCRIPTS = " ".join(f"'{known}'" for known in contract.PAGES["document"]["scripts"])
STRICT = (
    "default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:; "
    "connect-src 'none'; worker-src 'none'; form-action 'none'; base-uri 'none'"
)
POPUPS = "allow-popups allow-popups-to-escape-sandbox"
INLINE = "script-src 'unsafe-inline'"
# What a browser asks of others at once, or looks up, whatever the header says.
ASKS = (
    '<meta charset="utf-8"><meta name="viewport" content="width=device-width"><META charset=utf-8>'
    '<meta name="color-scheme" content="light dark">'
    '<meta name="viewport" content="a" http-equiv="refresh"><meta\nhttp-equiv=refresh content=1>'
    '<LINK rel=preconnect href="//a.example"><p>Grüße &lt;link&gt; <links></p>'
    "<l\u0131nk><l\u0130nk><lin\u212a><"  # letters that only look like it are no tag
    '<iframe srcdoc="&lt;link rel=dns-prefetch href=//a.example&gt;"></iframe>'
    "<iFrame/srcdoc=a><frame src=a><object data=a></object><embed src=a><svg><link><"
)
ASKS_NOTHING = (
    '<meta charset="utf-8"><meta name="viewport" content="width=device-width"><!META charset=utf-8>'
    '<meta name="color-scheme" content="light dark">'
    '<!meta name="viewport" content="a" http-equiv="refresh"><!meta\nhttp-equiv=refresh content=1>'
    '<!LINK rel=preconnect href="//a.example"><p>Grüße &lt;link&gt; <!links></p>'
    "<l\u0131nk><l\u0130nk><lin\u212a><"
    '<!iframe srcdoc="&lt;link rel=dns-prefetch href=//a.example&gt;"></iframe>'
    "<!iFrame/srcdoc=a><!frame src=a><!object data=a></object><!embed src=a><svg><!link><"
)


@pytest.fixture(params=["python", pytest.param("rust", marks=needs_program)])
def side(request: pytest.FixtureRequest, tmp_path: Path) -> Generator[Side]:
    with serving(tmp_path / "state", rust=request.param == "rust") as server:
        lend(server, tmp_path / "files")
        folder = files_of(server)
        for name, (path, content) in FILES.items():
            (folder / path).parent.mkdir(parents=True, exist_ok=True)
            (folder / path).write_bytes(content)
            mode = {"private": "private", "listed": "whitelist"}.get(name, "public")
            people = [{"provider": "google", "target": "guest@example.com"}]
            shared = {"path": path, "mode": mode, "whitelist": people}
            head, body = _ask(server, post("/api/artifacts/share", shared, "tester")(server))
            assert head[0].split()[1] == "200"
            server.kept[name] = json.loads(body)["share"]["id"]
        (folder / FILES["replaced"][0]).write_bytes(b"after")
        count_as_older(server.site.artifact_store())
        yield server


def _ask(side: Side, request: str) -> tuple[list[str], bytes]:
    head, _, body = side.send(request).partition(b"\r\n\r\n")
    return head.decode().split("\r\n"), body


def _see(side: Side, path: str, who: str = "", *, framed: bool = True) -> tuple[int, str, bytes]:
    """The status, the policy and the body of an answer that says all that every document says."""
    head, body = _ask(side, get(path, who, extra=FRAMED if framed else "")(side))
    lines = head[1:]
    policies = [line for line in lines if line.startswith("Content-Security-Policy: ")]
    assert len(policies) == 1
    policy = policies[0].partition(": ")[2]
    if is_document := policy.startswith("sandbox "):
        # A script has to pass both: a hash alone also lets one from elsewhere run that names it.
        policy, second = policy.split(", ")
        assert second == INLINE
    assert ("X-DNS-Prefetch-Control: off" in lines) == is_document
    for line in (
        "Cache-Control: no-store",
        "X-Content-Type-Options: nosniff",
        "Referrer-Policy: no-referrer",
    ):
        assert line in lines
    return int(head[0].split()[1]), policy, body


def _preview(name: str, revision: str = "") -> str:
    path = quote(FILES[name][0], safe="")
    return f"/api/artifact/preview?path={path}" + (f"&revision={revision}" if revision else "")


def test_no_document_may_run_what_is_not_known() -> None:
    document = contract.PAGES["document"]
    assert all(re.fullmatch(r"sha256-[A-Za-z0-9+/]{43}=", known) for known in document["scripts"])
    assert document["rights"] == ["allow-scripts", *POPUPS.split()]
    assert "; ".join(document["policy"]) == STRICT


def test_a_shared_page_frames_the_document_at_its_own_address(side: Side) -> None:
    shared = f"/a/{side.kept['public']}"
    status, policy, page = _see(side, shared, framed=False)
    assert status == 200
    assert policy == f"{CSP}; frame-src {SITE}{shared}/document"
    rights = f"allow-scripts {POPUPS}"
    assert f'sandbox="{rights}" src="{shared}/document"></iframe>' in page.decode()
    assert "Grüße" not in page.decode()  # nothing of the content is in the page itself
    assert _see(side, f"{shared}/document") == (
        200,
        f"sandbox {rights}; {STRICT}; script-src {SCRIPTS}; frame-ancestors 'self'",
        SENT,
    )
    assert _see(side, f"/a/{side.kept['markdown']}", framed=False)[1] == CSP


def test_a_document_opened_by_itself_runs_no_script(side: Side) -> None:
    for path, who in ((f"/a/{side.kept['public']}/document", ""), (_preview("public"), "tester")):
        status, policy, body = _see(side, path, who, framed=False)
        assert (status, body) == (200, SENT)
        assert policy.startswith(f"sandbox {POPUPS}; {STRICT}; script-src 'none'; frame-ancestors ")


def test_a_document_asks_nothing_of_others(side: Side) -> None:
    path = FILES["private"][0]
    (files_of(side) / path).write_text(ASKS, "utf-8")
    before = _sent(side)
    for shown in (f"/a/{side.kept['private']}/document", _preview("private")):
        for framed in (True, False):
            assert _see(side, shown, "tester", framed=framed)[::2] == (200, ASKS_NOTHING.encode())
    assert _sent(side) == before + 4 * len(ASKS.encode())


@pytest.mark.skipif(not rust_reports.PROGRAM, reason="JARVIS_TOOLS_PROGRAM names no jarvis-tools")
@pytest.mark.parametrize("kind", ["report", "plan"])
def test_a_report_of_ours_is_sent_as_our_code_builds_it(side: Side, kind: str) -> None:
    asks = "<link rel=preconnect href=//a.example><iframe><meta charset=x>"
    said = {"kind": kind, "title": asks, "facts": [{"label": asks, "value": asks}]}
    sections = [{"name": "Answer <link>", "icon": "summary", "content": ASKS}]
    page = rust_reports.reports().create({**said, "sections": sections})
    (files_of(side) / FILES["private"][0]).write_text(page, "utf-8")
    shown = rust_reports.reports().show(page).encode()
    assert _see(side, _preview("private"), "tester")[::2] == (200, shown)


def _put(side: Side, page: str) -> str:
    """Make `page` the public artifact, which nobody but us built, and return its address."""
    path = FILES["public"][0]
    (files_of(side) / path).write_text(page, "utf-8")
    said = _ask(
        side, post("/api/artifacts/share", {"path": path, "mode": "public"}, "tester")(side)
    )
    assert said[0][0].split()[1] == "200"
    count_as_older(side.site.artifact_store(), older=False)
    return f"/a/{side.kept['public']}"


def _json(side: Side, path: str, who: str = "") -> dict[str, Any]:
    said: dict[str, Any] = json.loads(_ask(side, get(path, who)(side))[1])
    return said


def _kinds(side: Side) -> set[str]:
    """What each address says that the public artifact is."""
    path = FILES["public"][0]
    listed = _json(side, "/api/artifacts", "tester")["artifacts"]
    return {
        next(one["kind"] for one in listed if one["path"] == path),
        _json(side, f"/api/artifact?path={path}", "tester")["kind"],
        _json(side, f"/api/shared/artifact?id={side.kept['public']}")["kind"],
    }


def test_html_that_our_code_did_not_build_is_shown_as_its_text(side: Side) -> None:
    shared = _put(side, HOSTILE.decode())
    status, policy, page = _see(side, shared, framed=False)
    assert (status, policy) == (200, CSP)  # which frames nothing
    assert b"&lt;script&gt;parent.x=1&lt;/script&gt;" in page
    assert not re.search(rb"<iframe|<script>parent", page)
    assert _see(side, f"{shared}/document")[::2] == (404, b"Artifact not found.")
    assert _see(side, _preview("public"), "tester")[0] == 404
    assert _kinds(side) == {"code"}
    said = _json(side, f"/api/shared/artifact?id={side.kept['public']}")
    assert said["content"] == HOSTILE.decode()  # it stays there, and can be read and downloaded


def test_an_older_page_is_one_until_its_file_changes_in_any_way(side: Side) -> None:
    file = files_of(side) / FILES["public"][0]
    with closing(sqlite3.connect(side.site.artifact_store().file)) as db, db:
        db.execute("UPDATE built_since SET at = ?", (file.stat().st_ctime + 0.001,))
    assert _kinds(side) == {"html"}
    before = file.stat()
    time.sleep(0.05)  # longer than the steps of a file's time
    os.utime(file, ns=(before.st_atime_ns, 0))  # what a command could set does not count
    assert _kinds(side) == {"code"}


@pytest.mark.skipif(not rust_reports.PROGRAM, reason="JARVIS_TOOLS_PROGRAM names no jarvis-tools")
def test_a_shared_report_holds_nothing_that_it_does_not_show(side: Side) -> None:
    hidden = (
        'Hello.\n\n[&x;]: &unseen1;&unseen2; "&unseen3;"\n\n1. one\n555123456. two\n\n'
        "```chart\n"
        '{"type":"bar","labels":["a"],"series":[{"values":[1.000000000000000000005551234567]}]}'
        "\n```\n\nEnd\U000e0041\u200b."
    )
    sections = [{"name": "Answer", "icon": "summary", "content": hidden}]
    page = rust_reports.reports().create({"kind": "report", "title": "Tide", "sections": sections})
    shared = _put(side, page)
    sent = [
        _ask(side, get(path, extra=FRAMED)(side))[1].decode()
        for path in (shared, f"{shared}/document", f"/api/shared/artifact?id={shared[3:]}")
    ]
    assert "Hello." in sent[1]
    assert "Hello." in json.loads(sent[2])["content"]
    for words in (*sent, json.loads(sent[2])["content"]):
        assert not re.search(
            r"unseen\d|555123456|5551234567|jarvis-report |[\U000e0041\u200b]", words
        )
    assert _kinds(side) == {"html"}
    own = _json(side, f"/api/artifact?path={FILES['public'][0]}", "tester")
    assert own["content"] == page  # its owner's file is whole


@pytest.mark.skipif(not rust_reports.PROGRAM, reason="JARVIS_TOOLS_PROGRAM names no jarvis-tools")
def test_a_forged_report_is_sent_as_our_code_builds_it(side: Side) -> None:
    sections = [{"name": "Answer", "icon": "summary", "content": "Text."}]
    page = rust_reports.reports().create({"kind": "report", "title": "Tide", "sections": sections})
    ours = rust_reports.shown(page)
    other = ours.replace("Text.", "Forged.<script>parent.x=1</script>")
    shared = _put(side, rust_reports.forged(page, other))
    assert _see(side, f"{shared}/document")[::2] == (200, ours.encode())


@pytest.mark.skipif(not rust_reports.PROGRAM, reason="JARVIS_TOOLS_PROGRAM names no jarvis-tools")
def test_a_page_larger_than_its_file_counts_as_it_is_sent(side: Side) -> None:
    sections = [{"name": "Answer", "icon": "summary", "content": "Text."}]
    page = rust_reports.reports().create({"kind": "report", "title": "Tide", "sections": sections})
    ours, forged = rust_reports.shown(page), rust_reports.forged(page, "")
    shared = _put(side, forged)
    assert len(forged) < len(ours) / 2
    asked = (
        (f"{shared}/document", ""),
        (_preview("public"), "tester"),
        (f"/api/shared/artifact?id={shared[3:]}", ""),
    )
    for path, who in asked:
        before = _sent(side)
        said = _ask(side, get(path, who, extra=FRAMED)(side))
        assert said[0][0].split()[1] == "200", path
        assert b"Text." in said[1], path
        assert _sent(side) - before == len(ours.encode()), path


def test_a_file_that_is_longest_as_json_is_code_too(side: Side) -> None:
    shared = _put(side, "\x01" * MAX_ARTIFACT_BYTES)
    assert _see(side, f"{shared}/document")[0] == 404
    listed = _json(side, "/api/artifacts", "tester")["artifacts"]
    assert next(one["kind"] for one in listed if one["path"] == FILES["public"][0]) == "code"


def test_without_the_program_no_page_is_sent(tmp_path: Path) -> None:
    with serving(tmp_path / "state", rust=False) as side, pytest.MonkeyPatch.context() as patched:
        lend(side, tmp_path / "files")
        file = files_of(side) / FILES["public"][0]
        file.parent.mkdir(parents=True)
        side.kept["public"] = (
            side.site.artifact_store().ensure(side.kept["tester profile"], FILES["public"][0]).id
        )
        shared = _put(side, "<p>a secret</p>")
        none = BuiltReports(lambda: ToolProgram(tmp_path / "none"))
        patched.setattr(artifact_api, "builder", lambda: none)
        for path in (shared, f"{shared}/document", _preview("public")):
            status, _, words = _see(side, path, "tester")
            assert (status, words) == (503, contract.TEXTS["artifacts"]["unbuilt"].encode())
        said = _ask(side, get(f"/api/shared/artifact?id={shared[3:]}")(side))
        assert said[0][0].split()[1] == "503"
        assert b"secret" not in said[1]
        listed = _json(side, "/api/artifacts", "tester")["artifacts"]
        assert [one["kind"] for one in listed] == ["html"]  # by its name


@pytest.mark.parametrize("piece", ["<", "<meta", '<meta name="viewport" content="', "<link>"])
def test_the_largest_document_is_sent_whatever_it_repeats(side: Side, piece: str) -> None:
    words = piece * (MAX_ARTIFACT_BYTES // len(piece))
    (files_of(side) / FILES["private"][0]).write_text(words, "utf-8")
    sent = words if piece == "<" else words.replace("<", "<!")
    assert _see(side, _preview("private"), "tester")[::2] == (200, sent.encode())


def test_a_document_is_shown_to_whoever_sees_its_page(side: Side) -> None:
    said = {}
    for who in ("", "tester", "owner", "second"):
        for name in FILES:
            page = _see(side, f"/a/{side.kept[name]}", who, framed=False)[0]
            said[name, who] = (page, *_see(side, f"/a/{side.kept[name]}/document", who)[::2])
    gone = b"Artifact not found."
    for who in ("", "owner", "second"):
        assert said["private", who] == (404, 404, gone)
    assert said["listed", ""] == (403, 404, gone)
    assert said["listed", "second"] == said["listed", "owner"] == (403, 404, gone)
    assert said["private", "tester"] == (200, 200, b"mine")
    assert said["listed", "tester"] == (200, 200, b"for a few")
    for who in ("", "tester"):
        assert said["public", who] == (200, 200, SENT)
        assert said["replaced", who] == (404, 404, gone)  # not what was approved
        assert said["markdown", who] == (200, 404, gone)
        assert said["bytes", who][:2] == (415, 415)
    for odd in ("/a/" + "x" * 24 + "/document", "/a/document", "/a/x/y/document"):
        assert _see(side, odd)[0] == 404


def test_the_document_of_a_removed_account_is_gone(side: Side) -> None:
    shared = f"/a/{side.kept['public']}/document"
    side.store.allow(TESTER, permitted=False)
    assert _see(side, shared)[::2] == (404, b"Artifact not found.")
    side.store.allow(TESTER, permitted=True)
    assert _see(side, shared)[0] == 200


def test_a_preview_is_for_its_account_alone_and_framed_by_its_page(side: Side) -> None:
    status, policy, body = _see(side, _preview("public"), "tester")
    assert (status, body) == (200, SENT)
    assert policy == (
        f"sandbox allow-scripts {POPUPS}; {STRICT}; script-src {SCRIPTS}; "
        f"frame-ancestors 'self' {PAGE}"
    )
    assert _see(side, _preview("public"))[0] == 401
    assert _see(side, _preview("public"), "second")[0] == 403  # before the terms
    assert _see(side, _preview("public"), "owner")[0] == 404


def test_a_bad_preview_says_what_the_artifact_itself_says(side: Side) -> None:
    for path in ("", "../notes.txt", "artifacts/html/none.html", "artifacts/html/../../a.html"):
        query = f"?path={quote(path, safe='')}"
        status, policy, words = _see(side, f"/api/artifact/preview{query}", "tester")
        head, same = _ask(side, get(f"/api/artifact{query}", "tester")(side))
        assert (str(status), words.decode()) == (head[0].split()[1], json.loads(same)["error"])
        assert "frame-ancestors 'self' " in policy  # so that the words are seen in the frame
    assert _see(side, _preview("markdown"), "tester")[0] == 404
    assert _see(side, _preview("bytes"), "tester")[0] == 415
    twice = f"{_preview('public')}&path=artifacts%2Fhtml%2Fprivate.html"
    assert _see(side, twice, "tester")[0] == 404
    (files_of(side) / FILES["public"][0]).write_bytes(b"x" * (MAX_ARTIFACT_BYTES + 1))
    assert _see(side, _preview("public"), "tester")[0] == 404


def test_a_preview_is_the_version_beside_it_or_says_that_it_changed(side: Side) -> None:
    file = files_of(side) / FILES["public"][0]
    first = file_revision(file.lstat())
    assert _see(side, _preview("public", first), "tester")[::2] == (200, SENT)
    file.write_bytes(b"newer")
    changed = contract.TEXTS["artifacts"]["changed"].encode()
    assert _see(side, _preview("public", first), "tester")[::2] == (409, changed)
    now = file_revision(file.lstat())
    assert _see(side, _preview("public", now), "tester")[::2] == (200, b"newer")


def _sent(side: Side) -> int:
    with closing(sqlite3.connect(side.site.usage_store().file)) as db:
        found = db.execute(
            "SELECT download_used FROM account WHERE profile = ?", (side.kept["tester profile"],)
        ).fetchone()
    return found[0] if found else 0


def test_a_visit_counts_once_for_the_owner_of_the_document(side: Side) -> None:
    before, shared = _sent(side), f"/a/{side.kept['public']}"
    with closing(sqlite3.connect(side.site.artifact_store().file)) as db, db:
        db.execute("UPDATE artifact_share SET updated_at = updated_at + 60")  # approved long ago
    assert _see(side, shared, framed=False)[0] == 200
    assert _sent(side) == before
    _see(side, f"{shared}/document")
    assert _sent(side) == before + len(HOSTILE)
    _see(side, _preview("public"), "tester")
    assert _sent(side) == before + 2 * len(HOSTILE)
    usage = side.site.usage_store()
    usage.record_transfer(
        side.kept["tester profile"], "download", usage.limits.download_bytes_per_hour
    )
    for path, who in ((f"{shared}/document", ""), (_preview("public"), "tester")):
        status, policy, words = _see(side, path, who)
        assert status == 429
        assert b"hourly download limit" in words
        assert policy.startswith("sandbox ")


def test_no_page_is_built_once_the_hours_limit_is_reached(side: Side) -> None:
    shared = f"/a/{side.kept['public']}"
    built: list[str] = []

    class Counted:
        @staticmethod
        def show(page: str) -> str:
            built.append(page)
            raise NotBuiltError

    store, usage = side.site.artifact_store(), side.site.usage_store()
    with closing(sqlite3.connect(store.file)) as db, db:
        db.execute("UPDATE artifact_share SET updated_at = updated_at + 60")  # approved long ago
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(artifact_api, "builder", Counted)
        # Only a look at what it holds tells that it is no page, and the page around it is not
        # counted: with other answers below, nothing was built to find that out.
        count_as_older(store, older=False)
        assert _see(side, _preview("public"), "tester")[0] == 404
        count_as_older(store)
        assert _see(side, shared, framed=False)[0] == 200
        before = len(built)
        assert (before > 0) == (side.front is None)
        most = usage.limits.download_bytes_per_hour
        usage.record_transfer(side.kept["tester profile"], "download", most)
        for path in (shared, f"{shared}/document", f"/api/shared/artifact?id={shared[3:]}"):
            said = _ask(side, get(path)(side))
            assert said[0][0].split()[1] == "429", path
        count_as_older(store, older=False)
        assert _see(side, _preview("public"), "tester")[0] == 429
        assert len(built) == before


def test_a_page_whose_file_changed_since_reads_it_and_counts_it(side: Side) -> None:
    before, shared = _sent(side), f"/a/{side.kept['public']}"
    with closing(sqlite3.connect(side.site.artifact_store().file)) as db, db:
        db.execute("UPDATE artifact_share SET updated_at = updated_at - 60")
    assert _see(side, shared, framed=False)[0] == 200  # changed, and still what was approved
    assert _sent(side) == before + len(HOSTILE)
    (files_of(side) / FILES["public"][0]).write_bytes(b"other")
    assert _see(side, shared, framed=False)[0] == 404
    (files_of(side) / FILES["private"][0]).unlink()
    assert _see(side, f"/a/{side.kept['private']}", "tester", framed=False)[0] == 404
