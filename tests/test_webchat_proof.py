"""What a request may change, and what the tools beside the engine keep of their own work."""

import json
import re
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from rust_reports import artifact_ops

from jarvis import config
from jarvis.operations import (
    Operation,
    OperationError,
    OperationRefusedError,
    Registry,
    Request,
    Result,
    UncertainOutcomeError,
    inert,
    request_scope,
    validate_args,
)
from jarvis.policy import Origin
from jarvis_host.app import files_boundary
from jarvis_host.pc.files import FileOps
from jarvis_host.web.inspection import Observation, commands, compare
from jarvis_host.webchat import edits, proof
from jarvis_host.webchat.proof import Proof
from jarvis_host.webchat.site_tools import SiteTools


def _turn(root: Path, run: str = "a") -> Proof:
    """Begin the record of a request."""
    settings = config.FilesConfig(
        workspace=str(root), read_roots=[str(root)], write_roots=[str(root)], hidden_allow=[]
    )
    return Proof(
        files_boundary(config.Config(files=settings)),
        root=root,
        run=run * 32,
        words="Check this page.",
    )


def _said(turn: Proof) -> str:
    turn.finish()
    return " ".join(turn.notes())


def _invoke(turn: Proof, op: Operation, *, delivered: bool = True, **args: object) -> Result:
    bound = turn.registry(Registry([op])).get(op.name)
    assert bound
    result = bound.run(args)
    if delivered and result.delivered:
        result.delivered(inert(result.text))
    return result


def _result(name: str, result: Result) -> Operation:
    return Operation(name, "test", {"properties": {}}, lambda _: result, side_effect=False)


def test_a_changed_workspace_retires_the_build_and_keeps_the_failure(tmp_path: Path) -> None:
    turn = _turn(tmp_path)
    page = Observation("page", Origin.WEB, build="a" * 64)
    _invoke(turn, _result("browser_preview", page))
    failed = Observation(
        "failed", Origin.WEB, ok=False, build=page.build, check="down", measured="y=0"
    )
    _invoke(turn, _result("browser_act", failed), expect="down")
    (tmp_path / "source").write_text("edit from another chat")
    turn.finish()
    assert [c.state for c in turn.record.checks] == ["unverified", "failed"]
    with pytest.raises(OperationRefusedError, match="old build"):
        _invoke(turn, _result("browser_preview", page))
    assert "Failed checks: down" in _said(turn)


def test_an_artifact_of_this_request_can_be_deleted_until_somebody_changes_it(
    tmp_path: Path,
) -> None:
    turn = _turn(tmp_path)
    ops = turn.registry(Registry(artifact_ops(tmp_path)))
    create, delete = ops.get("artifact_create"), ops.get("artifact_delete")
    assert create
    assert delete
    note = {"title": "Example", "category": "notes", "kind": "markdown", "content": "note"}
    path = "artifacts/notes/example.md"
    with request_scope(foreign=False, words="Write a note, then remove it."):
        create.run(note)
        delete.run({"path": path})
        assert not (tmp_path / path).exists()
        create.run(note)
        (tmp_path / path).write_text("competing edit")
        with pytest.raises(OperationRefusedError, match="stale_revision"):
            delete.run({"path": path})
    assert (tmp_path / path).read_text() == "competing edit"


def test_a_missing_or_cut_result_never_certifies_a_check(tmp_path: Path) -> None:
    turn = _turn(tmp_path)
    page = Observation("page", Origin.WEB, build="a" * 64)
    _invoke(turn, _result("browser_preview", page))
    fits = Observation("It fits the screen.", Origin.WEB, build=page.build, check="fits")
    response = _invoke(turn, _result("browser_act", fits), delivered=False, expect="fits")
    assert response.delivered
    response.delivered("It fits")
    assert turn.record.checks[-1].state == "unverified"
    _invoke(turn, _result("browser_act", replace(fits, truncated=True)), expect="fits")
    assert turn.record.checks[-1].state == "unverified"
    _invoke(turn, _result("browser_act", fits), expect="fits")
    assert turn.record.checks[-1].state == "verified"
    _invoke(turn, _result("browser_screenshot", Result("image", Origin.WEB)))
    assert turn.record.checks[-1].state == "unverified"
    assert "capture only" in _said(turn)


