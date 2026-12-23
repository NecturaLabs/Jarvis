"""Saved artifacts through the Rust program: what their owner lists, changes and shares."""

import json
import logging
import os
import re
import sqlite3
from contextlib import closing
from typing import TYPE_CHECKING

import pytest
from front_files import alike_on_both, count_as_older, files_of, lend, words
from front_program import needs_program
from front_sides import (
    Side,
    Step,
    alike_lines,
    both,
    get,
    post,
    serving,
    told,
)
from waiting import wait_until

from jarvis import logfiles
from jarvis_host.webchat.server import MAX_BODY, MAX_EDIT_BODY
from jarvis_host.webchat.workspaces import file_revision

if TYPE_CHECKING:
    from collections import Counter
    from collections.abc import Generator, Mapping
    from pathlib import Path

    from front_sides import Line

pytestmark = needs_program
FILES = {
    "artifacts/plans/launch.md": b"# Launch\n",
    "artifacts/plans/old.MD": b"old",
    "artifacts/research/report.md": "Grüße\n".encode(),
    "artifacts/html/page.html": b"<h1>Hello</h1>",
    "artifacts/code/a.py": b"print(1)\n",
    "artifacts/code/full.txt": b"x" * 262_144,
    "artifacts/code/over.txt": b"x" * 262_145,
    "artifacts/code/half.txt": b"x" * 131_073,
    "artifacts/code/bytes.bin": bytes(range(256)),
    "artifacts/notes/.hidden.md": b"hidden",
    "artifacts/notes/with space.md": b"not one",
    "artifacts/notes/Ünï.md": b"not one either",
    "artifacts/notes/deep/a.md": b"deeper",
    "artifacts/other/a.md": b"no category",
    "artifacts/top.md": b"at the top",
    "notes.txt": b"no artifact",
}
LAUNCH, PAGE = "artifacts/plans/launch.md", "artifacts/html/page.html"


@pytest.fixture
def sides(tmp_path: Path) -> Generator[tuple[Side, Side]]:
    with both(tmp_path) as servers:
        for side, name in zip(servers, ("python files", "rust files"), strict=True):
            lend(side, tmp_path / name)
            _seed(files_of(side))
            count_as_older(side.site.artifact_store())
        yield servers


def _seed(folder: Path) -> None:
    for name, content in FILES.items():
        file = folder / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content)
    (folder / "artifacts/notes/link.md").symlink_to(folder / "notes.txt")


def _change(what: str, body: object, who: str = "tester") -> Step:
    """Ask for a change; "NOW" as the revision is the one its file has at that moment."""

    def step(side: Side) -> str:
        sent = body
        if isinstance(body, dict) and body.get("revision") == "NOW":
            sent = {**body, "revision": file_revision((files_of(side) / body["path"]).lstat())}
        return post(f"/api/artifacts/{what}", sent, who)(side)

    return step


def _new(title: object = "Launch Plan!", **more: object) -> Mapping[str, object]:
    return {"title": title, "category": "plans", "kind": "markdown", "content": "# é", **more}


def _share(path: object = LAUNCH, mode: object = "public", **more: object) -> dict[str, object]:
    return {"path": path, "mode": mode, **more}


def _people(*entries: object, **more: object) -> dict[str, object]:
    return _share(mode="whitelist", whitelist=[*entries], **more)


def _google(target: object) -> dict[str, object]:
    return {"provider": "google", "target": target}


def _discord(target: object) -> dict[str, object]:
    return {"provider": "discord", "target": target}


