"""HTML artifacts as documents of their own: only the scripts of Jarvis's reports run (ADR 0070)."""

import base64
import hashlib
import json
import re
import sqlite3
from contextlib import closing
from importlib import resources
from typing import TYPE_CHECKING
from urllib.parse import quote

import pytest
from front_files import files_of, lend
from front_program import needs_program
from front_sides import PAGE, SITE, TESTER, Side, get, post, serving

from jarvis import contract
from jarvis.artifacts import MAX_ARTIFACT_BYTES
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
    '<meta name="viewport" content="a" http-equiv="refresh"><meta\nhttp-equiv=refresh content=1>'
    '<LINK rel=preconnect href="//a.example"><p>Grüße &lt;link&gt; <links></p>'
    "<l\u0131nk><l\u0130nk><lin\u212a><"  # letters that only look like it are no tag
    '<iframe srcdoc="&lt;link rel=dns-prefetch href=//a.example&gt;"></iframe>'
    "<iFrame/srcdoc=a><frame src=a><object data=a></object><embed src=a><svg><link><"
)
ASKS_NOTHING = (
    '<meta charset="utf-8"><meta name="viewport" content="width=device-width"><!META charset=utf-8>'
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


def test_the_scripts_that_run_are_those_of_the_shipped_templates() -> None:
    folder = resources.files("jarvis") / "prompts" / "templates"
    for name in ("artifact-report.html", "artifact-plan.html"):
        found = re.findall(r"<script>(.*?)</script>", (folder / name).read_text("utf-8"), re.DOTALL)
        assert len(found) == 1
        digest = base64.b64encode(hashlib.sha256(found[0].encode()).digest()).decode()
        assert f"sha256-{digest}" in contract.PAGES["document"]["scripts"]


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
    templates = resources.files("jarvis") / "prompts" / "templates"
    for name in ("artifact-report.html", "artifact-plan.html"):
        content = (templates / name).read_bytes()
        (files_of(side) / path).write_bytes(content)
        assert _see(side, _preview("private"), "tester")[::2] == (200, content)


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