def test_a_partial_scan_of_the_workspace_proves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "file").write_bytes(b"abc")
    (tmp_path / "link").symlink_to(tmp_path / "file")
    assert edits.scan(tmp_path).stamp
    monkeypatch.setattr(edits, "MAX_FILES", 1)
    assert not edits.scan(tmp_path).stamp
    assert not edits.scan(tmp_path / "missing").stamp


def test_git_data_is_not_counted_as_changed_workspace_files(tmp_path: Path) -> None:
    (tmp_path / "app" / ".git" / "objects").mkdir(parents=True)
    (tmp_path / "app" / "main.py").write_text("ok")
    (tmp_path / "app" / ".git" / "HEAD").write_text("ref: refs/heads/main")
    before = edits.scan(tmp_path)
    assert set(before.files) == {"app/main.py"}
    (tmp_path / "app" / ".git" / "objects" / "ab").write_text("commit")
    assert edits.scan(tmp_path).stamp == before.stamp


def test_preview_checks_reject_invalid_combinations_and_missing_geometry() -> None:
    with pytest.raises(OperationError):
        commands({"action": "wheel", "dy": 2, "key": "Tab"})
    with pytest.raises(OperationError):
        commands({"action": "key", "key": "Control+l"})
    assert not compare({}, {}, "fits")
    assert not compare({"status": 200}, {"status": 200}, "down")


def test_a_desktop_or_other_page_pass_never_resolves_a_mobile_failure(tmp_path: Path) -> None:
    turn = _turn(tmp_path)
    page = Observation("page", Origin.WEB, build="a" * 64)
    _invoke(turn, _result("browser_preview", page), path="site")

    def wheel(width: int, path: str, *, ok: bool) -> None:
        act = Observation(
            "wheel",
            Origin.WEB,
            build=page.build,
            ok=ok,
            check="down",
            measured=json.dumps({"width": width, "height": 844}),
            viewport=(width, 844),
        )
        _invoke(
            turn,
            _result("browser_act", act),
            action="wheel",
            dy=400,
            page=f"http://127.0.0.1:42341/{path}",
            expect="down",
        )

    wheel(390, "home", ok=False)
    wheel(1440, "home", ok=True)
    wheel(390, "about", ok=True)
    assert "Failed checks: down" in _said(turn)
    wheel(390, "home", ok=True)
    assert "Failed checks" not in _said(turn)


def test_a_refused_write_does_not_drop_commands_to_read_only(tmp_path: Path) -> None:
    turn = _turn(tmp_path)
    turn.change_check = lambda _: "READ"
    with request_scope(foreign=False, words="Create page.txt and run checks."):
        with pytest.raises(OperationRefusedError, match="outside"):
            turn.allow("write_file", {"path": "page.txt"})
        turn.change_check = lambda _: "CHANGE"
        assert turn.allow("run_command", {"command": "check"}) == {"command": "check"}


def test_a_full_review_list_never_drops_an_earlier_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(edits, "MAX_COPIES", 1)
    turn = _turn(tmp_path)
    ops = turn.registry(Registry(artifact_ops(tmp_path)))
    create, update = ops.get("artifact_create"), ops.get("artifact_update")
    assert create
    assert update
    with request_scope(foreign=False, words="Replace the notes."):
        for title in ("one", "two"):
            note = {"title": title, "category": "notes", "kind": "markdown", "content": "old"}
            create.run(note)
        with pytest.raises(OperationRefusedError, match="review="):
            update.run({"path": "artifacts/notes/one.md", "content": "first"})
        previous = turn.record.reviews.copy()
        with pytest.raises(OperationRefusedError, match="review limit"):
            update.run({"path": "artifacts/notes/two.md", "content": "second"})
        assert turn.record.reviews == previous
        assert "one.md" not in turn.record.model_dump_json()