LIST = get("/api/artifacts", "tester")
STALE = "0" * 64
READ = [name for name in FILES if name != "artifacts/notes/Ünï.md"]
STEPS: list[tuple[str, Step]] = [
    ("list", LIST),
    ("list again", LIST),
    ("list another's", get("/api/artifacts", "owner")),
    ("list as a stranger", get("/api/artifacts")),
    ("list before the terms", get("/api/artifacts", "second")),
    *(
        (f"read {path!r}", get(f"/api/artifact?path={path.replace(' ', '%20')}", "tester"))
        for path in [*READ, "", "../notes.txt", "artifacts/notes/link.md", "artifacts/plans/no.md"]
    ),
    ("read nothing", get("/api/artifact", "tester")),
    *(
        (f"preview {what!r}", get(f"/api/artifact/preview{what}", who, extra=extra))
        for what, who, extra in (
            (f"?path={PAGE}", "tester", ""),
            (f"?path={PAGE}&revision={'0' * 48}", "tester", "Sec-Fetch-Dest: iframe\r\n"),
            (f"?path={PAGE}&revision=&a=1", "tester", "Sec-Fetch-Mode: navigate\r\n"),
            (f"?path={PAGE}&path={PAGE}", "tester", ""),
            (f"?path={LAUNCH}", "tester", "Sec-Fetch-Dest: iframe\r\n"),
            (f"?path={PAGE}&a&b&c&d", "tester", ""),
            ("?path=artifacts/html/none.html", "tester", "Sec-Fetch-Dest: document\r\n"),
            ("", "tester", ""),
            (f"?path={PAGE}&a=2", "owner", ""),
            (f"?path={PAGE}&a=3", "second", ""),
            (f"?path={PAGE}&a=4", "", ""),
        )
    ),
    ("read two", get(f"/api/artifact?path={LAUNCH}&path={PAGE}", "tester")),
    ("read with much", get(f"/api/artifact?path={LAUNCH}&a&b&c&d", "tester")),
    ("read for a page", get("/api/artifact", "tester", extra="Sec-Fetch-Mode: navigate\r\n")),
    ("read another's", get(f"/api/artifact?path={LAUNCH}", "owner")),
    # Making one.
    ("create", _change("create", _new())),
    ("create it again", _change("create", _new())),
    ("create over it", _change("create", _new(content="new", overwrite=True))),
    (
        "create a large one",
        _change("create", _new("Large", kind="code", language="python", content="x" * 200_000)),
    ),
    ("create over it as 2", _change("create", _new(overwrite=True, version=2))),
    ("create as 2", _change("create", _new("As 2", version=2))),
    ("create as 3", _change("create", _new("As 3", version=3))),
    ("create with a revision", _change("create", _new("Revised", revision=STALE))),
    ("create code", _change("create", _new("A b", kind="code", language=" Python "))),
    ("create a page as code", _change("create", _new("Own", kind="code", language="html"))),
    ("create in that folder", _change("create", _new("A b", category="html"))),
    ("create of accents", _change("create", _new("  Été à Zürich 世界  "))),
    ("create of marks", _change("create", _new("???"))),
    ("create with a long title", _change("create", _new("long " * 60))),
    ("create empty", _change("create", _new("Empty", content=""))),
    *(
        (f"create with {bad}", _change("create", _new(**bad)))
        for bad in (
            {"title": ""},
            {"title": " \x1f"},
            {"title": 1},
            {"title": None},
            {"content": None},
            {"content": 1},
            {"category": "other"},
            {"category": ["plans"]},
            {"category": None},
            {"kind": "pdf"},
            {"kind": "html"},
            {"kind": "report"},
            {"kind": 1},
            {"language": 1},
            {"language": None},
            {"overwrite": 1},
            {"overwrite": None},
        )
    ),
    ("create nothing", _change("create", {})),
    ("create as a stranger", _change("create", _new(), "")),
    ("create before the terms", _change("create", _new(), "second")),
    # Sharing one.
    ("share", _change("share", _share())),
    ("list shared", LIST),
    ("read shared", get(f"/api/artifact?path={LAUNCH}", "tester")),
    ("share with a title", _change("share", _share(title="  A title  "))),
    ("share with a long title", _change("share", _share(PAGE, title="t" * 200))),
    ("share without a title", _change("share", _share(title=None))),
    ("share with no title", _change("share", _share(title=""))),
    ("share what was read", _change("share", _share(revision="NOW"))),
    ("share what was", _change("share", _share(revision=STALE))),
    ("share no revision", _change("share", _share(revision=None))),
    ("share an odd revision", _change("share", _share(revision=1))),
    ("share an odd title", _change("share", _share(title=1))),
    ("share an odd path", _change("share", _share(1))),
    ("share an odd mode", _change("share", _share(mode=1))),
    ("share for everyone", _change("share", _share(mode="everyone"))),
    ("share nothing for everyone", _change("share", _share("artifacts/plans/no.md", "everyone"))),
    ("share no artifact", _change("share", _share("notes.txt"))),
    ("share nothing", _change("share", {})),
    ("share what is not there", _change("share", _share("artifacts/plans/no.md"))),
    ("keep what is not there", _change("share", _share("artifacts/plans/no.md", "private"))),
    ("share a link", _change("share", _share("artifacts/notes/link.md"))),
    ("share the largest", _change("share", _share("artifacts/code/full.txt"))),
    ("share a larger one", _change("share", _share("artifacts/code/over.txt"))),
    ("share bytes", _change("share", _share("artifacts/code/bytes.bin"))),
    ("share another's", _change("share", _share(), "owner")),
    (
        "share with people",
        _change(
            "share", _people(_google(" B@Example.com "), _discord(" 12 "), _google("a@example.com"))
        ),
    ),
    (
        "share with one twice",
        _change("share", _people(_google("A@example.com"), _google("a@example.com"))),
    ),
    ("share with the same", _change("share", _share(mode="whitelist"))),
    ("share with nobody", _change("share", _people())),
    ("share with a hundred", _change("share", _people(*map(_discord, map(str, range(100)))))),
    ("share with more", _change("share", _people(*map(_discord, map(str, range(101)))))),
    *(
        (f"share with {bad}", _change("share", _people(_google("a@example.com"), bad)))
        for bad in (
            1,
            None,
            [],
            {},
            {"provider": "google"},
            {"target": "a@example.com"},
            _google(1),
            _google("nobody"),
            _google("a" * 250 + "@example.com"),
            _discord("name#1"),
            _discord("١٢"),
            {"provider": "github", "target": "a"},
        )
    ),
    ("share with a word", _change("share", _share(whitelist="a@example.com"))),
    ("share with no list", _change("share", _share(whitelist=None))),
    ("list people", LIST),
    # Editing one.
    ("save", _change("save", {"path": LAUNCH, "content": "after\n", "revision": "NOW"})),
    ("list saved", LIST),
    ("save what was", _change("save", {"path": LAUNCH, "content": "x", "revision": STALE})),
    ("save no revision", _change("save", {"path": LAUNCH, "content": "x"})),
    ("save no revision as 2", _change("save", {"path": LAUNCH, "content": "x", "version": 2})),
    ("save a part", _change("save", {"path": LAUNCH, "content": "x", "complete": False})),
    (
        "save the largest",
        _change("save", {"path": PAGE, "content": "x" * 262_144, "revision": "NOW"}),
    ),
    ("save more", _change("save", {"path": PAGE, "content": "x" * 262_145, "revision": "NOW"})),
    (
        "save over a larger one",
        _change("save", {"path": "artifacts/code/over.txt", "content": "x", "revision": "NOW"}),
    ),
    ("save a null", _change("save", {"path": PAGE, "content": "\0", "revision": "NOW"})),
    ("save no path", _change("save", {"content": "x"})),
    ("save no artifact", _change("save", {"path": "notes.txt", "content": "x"})),
    # Deleting one.
    ("share again", _change("share", _share())),
    ("delete what was", _change("delete", {"path": LAUNCH, "revision": STALE})),
    ("delete a part", _change("delete", {"path": LAUNCH, "complete": False})),
    ("delete no revision as 2", _change("delete", {"path": LAUNCH, "version": 2})),
    ("delete", _change("delete", {"path": LAUNCH, "revision": "NOW"})),
    ("delete it again", _change("delete", {"path": LAUNCH, "recursive": True})),
    ("delete as 2", _change("delete", {"path": PAGE, "revision": "NOW", "version": 2})),
    (
        "delete a large one as 2",
        _change("delete", {"path": "artifacts/code/half.txt", "revision": "NOW", "version": 2}),
    ),
    ("delete a large one", _change("delete", {"path": "artifacts/code/half.txt"})),
    ("delete no path", _change("delete", {})),
    ("delete no artifact", _change("delete", {"path": "notes.txt"})),
    ("list the rest", LIST),
]


