"""Shared artifacts through the Rust program: their pages, and who signs in only to see one."""

import base64
import json
import re
from typing import TYPE_CHECKING

import pytest
from front_files import alike_on_both, count_as_older, files_of, lend
from front_program import needs_program
from front_sides import (
    SECOND,
    SITE,
    Providers,
    Side,
    Step,
    alike,
    both,
    get,
    post,
    stand_ins,
)

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

pytestmark = needs_program
MARKDOWN = "# Grüße <b>\n\n- **a** [b](https://example.com/?a=1&b=2)\n\n|a|b|\n|-|:-:|\n|1|`2`|\n"
FILES = {
    "words": ("artifacts/plans/words.md", MARKDOWN.encode()),
    "page": ("artifacts/html/page.html", b"<h1 class=\"a\">Hi</h1><script>alert('&')</script>"),
    "code": ("artifacts/code/a.py", b"if a < b & c:\n    print('x')\n"),
    "bytes": ("artifacts/code/bytes.bin", bytes(range(256))),
    "listed": ("artifacts/notes/listed.md", b"for few"),
    "others": ("artifacts/notes/others.md", b"for others"),
    "private": ("artifacts/notes/private.md", b"for one"),
    "replaced": ("artifacts/notes/replaced.md", b"before"),
    "gone": ("artifacts/notes/gone.md", b"gone soon"),
}
LISTS = {
    "listed": [
        {"provider": "google", "target": "guest@example.com"},
        {"provider": "discord", "target": "77"},
        {"provider": "google", "target": SECOND.upper()},
    ],
    "others": [
        {"provider": "google", "target": "else@example.com"},
        {"provider": "google", "target": "d@example.test"},  # known for a Discord account alone
    ],
}


@pytest.fixture
def sides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[tuple[Side, Side]]:
    with stand_ins(monkeypatch) as providers, both(tmp_path) as servers:
        assert isinstance(providers, Providers)
        for side, name in zip(servers, ("python files", "rust files"), strict=True):
            lend(side, tmp_path / name)
            _share(side)
            count_as_older(side.site.artifact_store())
        yield servers


def _share(side: Side) -> None:
    folder = files_of(side)
    for name, (path, content) in FILES.items():
        (folder / path).parent.mkdir(parents=True, exist_ok=True)
        (folder / path).write_bytes(content)
        mode = "private" if name == "private" else "whitelist" if name in LISTS else "public"
        body = {"path": path, "mode": mode, "whitelist": LISTS.get(name, [])}
        if name == "page":
            body["title"] = 'A "title" {who} <\'&>'
        said = side.send(post("/api/artifacts/share", body, "tester")(side))
        side.kept[f"{name} id"] = json.loads(said.partition(b"\r\n\r\n")[2])["share"]["id"]
    (folder / FILES["replaced"][0]).write_bytes(b"after")
    (folder / FILES["gone"][0]).unlink()


def _viewer(side: Side, name: str, callback: str, code: str, artifact: str = "listed") -> str:
    """Sign in for a shared page alone, and keep the cookie as `name`. Return the last reply."""
    start = side.send(get(f"/artifact-auth/{name}/start?artifact={{{artifact} id}}")(side)).decode()
    found = re.search(r"[?&]state=([\w-]+)", start)
    assert found, start
    back = get(
        f"{callback}?code={code}&state={found[1]}", cookies=f"__Host-jarvis-{name}={found[1]}"
    )
    reply = side.send(back(side)).decode()
    if cookie := re.search(r"__Host-jarvis-viewer=([\w-]{43})", reply):
        side.kept[f"{code} viewer"] = cookie[1]
    return alike(start) + alike(reply)


def _signed_in(side: Side) -> list[str]:
    return [
        _viewer(side, "google", "/auth/google/callback", "guest"),
        _viewer(side, "discord", "/auth/callback", "one"),
        _viewer(side, "google", "/auth/google/callback", "refused"),
    ]