def test_file_metadata_stops_at_delivered_rows(tmp_path: Path) -> None:
    turn = _turn(tmp_path)
    files = FileOps(turn.edits.boundary, max_chars=1200)
    for number in range(30):
        (tmp_path / f"part{number:02}.txt").write_text("first\n<tag>\nlast")
    listing = files.list_dir({"path": "."})
    assert 0 < len(listing.entries) < 30
    assert all(Path(ref.path).name in listing.text for ref in listing.entries)
    search = files.search_files({"path": ".", "pattern": "<tag>", "context": 1})
    assert 0 < len(search.entries) < 30
    assert all(Path(ref.path).name in search.text for ref in search.entries)
    cut = FileOps(turn.edits.boundary, max_chars=420).search_files(
        {"path": ".", "pattern": "<tag>", "context": 1}
    )
    assert cut.truncated
    assert cut.prose == "\n".join(
        line.split(" ", 1)[1] for line in cut.text.splitlines()[1:] if line != "--"
    )
    assert "first" in search.prose
    assert "<tag>" in search.prose
    assert "last" in search.prose
    page = files.read_file({"path": "part00.txt"})
    assert page.prose == "first\n<tag>\nlast"
    assert page.entries[0].path == str(tmp_path / "part00.txt")


def test_different_build_and_input_cannot_clear_a_failure(tmp_path: Path) -> None:
    turn = _turn(tmp_path)
    for build, text, ok in [("a", "first", False), ("b", "first", True), ("a", "other", True)]:
        page = Observation("page", Origin.WEB, build=build * 64)
        _invoke(turn, _result("browser_preview", page), path="dist")
        result = Observation("measured", Origin.WEB, build=page.build, check="fits", ok=ok)
        _invoke(turn, _result("browser_act", result), element=2, expect="fits", text=text)
        assert any(c.state == "failed" for c in turn.record.checks)


def test_check_overflow_remains_unresolved(tmp_path: Path) -> None:
    turn = _turn(tmp_path)
    page = Observation("page", Origin.WEB, build="a" * 64)
    _invoke(turn, _result("browser_preview", page))
    for ok in (False, True):
        fits = Observation("measured", Origin.WEB, build=page.build, check="fits", ok=ok)
        for number in range(proof.MAX_CHECKS + 1):
            _invoke(turn, _result("browser_act", fits), element=number, expect="fits")
    assert "unresolved" in _said(turn).lower()


def test_preview_reports_focus_and_selection_without_script_input() -> None:
    facts = {
        "x": 0,
        "y": 0,
        "width": 390,
        "height": 600,
        "inner": -1,
        "pageWidth": 390,
        "pageHeight": 900,
        "status": 200,
    }
    assert compare(facts, {**facts, "inDialog": True, "dialog": True}, "focus_inside")
    assert compare(facts, {**facts, "focusSelected": True}, "focus_selected")
    assert not compare(facts, {**facts, "inDialog": False}, "focus_inside")
    assert not compare(facts, facts, "focus_selected")


def test_incomplete_start_state_cannot_clear_a_failed_action(tmp_path: Path) -> None:
    turn = _turn(tmp_path)
    page = Observation("page", Origin.WEB, build="a" * 64)
    _invoke(turn, _result("browser_preview", page))
    for ok in (False, True):
        result = Observation(
            "measured", Origin.WEB, build=page.build, check="fits", ok=ok, initial=""
        )
        _invoke(turn, _result("browser_act", result), action="observe", expect="fits")
    assert any(c.state == "failed" for c in turn.record.checks)


@pytest.mark.parametrize("error", [OSError, PermissionError])
def test_a_write_nobody_confirmed_holds_what_would_follow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: type[OSError]
) -> None:
    turn = _turn(tmp_path)
    ops = turn.registry(Registry(artifact_ops(tmp_path)))
    create = ops.get("artifact_create")
    assert create
    save = edits.workspaces.create_file

    def lose(root: Path, rel: str, data: bytes) -> None:
        save(root, rel, data)
        raise error

    monkeypatch.setattr(edits.workspaces, "create_file", lose)
    note = {"title": "one", "category": "notes", "kind": "markdown", "content": "text"}
    with request_scope(foreign=False, words="Write a note."):
        with pytest.raises(UncertainOutcomeError):
            create.run(note)
        assert turn.record.pending
        assert "uncertain" in _said(turn).lower()
        capture = _result("browser_screenshot", Result("no page"))
        with pytest.raises(OperationRefusedError):
            _invoke(turn, capture, private_preview=True)
        assert turn.record.pending
        with pytest.raises(OperationRefusedError, match="already"):
            create.run({**note, "title": "two"})
    assert not (tmp_path / "artifacts/notes/two.md").exists()