def _shares(side: Side) -> dict[str, list[tuple[object, ...]]]:
    """Return what is kept of how artifacts are shared, by path in place of the made-up IDs."""
    queries = {
        "shares": "SELECT profile, path, title, mode, created_at <= updated_at FROM artifact_share",
        "contents": "SELECT path, digest FROM artifact_content JOIN artifact_share ON"
        " id = artifact_id",
        "people": "SELECT path, provider, target FROM artifact_whitelist JOIN artifact_share ON"
        " id = artifact_id",
        "left over": "SELECT artifact_id FROM artifact_content WHERE artifact_id NOT IN"
        " (SELECT id FROM artifact_share)",
    }
    with closing(sqlite3.connect(side.site.artifact_store().file)) as db:
        return {name: sorted(db.execute(query)) for name, query in queries.items()}


def test_every_step_with_artifacts_is_the_same_on_both(sides: tuple[Side, Side]) -> None:
    assert len(dict(STEPS)) == len(STEPS)
    said = {name: alike_on_both(sides, name, step, handed_on=False) for name, step in STEPS}
    python, rust = (_shares(side) for side in sides)
    assert rust == python
    assert python["shares"]
    assert not python["left over"]
    kept = [
        {str(file.relative_to(root)): file.read_bytes() for file in root.rglob("*.*")}
        for root in (files_of(side) for side in sides)
    ]
    assert kept[1] == kept[0]
    assert "artifacts/plans/launch-plan.md" in kept[0]
    assert '"mode": "public"' in said["share"]
    assert '"mode": "private"' in said["save"]
    assert {name for name, reply in said.items() if "HTTP/1.1 5" in reply} == set()