def _views(who: str = "", viewer: str = "") -> list[tuple[str, Step]]:
    cookies = f"__Host-jarvis-viewer={{{viewer} viewer}}" if viewer else ""
    return [
        (f"{kind} of {name} for {who or viewer or 'a stranger'}", get(path, who, cookies=cookies))
        for name in FILES
        for kind, path in (
            ("page", f"/a/{{{name} id}}"),
            ("words", f"/api/shared/artifact?id={{{name} id}}"),
            ("document", f"/a/{{{name} id}}/document"),
        )
    ]


def test_everyone_sees_the_same_on_both(sides: tuple[Side, Side]) -> None:
    python, rust = (_signed_in(side) for side in sides)
    assert rust == python
    for side in sides:
        assert {"guest viewer", "one viewer"} <= side.kept.keys()
        assert "refused viewer" not in side.kept
    asked = [("", ""), ("tester", ""), ("owner", ""), ("second", ""), ("discord", "")]
    asked += [("", "guest"), ("", "one"), ("owner", "guest"), ("tester", "one")]
    said = {
        name: alike_on_both(sides, name, step, handed_on=False)
        for who, viewer in asked
        for name, step in _views(who, viewer)
    }
    status = {name: reply.split()[1] for name, reply in said.items()}
    for name in ("words", "page", "code"):
        assert status[f"page of {name} for a stranger"] == "200"
    assert status["page of bytes for a stranger"] == "415"
    for name in ("private", "replaced", "gone"):
        assert status[f"page of {name} for a stranger"] == "404"
        assert status[f"words of {name} for guest"] == "404"
    assert status["page of private for tester"] == "200"
    for who, listed in {
        "guest": "200",
        "one": "403",
        "second": "200",
        "discord": "200",
        "a stranger": "403",
    }.items():
        assert status[f"page of listed for {who}"] == listed
        assert status[f"words of others for {who}"] == "403"
    assert "View only<" in said["page of listed for guest"]
    assert "for few" not in said["page of listed for a stranger"]
    assert '/document"></iframe>' in said["page of page for a stranger"]
    assert "<script>alert" not in said["page of page for a stranger"]


def test_a_sign_in_for_a_shared_page_opens_nothing_else(sides: tuple[Side, Side]) -> None:
    for side in sides:
        _signed_in(side)
        assert side.store.session(side.kept["guest viewer"]) is None
        side.kept["taken"] = side.kept["guest viewer"]
    as_session = "__Host-jarvis-chat={taken}; __Host-jarvis-viewer={taken}"
    for path in ("/api/me", "/api/files", "/api/artifacts"):
        said = alike_on_both(sides, path, get(path, cookies=as_session), handed_on=False)
        assert '"subject": null' in said or " 401 " in said
    session = get("/a/{listed id}", cookies="__Host-jarvis-viewer={tester}")
    assert " 403 " in alike_on_both(sides, "a session as a viewer", session, handed_on=False)


ODD: list[tuple[str, Step]] = [
    *(
        (f"page {path!r}", get(path))
        for path in ("/a/" + "x" * 24, "/a/short", "/a/" + "x" * 49, "/a/%41" + "x" * 20)
    ),
    *(
        (f"document {path!r}", get(path, extra="Sec-Fetch-Dest: iframe\r\n"))
        for path in ("/a/{page id}/document", "/a/" + "x" * 24 + "/document", "/a/document")
    ),
    ("words without an ID", get("/api/shared/artifact")),
    ("words of two", get("/api/shared/artifact?id={words id}&id={page id}")),
    ("words with much", get("/api/shared/artifact?id={words id}&a&b&c&d")),
    (
        "words for a page",
        get("/api/shared/artifact?id={listed id}", extra="Sec-Fetch-Mode: navigate\r\n"),
    ),
    ("begin for a public one", get("/artifact-auth/google/start?artifact={words id}")),
    ("begin for a private one", get("/artifact-auth/google/start?artifact={private id}")),
    ("begin for none", get("/artifact-auth/discord/start")),
    ("begin for two", get("/artifact-auth/discord/start?artifact={listed id}&artifact=x")),
    ("begin for one", get("/artifact-auth/discord/start?artifact={listed id}")),
]