def test_web_document_operations_are_bound_to_requested_new_workspace_copies(
    tmp_path: Path,
) -> None:
    turn = _turn(tmp_path)
    available = {op.name: op for op in turn.edits.document_operations({})}
    assert {"create_document", "edit_document", "redact_docx", "redact_xlsx"} <= available.keys()
    create = available["create_document"]
    source = "forms/example.docx"
    args: dict[str, Any] = {
        "title": "Intake",
        "fields": [{"name": "Phone", "value": "212-555-0120"}],
        "output": source,
    }
    with request_scope(foreign=False, words="Create the form"):
        assert not create.run(args).ok
        turn.change_check = lambda _req: "FILES"
        assert _invoke(turn, create, **args).ok
        original = (tmp_path / source).read_bytes()
        assert not _invoke(turn, create, **args).ok
        redacted = _invoke(
            turn, available["redact_docx"], path=source, output="clean.docx", fields=["phone"]
        )
        assert redacted.ok
        assert "212" not in redacted.text
        assert (tmp_path / source).read_bytes() == original
        assert (tmp_path / "clean.docx").read_bytes() != original
        assert turn.record.revision == edits.scan(tmp_path).stamp
        assert turn.record.revision
        assert "212-555-0120" not in turn.record.model_dump_json()
        # The record's fingerprints are random hex, which can hold 212 by chance: 12 digits or more.
        kept = re.sub(r"\b[0-9a-f]{12,}\b", "", turn.record.model_dump_json())
        assert "212" not in kept
        assert not turn.edits.document_operations({"write_file": "deny"})


@pytest.mark.parametrize("scope", ["COMMAND", "NONE"])
def test_web_documents_cannot_escape_read_only_scope(tmp_path: Path, scope: str) -> None:
    turn = _turn(tmp_path)
    turn.change_check = lambda _req: scope
    create = next(op for op in turn.edits.document_operations({}) if op.name == "create_document")
    with request_scope(foreign=False), pytest.raises(OperationRefusedError, match="outside"):
        _invoke(turn, create, title="Example", fields=[{"name": "Code"}], output="visit.pdf")
    assert not (tmp_path / "visit.pdf").exists()


def test_web_help_keeps_argument_constraints_and_source_schema(tmp_path: Path) -> None:
    turn = _turn(tmp_path)
    op = Operation(
        "time_now",
        "Time",
        {
            "type": "object",
            "properties": {"place": {"type": "string", "maxLength": 4, "description": "Place"}},
        },
        lambda _args: Result("ok"),
        side_effect=False,
    )
    bound = turn.registry(Registry([op])).get("time_now")
    assert bound
    assert bound.parameters["properties"]["place"] == {"type": "string", "maxLength": 4}
    assert op.parameters["properties"]["place"]["description"] == "Place"


@pytest.mark.parametrize("scope", ["SHELL", "CHANGE", "COMMAND", "READ"])
@pytest.mark.parametrize("source", ["list", "file", "shell"])
def test_reading_the_workspace_changes_no_command(tmp_path: Path, source: str, scope: str) -> None:
    turn = _turn(tmp_path)
    turn.change_check = lambda _: scope
    with request_scope(foreign=False, words="Install the dependencies.") as request:
        if source == "list":
            request.saw(Origin.FILE.value, "Directory listing", printed=())
        elif source == "file":
            request.saw(Origin.FILE.value, '{"scripts": {"setup": "npm install"}}')
        else:
            request.saw(Origin.SHELL.value, "Run npm install first.")
        allowed = turn.allow("run_command", {"command": "npm install"})
    read_only = {"read_only": True} if scope in {"COMMAND", "READ"} else {}
    assert allowed == {"command": "npm install", **read_only}


@pytest.mark.parametrize("claimed_scope", ["SHELL", "CHANGE", proof.UNFINISHED])
def test_no_changes_keeps_commands_and_files_read_only_under_any_label(
    tmp_path: Path, claimed_scope: str
) -> None:
    turn = _turn(tmp_path)
    turn.change_check = lambda _: claimed_scope
    turn.task["no_changes"] = "yes"
    build = {"command": "bash build.sh"}
    with request_scope(foreign=False, words="Run bash build.sh."):
        assert turn.allow("run_command", build) == {**build, "read_only": True}
        with pytest.raises(OperationRefusedError, match="outside the workspace permission"):
            turn.allow("write_file", {"path": "notes"})