def test_a_new_file_does_not_inherit_who_may_see_it(sides: tuple[Side, Side]) -> None:
    for name, step in (
        ("create", _change("create", _new("Kept"))),
        (
            "share",
            _change("share", _people(_google("a@example.com"), path="artifacts/plans/kept.md")),
        ),
        ("create over it", _change("create", _new("Kept", overwrite=True))),
    ):
        said = alike_on_both(sides, name, step, handed_on=False)
        assert " 200 " in said, name
    assert '"mode": "private"' in said
    assert '"whitelist": []' in said


def test_artifacts_without_a_workspace_are_refused_alike(sides: tuple[Side, Side]) -> None:
    steps = [
        ("list", LIST),
        ("read", get(f"/api/artifact?path={LAUNCH}", "tester")),
        ("create", _change("create", _new())),
        ("save", _change("save", {"path": LAUNCH, "content": "x", "revision": STALE})),
        ("delete", _change("delete", {"path": LAUNCH})),
        ("share", _change("share", _share())),
    ]
    for side in sides:
        workspaces = lend(side, files_of(side).parent)
        workspaces.mounted = False
    for name, step in steps:
        assert " 503 " in alike_on_both(sides, f"no disk: {name}", step, handed_on=False)
    keep = _change("share", _share(mode="private"))
    assert " 200 " in alike_on_both(sides, "keep", keep, handed_on=False)


def test_a_file_name_that_is_no_text_is_for_python(sides: tuple[Side, Side]) -> None:
    for side in sides:
        (files_of(side) / os.fsdecode(b"artifacts/notes/\xff")).write_text("odd")
    assert " 200 " in alike_on_both(sides, "list", LIST, handed_on=True)