def test_odd_addresses_are_answered_alike(sides: tuple[Side, Side]) -> None:
    for name, step in ODD:
        alike_on_both(sides, name, step, handed_on=False)
    for path in ("/a/", "/a/x/y", "/a", "/artifact-auth/github/start"):
        assert " 404 " in alike_on_both(sides, path, get(path), handed_on=True)


def _out(query: str = "?artifact={listed id}", *, origin: str = SITE, length: str = "0") -> Step:
    """Send the form of a shared page, which has no fields."""

    def step(side: Side) -> str:
        form = f"Content-Type: application/x-www-form-urlencoded\r\nContent-Length: {length}\r\n"
        head = get("X", cookies="__Host-jarvis-viewer={guest viewer}", extra=form)(side)
        address = "/artifact-auth/logout" + query.format(**side.kept)
        return head.replace("GET X", f"POST {address}").replace(
            "\r\n\r\n", f"\r\nOrigin: {origin}\r\n\r\n"
        )

    return step


def test_a_viewer_signs_out_alike(sides: tuple[Side, Side]) -> None:
    seen = _views(viewer="guest")
    page = next(step for name, step in seen if name == "page of listed for guest")
    for query, to in (
        ("?artifact={listed id}", "/a/ARTIFACT"),
        ("?artifact={words id}", "/"),
        ("?artifact={listed id}&artifact=x", "/"),
        ("", "/"),
    ):
        for side in sides:
            _signed_in(side)
        assert " 200 " in alike_on_both(sides, "before", page, handed_on=False)
        said = alike_on_both(sides, f"out {query}", _out(query), handed_on=False)
        assert f"\r\nLocation: {to}\r\n" in said
        assert " 403 " in alike_on_both(sides, "after", page, handed_on=False)
    for side in sides:
        _signed_in(side)
    for origin in ("https://elsewhere.example", "null"):
        said = alike_on_both(sides, f"from {origin}", _out(origin=origin), handed_on=True)
        assert " 403 " in said
    assert " 200 " in alike_on_both(sides, "still in", page, handed_on=False)
    odd = _out(length="0\r\nTransfer-Encoding: chunked")
    alike_on_both(sides, "with a body of pieces", odd, handed_on=True)


def test_what_visitors_read_counts_for_the_owner_of_the_file(sides: tuple[Side, Side]) -> None:
    for side in sides:
        usage, profile = side.site.usage_store(), side.kept["tester profile"]
        usage.record_transfer(profile, "download", usage.limits.download_bytes_per_hour - 40)
    for name, status in (("code", "200"), ("words", "429"), ("listed", "403")):
        for path in (f"/a/{{{name} id}}", f"/api/shared/artifact?id={{{name} id}}"):
            said = alike_on_both(sides, path, get(path), handed_on=False)
            assert said.split()[1] == status, said
            if name == "code":
                break
    own = get("/api/usage", "owner")
    alike_on_both(sides, "the owner of the site pays nothing", own, handed_on=False)


def test_a_disk_that_is_not_there_is_said_alike(sides: tuple[Side, Side]) -> None:
    for side in sides:
        lend(side, files_of(side).parent).mounted = False
    for path in ("/a/{words id}", "/api/shared/artifact?id={words id}"):
        assert " 503 " in alike_on_both(sides, path, get(path), handed_on=False)


def test_the_log_does_not_name_what_was_shared(
    sides: tuple[Side, Side], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")
    for side in sides:
        side.send(get("/a/{words id}")(side))
        side.send(get("/api/shared/artifact?id={words id}")(side))
    for side in sides:
        assert side.kept["words id"] not in caplog.text
    assert base64.b64encode(MARKDOWN.encode()).decode() not in caplog.text