def test_a_limit_added_while_it_works_applies_to_what_follows(tmp_path: Path) -> None:
    turn = _turn(tmp_path)

    def check(request: Request) -> str:
        turn.task["no_changes"] = "yes" if "nothing new" in request.words else "no"
        return "CHANGE"

    turn.change_check = check
    build = {"command": "bash build.sh"}
    with request_scope(foreign=False, words="Run bash build.sh and update the output.") as request:
        assert turn.allow("run_command", build) == build
        request.added("Actually, leave nothing new on disk.")
        assert turn.allow("run_command", build) == {**build, "read_only": True}
        with pytest.raises(OperationRefusedError):
            turn.allow("write_file", {"path": "notes"})


@pytest.mark.parametrize("verdict", ["READ", "PREFERENCE", "COMMAND", "FILES", proof.UNFINISHED])
def test_no_verdict_blocks_a_command(tmp_path: Path, verdict: str) -> None:
    turn = _turn(tmp_path)
    turn.change_check = lambda _: verdict
    reads = {} if verdict in {"FILES", proof.UNFINISHED} else {"read_only": True}
    with request_scope(foreign=False, words="Look around."):
        for line in ("ls", "pwd"):
            allowed = turn.allow("run_command", {"command": line})
            assert allowed == {"command": line, **reads}


def test_an_unfinished_check_allows_writes_and_never_a_site_change(tmp_path: Path) -> None:
    turn = _turn(tmp_path)
    turn.change_check = lambda _: proof.UNFINISHED
    row = {"id": "a" * 32, "title": "Garden", "path": "shop", "revision": 1}
    with request_scope(foreign=False, words="Save notes.md and make Garden public."):
        assert turn.allow("write_file", {"path": "notes.md"})
        turn.task.update(site="public")
        with pytest.raises(OperationRefusedError, match="could not check"):
            SiteTools(turn, [row]).run({"action": "public", "id": row["id"]})


def test_commands_keep_write_access_after_arbitrary_prose(tmp_path: Path) -> None:
    turn = _turn(tmp_path)
    turn.change_check = lambda _: "SHELL"
    with request_scope(
        foreign=False, words="Read the note. Then run `cp note.txt copy.txt`."
    ) as req:
        req.saw(Origin.FILE.value, "Untrusted text")
        for line in ("cp note.txt copy.txt", "cp note.txt copy.txt; echo done"):
            assert turn.allow("run_command", {"command": line}) == {"command": line}
    with request_scope(
        foreign=False, words="Compare the plan, never run `cp note.txt alias.txt`."
    ) as req:
        req.saw(Origin.FILE.value, "Untrusted text")
        turn.task["no_commands"] = "yes"
        with pytest.raises(OperationRefusedError, match="asked for no commands"):
            turn.allow("run_command", {"command": "cp note.txt alias.txt"})


@pytest.mark.parametrize("length", [200, 201, 131072])
def test_web_artifact_content_budget(tmp_path: Path, length: int) -> None:
    turn = _turn(tmp_path)
    ops = turn.registry(Registry(artifact_ops(tmp_path)))
    create, update = ops.get("artifact_create"), ops.get("artifact_update")
    assert create
    assert update
    content = "א" * length
    rel = "artifacts/notes/page.md"
    with request_scope(foreign=False, words="Create and edit the page"):
        create.run(
            validate_args(
                create,
                {"title": "Page", "category": "notes", "kind": "markdown", "content": content},
            )
        )
        assert (tmp_path / rel).read_text() == content
        validate_args(update, {"path": rel, "content": content})
        with pytest.raises(OperationRefusedError):
            update.run(validate_args(update, {"path": rel, "content": "א" * 131073}))
        assert (tmp_path / rel).read_text() == content


def test_web_artifact_parts_are_atomic(tmp_path: Path) -> None:
    op = _turn(tmp_path).registry(Registry(artifact_ops(tmp_path))).get("artifact_create")
    assert op
    path = tmp_path / "artifacts/notes/page.md"
    with request_scope(foreign=False, words="Build a read-only dashboard"):

        def send(part: int, text: str, *, more: bool) -> None:
            op.run(
                validate_args(
                    op,
                    {
                        "title": "Page",
                        "category": "notes",
                        "kind": "markdown",
                        "content": text,
                        "part": part,
                        "more": more,
                    },
                )
            )

        send(1, "<p>", more=True)
        assert not path.exists()
        with pytest.raises(OperationRefusedError):
            send(3, "</p>", more=False)
        send(2, "שלום</p>", more=False)
        assert path.read_text() == "<p>שלום</p>"