def test_the_hour_has_a_limit_on_artifacts_too(sides: tuple[Side, Side]) -> None:
    for side in sides:
        usage, profile = side.site.usage_store(), side.kept["tester profile"]
        usage.record_transfer(profile, "upload", usage.limits.upload_bytes_per_hour - 5010)
        usage.record_transfer(profile, "download", usage.limits.download_bytes_per_hour - 20)
    much = {"content": "x" * 100}
    for name, step in (
        ("read much", get("/api/artifact?path=artifacts/code/full.txt", "tester")),
        ("create much", _change("create", _new(**much))),
        ("save much", _change("save", {"path": LAUNCH, "revision": "NOW", **much})),
    ):
        assert " 429 " in alike_on_both(sides, name, step, handed_on=False), name


def test_a_large_artifact_is_read_for_an_account_alone(sides: tuple[Side, Side]) -> None:
    large = _new(content="x" * MAX_BODY)
    for who, status in (("", " 401 "), ("second", " 403 ")):
        step = _change("create", large, who)
        assert status in alike_on_both(sides, f"create as {who}", step, handed_on=True)
    for what in ("create", "save"):
        small = _change(what, {})

        def over(side: Side, step: Step = small) -> str:
            return step(side).replace("Length: 2\r", f"Length: {MAX_EDIT_BODY + 1}\r")

        assert " 400 " in alike_on_both(sides, f"{what} too much", over, handed_on=True)


def test_a_change_that_cannot_be_kept_has_no_answer(sides: tuple[Side, Side]) -> None:
    """The file is made, but who may see it cannot be written: nobody is told that it went well."""
    for side in sides:
        side.site.artifact_store().prepare()
        with closing(sqlite3.connect(side.site.artifact_store().file)) as db:
            db.execute(
                "CREATE TRIGGER no BEFORE INSERT ON artifact_share BEGIN SELECT RAISE(ABORT, 'no');"
                " END"
            )
            db.commit()
        assert not side.send(_change("create", _new("Broken"))(side))
        assert (files_of(side) / "artifacts/plans/broken.md").exists()


def test_both_servers_log_the_same_of_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(caplog.handler, "formatter", logfiles.JsonFormatter("web"))
    said: list[Counter[Line]] = []
    page = "ab" * 16
    with caplog.at_level(logging.DEBUG):
        for rust in (False, True):
            caplog.clear()
            with serving(tmp_path / str(rust), rust=rust) as side:
                lend(side, tmp_path / f"{rust} files")
                _seed(files_of(side))
                for _name, step in STEPS:
                    words(side, step)
                side.send(get("/api/me", extra=f"Jarvis-Request: {page}\r\n")(side))
                assert wait_until(lambda: page in caplog.text)
                for private in ("launch", "Launch", "a@example", "report.md"):
                    assert private not in caplog.text
                assert [line for line in told(caplog) if line["request"] == page]
                said.append(alike_lines(side, caplog))
    assert said[0] == said[1]


def test_what_the_program_makes_the_python_server_reads(sides: tuple[Side, Side]) -> None:
    side = sides[1]
    made = side.send(_change("create", _new("Both ways"))(side)).partition(b"\r\n\r\n")[2]
    share = json.loads(made)["share"]
    kept = side.site.artifact_store().get_by_id(share["id"])
    assert kept is not None
    assert re.fullmatch(r"[\w-]{24}", kept.id)
    assert {**kept.entry()} == share
    shared = _people(_google("a@example.com"), _discord("7"), path=kept.path, title="Two")
    side.send(_change("share", shared)(side))
    now = side.site.artifact_store().get_by_id(kept.id)
    assert now is not None
    assert (now.mode, now.title, now.created_at) == ("whitelist", "Two", kept.created_at)
    assert [item.target for item in now.whitelist] == ["7", "a@example.com"]
    content = (files_of(side) / kept.path).read_bytes()
    assert side.site.artifact_store().matches_content(now, content)