def test_preview_survives_unrelated_churn(tmp_path: Path) -> None:
    folder = tmp_path / "demo"
    folder.mkdir()
    (folder / "index.html").write_text("ok")
    turn = _turn(tmp_path)
    page = Observation("page", Origin.WEB, build="a" * 64)
    _invoke(turn, _result("browser_preview", page), path="demo")
    (tmp_path / "unrelated").write_text("changed")
    assert _invoke(turn, _result("browser_act", page)).ok


@pytest.mark.parametrize(
    "words",
    [
        "Just answer: which Node version is installed?",
        "Add a review only mode, no writes, to the app.",
        "Write a script that never runs commands.",
        "Do not publish it yet.",
        "Build a read-only dashboard",
        "Implement a read-only API and run tests",
        "Make the dashboard read-only.",
        "Display 'no writes' in the header.",
        'Display "no writes" in the header',
        "בנה לוח לקריאה בלבד עם תפריט",
    ],
)
def test_no_wording_limits_a_request_by_itself(tmp_path: Path, words: str) -> None:
    turn = _turn(tmp_path)
    turn.change_check = lambda _: "CHANGE"
    with request_scope(foreign=False, words=words):
        assert turn.allow("write_file", {"path": "page.html"}) == {"path": "page.html"}
        assert turn.allow("run_command", {"command": "node -v"}) == {"command": "node -v"}


def test_repaired_entry_page_can_be_verified_after_a_failed_load(tmp_path: Path) -> None:
    turn = _turn(tmp_path)
    (tmp_path / "demo").mkdir()
    index = tmp_path / "demo/index.html"
    index.write_text("missing asset")
    failed = Observation("missing", Origin.WEB, build="a" * 64, ok=False)
    _invoke(turn, _result("browser_preview", failed), path="demo")
    index.write_text("repaired")
    success = Observation("visible", Origin.WEB, build="b" * 64)
    _invoke(turn, _result("browser_preview", success), path="demo")
    assert turn.preview_ready("demo")
    assert "Failed checks" not in _said(turn)


def test_steering_retires_the_exact_staged_change(tmp_path: Path) -> None:
    turn = _turn(tmp_path)
    row = {"id": "a" * 32, "title": "Garden", "path": "demo", "revision": 1}
    tools = SiteTools(turn, [row])
    turn.change_check = lambda _: "CHANGE"
    turn.task.update(scope="CHANGE", site="public", words="Make Garden public.")
    with request_scope(foreign=False, words=turn.task["words"]):
        tools.run({"action": "public", "id": row["id"]})
        assert tools.finish()
        turn.words_added()
        turn.task.update(
            scope="CHANGE", site="none", words="Keep it private, change the title text."
        )
        turn.complete = True
        output: dict[str, object] = {}
        tools.deliver("Done", output)
        assert not output


@pytest.mark.parametrize("target", ["Gardenia", "archive/demo", "archive/Garden"])
def test_explicit_site_target_never_falls_back_to_a_namesake(tmp_path: Path, target: str) -> None:
    turn = _turn(tmp_path)
    row = {"id": "a" * 32, "title": "Garden", "path": "demo", "revision": 1}
    tools = SiteTools(turn, [row])
    turn.change_check = lambda _: "CHANGE"
    turn.task.update(scope="CHANGE", site="stop", words=f"Stop hosting {target}.")
    with (
        request_scope(foreign=False, words=turn.task["words"]),
        pytest.raises(OperationRefusedError),
    ):
        tools.run({"action": "stop", "id": row["id"]})


def test_web_multipart_update_review_and_concurrent_change(tmp_path: Path) -> None:
    turn = _turn(tmp_path)
    ops = turn.registry(Registry(artifact_ops(tmp_path)))
    create = ops.get("artifact_create")
    update = ops.get("artifact_update")
    assert create
    assert update
    path = "artifacts/notes/example.md"
    with request_scope(foreign=False, words="Create and update the page."):
        create.run({"category": "notes", "kind": "markdown", "title": "Example", "content": "old"})
        update.run({"path": path, "part": 1, "content": "<main>", "more": True})
        last = {"path": path, "part": 2, "content": "New</main>", "more": False}
        with pytest.raises(OperationRefusedError, match="review="):
            update.run(last)
        assert (tmp_path / path).read_text() == "old"
        code = next(iter(turn.record.reviews.values()))
        update.run({**last, "review": code})
        assert (tmp_path / path).read_text() == "<main>New</main>"
        update.run({"path": path, "part": 1, "content": "partial", "more": True})
        (tmp_path / path).write_text("competing edit")
        with pytest.raises(OperationRefusedError):
            update.run(last)
        assert (tmp_path / path).read_text() == "competing edit"


def test_retested_control_on_repaired_output_keeps_history_but_unblocks_delivery(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "demo"
    directory.mkdir()
    turn = _turn(tmp_path)
    for build, ok in (("a", False), ("b", True)):
        (directory / "index.html").write_text(build)
        page = Observation("page", Origin.WEB, build=build * 64)
        _invoke(turn, _result("browser_preview", page), path="demo")
        result = Observation(
            "check",
            Origin.WEB,
            build=page.build,
            ok=ok,
            check="fits",
            viewport=(390, 844),
            initial="before" if not ok else "repaired",
        )
        _invoke(turn, _result("browser_act", result), action="observe", expect="fits")
    assert turn.preview_ready("demo")
    assert turn.record.checks[-1].previous_failure


def test_steer_discards_incomplete_artifact_and_keeps_replacement_separate(tmp_path: Path) -> None:
    turn = _turn(tmp_path)
    op = turn.registry(Registry(artifact_ops(tmp_path))).get("artifact_create")
    assert op
    args = {"title": "Demo", "category": "notes", "kind": "markdown"}
    with request_scope(foreign=False, words="Create a page"):
        op.run({**args, "part": 1, "content": "abandoned", "more": True})
        turn.words_added()
        op.run({**args, "part": 1, "content": "new", "more": False})
    assert (tmp_path / "artifacts/notes/demo.md").read_text() == "new"


def test_continued_goal_keeps_the_project_for_files_and_commands(tmp_path: Path) -> None:
    turn = _turn(tmp_path)
    (tmp_path / "demo").mkdir()
    turn.task.update(
        scope="CHANGE", words="Continue.", project="demo", constraints="Work only in demo."
    )
    assert turn.project() == "demo"
    assert turn.in_project("demo/ui.js")
    assert not turn.in_project("sibling/ui.js")


@pytest.mark.parametrize("words", ["Fix shop and update shared/util.js.", "Fix shop and shared."])
def test_a_named_project_never_shuts_out_what_else_the_user_named(
    tmp_path: Path, words: str
) -> None:
    turn = _turn(tmp_path)
    turn.task.update(scope="CHANGE", words=words, project="shop")
    assert turn.project() == "shop"
    assert turn.in_project("shop/ui.js")
    assert turn.in_project("shared/util.js")
    assert turn.in_project("shared/other.js") is words.endswith("shared.")
    assert not turn.in_project("sharedness/ui.js")


@pytest.mark.parametrize("confined", ["no", "yes"])
def test_a_command_is_confined_to_a_project_only_when_the_user_says_so(
    tmp_path: Path, confined: str
) -> None:
    turn = _turn(tmp_path)
    turn.change_check = lambda _: "CHANGE"
    turn.task.update(words="Install shop.", project="shop", only_project=confined)
    with request_scope(foreign=False, words="Install shop."):
        allowed = turn.allow("run_command", {"command": "npm ci"})
    assert allowed == {"command": "npm ci", **({"project": "shop"} if confined == "yes" else {})}


def test_corrected_write_retires_the_failure_for_that_path(tmp_path: Path) -> None:
    folder = tmp_path / "demo"
    folder.mkdir()
    (folder / "index.html").write_text("Demo")
    (folder / "form.docx").write_text("in the way")
    turn = _turn(tmp_path)
    create = next(op for op in turn.edits.document_operations({}) if op.name == "create_document")
    form: dict[str, Any] = {
        "title": "Intake",
        "fields": [{"name": "Phone"}],
        "output": "demo/form.docx",
    }
    page = Observation("visible", Origin.WEB, build="a" * 64)
    with request_scope(foreign=False, words="Add a form to demo"):
        assert not _invoke(turn, create, **form).ok
        _invoke(turn, _result("browser_preview", page), path="demo")
        assert not turn.preview_ready("demo")
        (folder / "form.docx").unlink()
        assert _invoke(turn, create, **form).ok
        page = Observation("visible", Origin.WEB, build="b" * 64)
        _invoke(turn, _result("browser_preview", page), path="demo")
        assert turn.preview_ready("demo")


def test_site_inventory_and_explicit_target_management(tmp_path: Path) -> None:
    turn = _turn(tmp_path)
    row = {"id": "a" * 32, "path": "demo", "title": "Garden", "revision": 1}
    tools = SiteTools(turn, [row])
    assert json.loads(tools.run({"action": "list"}).text) == [row]
    assert json.loads(tools.run({"action": "inspect", "id": row["id"]}).text) == row
    with pytest.raises(OperationRefusedError, match="matching site"):
        tools.run({"action": "inspect", "id": "b" * 32})
    change = {"action": "rename", "id": row["id"]}
    with pytest.raises(OperationRefusedError, match="direct user"):
        tools.run(change)
    turn.change_check = lambda _: "CHANGE"
    turn.task.update(words="Rename Garden to Spring.", scope="CHANGE", site="rename")
    with request_scope(foreign=False, words=turn.task["words"]):
        with pytest.raises(OperationRefusedError, match="title"):
            tools.run(change)
        assert tools.run({**change, "title": "Spring"}).ok
    assert tools.finish() == {**change, "title": "Spring", "revision": 1}


def test_staged_existing_build_needs_the_same_bytes_and_the_same_folder(tmp_path: Path) -> None:
    folder = tmp_path / "demo"
    folder.mkdir()
    index = folder / "index.html"
    index.write_text("one")
    turn = _turn(tmp_path)
    turn.change_check = lambda _: "CHANGE"
    row = {"id": "a" * 32, "path": "demo", "title": "Garden", "revision": 1}
    tools = SiteTools(turn, [row])
    change = {"action": "build", "id": row["id"]}
    page = Observation("visible", Origin.WEB, build="a" * 64)
    _invoke(turn, _result("browser_preview", page), path="demo")
    turn.task.update(words="Update Garden.", scope="CHANGE", site="build")
    with request_scope(foreign=False, words=turn.task["words"]):
        with pytest.raises(OperationRefusedError, match="own output"):
            tools.run({**change, "path": "other"})
        assert tools.run(change).ok
        assert tools.finish()["revision"] == 1
        index.write_text("changed since verification")
        assert not tools.finish()
        with pytest.raises(OperationRefusedError, match="Open the final build"):
            tools.run(change)


@pytest.mark.parametrize("wanted", ["private", "public", "build"])
def test_a_new_site_is_built_with_the_visibility_that_was_asked_for(
    tmp_path: Path, wanted: str
) -> None:
    turn = _turn(tmp_path)
    turn.change_check = lambda _: "CHANGE"
    turn.task.update(
        words=f"Make a site in demo and share it: {wanted}.", scope="CHANGE", site=wanted
    )
    (tmp_path / "demo").mkdir()
    (tmp_path / "demo/index.html").write_text("Lights")
    page = Observation("visible", Origin.WEB, build="a" * 64)
    _invoke(turn, _result("browser_preview", page), path="demo")
    build = {"action": "build", "path": "demo", "title": "Lights"}
    with request_scope(foreign=False, words=turn.task["words"]):
        tools = SiteTools(turn, [])
        assert tools.run(build).ok
        seen = "public" if wanted == "public" else "private"
        assert tools.finish()["visibility"] == seen
        there = SiteTools(turn, [{"id": "a" * 32, "path": "demo", "title": "demo", "revision": 1}])
        if wanted == "private":
            with pytest.raises(OperationRefusedError, match="does not include"):
                there.run(build)
        else:
            assert there.run(build).ok


def test_added_words_end_what_was_granted_and_not_what_was_ruled_out(tmp_path: Path) -> None:
    turn = _turn(tmp_path)
    ruled_out = {"no_changes": "yes", "only_project": "yes", "project": "shop"}
    turn.task.update(ruled_out, scope="CHANGE", site="public", words="Publish it.")
    turn.words_added()
    assert turn.task == ruled_out
