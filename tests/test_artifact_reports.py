"""Reports and plans: the model gives their facts and text, our code writes the page (ADR 0085)."""

import json
from typing import TYPE_CHECKING, Any

import pytest
from rust_reports import SIDE, artifact_ops, both_sides

from jarvis import config, contract
from jarvis.artifacts import BUILT, NOT_BUILT, PAGE_REFUSED, UNSEEN, ArtifactOps
from jarvis.operations import (
    ArgumentError,
    OperationError,
    OperationNudgeError,
    OperationRefusedError,
    Registry,
    Result,
    inert,
    request_scope,
    validate_args,
)
from jarvis.policy import Origin
from jarvis_host.app import files_boundary
from jarvis_host.pc.files import FileOps
from jarvis_host.reports import MISSING, BuiltReports
from jarvis_host.toolprogram import ToolProgram
from jarvis_host.webchat.proof import Proof

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    type Use = Callable[..., Result]

PATH = "artifacts/research/two-databases.html"
ROOM = 5000  # characters of a result that the model gets here
REPORT: dict[str, Any] = {
    "title": "Two databases",
    "category": "research",
    "kind": "report",
    "status": "Checked today",
    "facts": [{"label": "Scope", "value": "Reads"}],
    "sections": [
        {"name": "Answer", "icon": "summary", "content": "> The first is faster."},
        {"name": "Limits", "icon": "risks", "content": "One machine."},
    ],
    "sources": [{"text": "A page", "url": "https://example.com/a"}],
}


pytestmark = pytest.mark.usefixtures("side")


@pytest.fixture(params=both_sides())
def side(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """Have Python do the operations, then Rust."""
    monkeypatch.setitem(SIDE, "now", request.param)
    return request.param


def _turn(root: Path) -> Proof:
    """Return a turn of Jarvis Web that was asked for a change."""
    files = config.FilesConfig(
        workspace=str(root), read_roots=[str(root)], write_roots=[str(root)], hidden_allow=[]
    )
    turn = Proof(
        files_boundary(config.Config(files=files)),
        root=root,
        session="20260101-000000-abcdef",
        run="a" * 32,
        words="Write a report.",
        resume=None,
        recovering=False,
    )
    turn.change_check = lambda _: "CHANGE"
    return turn


def _bound(ops: Registry | dict[str, Any]) -> Use:
    """Return what calls an operation as the agent does."""

    def use(name: str, **given: object) -> Result:
        op = ops.get(name)
        assert op
        args = validate_args(op, given)
        with request_scope(foreign=False, words="Write a report and change it."):
            result = op.run(op.prepare(args) if op.prepare else args)
        if result.delivered:
            result.delivered(inert(result.text[:ROOM]))  # as the agent or the engine cuts it
        return result

    return use


@pytest.fixture(params=["alone", "in Jarvis Web"])
def use(request: pytest.FixtureRequest, tmp_path: Path) -> Use:
    """Return the artifact operations, also behind the checks of a web turn."""
    made = artifact_ops(tmp_path)
    if request.param == "alone":
        return _bound({op.name: op for op in made})
    turn = _turn(tmp_path)
    return _bound(turn.registry(Registry(made)))


def _shown(use: Use, path: str = PATH) -> dict[str, Any]:
    result = use("artifact_list", path=path)
    assert result.origin is Origin.FILE
    fields: dict[str, Any] = json.loads(result.text)
    return fields


@pytest.mark.parametrize("kind", sorted(BUILT))
def test_a_report_is_saved_as_a_page_and_shown_as_its_fields(
    use: Use, tmp_path: Path, kind: str
) -> None:
    use("artifact_create", **{**REPORT, "kind": kind})
    assert (tmp_path / PATH).read_text().startswith("<!doctype html>")
    shown = _shown(use)
    given = {name: value for name, value in REPORT.items() if name != "category"}
    assert {name: shown[name] for name in given} == {**given, "kind": kind}


def test_a_change_keeps_what_it_does_not_name(use: Use) -> None:
    use("artifact_create", **REPORT)
    use(
        "artifact_update",
        path=PATH,
        status="Checked again",
        sections=[
            {"name": "Limits", "content": ""},
            {"name": "Next", "icon": "steps", "content": "Measure writes."},
        ],
    )
    shown = _shown(use)
    assert shown["status"] == "Checked again"
    assert [section["name"] for section in shown["sections"]] == ["Answer", "Next"]
    assert (shown["title"], shown["facts"]) == (REPORT["title"], REPORT["facts"])
    use("artifact_update", path=PATH, title="Three databases")  # what it wrote, it has seen
    assert _shown(use)["title"] == "Three databases"


def test_a_report_is_changed_only_as_it_was_shown(tmp_path: Path) -> None:
    def again() -> Use:  # a later turn, which has seen nothing
        return _bound({op.name: op for op in artifact_ops(tmp_path)})

    again()("artifact_create", **REPORT)
    use = again()
    with pytest.raises(OperationRefusedError) as refused:
        use("artifact_update", path=PATH, status="x")
    assert str(refused.value) == UNSEEN  # and nothing of the file, whose words are not Jarvis's
    _shown(use)
    again()("artifact_create", **{**REPORT, "status": "Another chat's", "overwrite": True})
    with pytest.raises(OperationRefusedError, match="Not changed"):
        use("artifact_update", path=PATH, status="x")
    assert _shown(use)["status"] == "Another chat's"
    use("artifact_update", path=PATH, status="x")


def _long(use: Use) -> list[dict[str, str]]:
    names = ("One", "Two", "Three")
    sections = [
        {"name": name, "icon": "findings", "content": (f"Words of {name}. " * 400).strip()}
        for name in names
    ]
    use("artifact_create", **{**REPORT, "sections": sections})
    return sections


@pytest.mark.parametrize("web", [False, True])
def test_a_long_report_is_changed_only_where_the_model_had_all_of_it(
    tmp_path: Path, *, web: bool
) -> None:
    def again() -> Use:  # a later turn, which has seen nothing
        ops = Registry(artifact_ops(tmp_path, ROOM))
        return _bound(_turn(tmp_path).registry(ops) if web else ops)

    sections = _long(again())
    use = again()
    listed = use("artifact_list", path=PATH)
    frame = json.loads(listed.text)
    assert "Words of" not in listed.text
    assert "section and part" in listed.note
    assert [one["name"] for one in frame["sections"]] == ["One", "Two", "Three"]
    assert frame["facts"] == REPORT["facts"]
    use("artifact_update", path=PATH, status="x")  # that it was shown
    change = [{"name": "Two", "content": "Short."}]
    for part in (1, 2):
        with pytest.raises(OperationNudgeError, match="the whole section"):
            use("artifact_update", path=PATH, sections=change)
        shown = use("artifact_list", path=PATH, section="Two", part=part)
        assert shown.text == sections[1]["content"][4800 * (part - 1) : 4800 * part]
        assert shown.note == f"Part {part} of 2."
    with pytest.raises(OperationNudgeError):
        use("artifact_update", path=PATH, sections=[*change, {"name": "Three", "content": ""}])
    use("artifact_update", path=PATH, sections=change)
    use("artifact_update", path=PATH, sections=[{"name": "Two", "content": "Shorter."}])
    for wrong in ({"section": "Four"}, {"section": "One", "part": 9}):
        with pytest.raises(OperationError):
            use("artifact_list", path=PATH, **wrong)


@pytest.mark.parametrize("name", ["Two", "Two\x01", "Two\x7f", "\x02Two", "T\x1fwo", " Two "])
@pytest.mark.parametrize("web", [False, True])
def test_a_section_that_was_not_shown_is_not_lost_by_any_spelling(
    tmp_path: Path, name: str, *, web: bool
) -> None:
    def again() -> Use:
        ops = Registry(artifact_ops(tmp_path, ROOM))
        return _bound(_turn(tmp_path).registry(ops) if web else ops)

    sections = _long(again())
    use = again()
    use("artifact_list", path=PATH)
    before = (tmp_path / PATH).read_text()
    for content in ("Short.", ""):
        with pytest.raises(OperationNudgeError, match="the whole section"):
            use("artifact_update", path=PATH, sections=[{"name": name, "content": content}])
    assert (tmp_path / PATH).read_text() == before
    for part in (1, 2):
        use("artifact_list", path=PATH, section="Two", part=part)
    use("artifact_update", path=PATH, sections=[{"name": name, "content": "Short."}])
    assert use("artifact_list", path=PATH, section="Two").text == "Short."
    assert use("artifact_list", path=PATH, section="One").text == sections[0]["content"][:4800]


def test_what_was_cut_off_on_its_way_was_not_shown(tmp_path: Path) -> None:
    ops = {op.name: op for op in artifact_ops(tmp_path)}
    use = _bound({op.name: op for op in artifact_ops(tmp_path)})
    use("artifact_create", **REPORT)
    with request_scope(foreign=False, words="x"):
        shown = ops["artifact_list"].run({"path": PATH})
    assert shown.delivered
    late = _bound(ops)
    for body in (inert(shown.text)[:-1], "", inert(shown.text)[1:]):
        assert not shown.delivered(body)
        with pytest.raises(OperationNudgeError):
            late("artifact_update", path=PATH, status="x")
    assert shown.delivered(inert(shown.text))
    late("artifact_update", path=PATH, status="x")


def test_a_long_artifact_is_deleted_once_the_model_had_all_of_it(tmp_path: Path) -> None:
    _long(_bound(Registry(artifact_ops(tmp_path))))
    note = "artifacts/notes/long.md"
    (tmp_path / note).parent.mkdir(parents=True)
    (tmp_path / note).write_text("A line.\n" * 1000)
    use = _bound(_turn(tmp_path).registry(Registry(artifact_ops(tmp_path, ROOM))))
    parts = [{"section": name, "part": part} for name in ("One", "Two", "Three") for part in (1, 2)]
    for path, shown in ((PATH, [{}, *parts]), (note, [{"part": 1}, {"part": 2}])):
        for one in shown:
            with pytest.raises(OperationRefusedError):
                use("artifact_delete", path=path)
            use("artifact_list", path=path, **one)
        use("artifact_delete", path=path)
        assert not (tmp_path / path).exists()


def test_a_page_that_changed_while_its_change_was_made_stays(tmp_path: Path) -> None:
    turn = _turn(tmp_path)
    ops = artifact_ops(tmp_path)
    alone = {op.name: op for op in ops}
    guarded = turn.registry(Registry(ops))
    _bound(alone)("artifact_create", **REPORT)
    page = tmp_path / PATH
    for op in (alone["artifact_update"], guarded.get("artifact_update")):
        assert op
        assert op.prepare
        _bound(alone)("artifact_list", path=PATH)
        args = op.prepare({"path": PATH, "status": "x"})
        page.write_text("edited by hand")
        with request_scope(foreign=False, words="x"), pytest.raises(OperationError, match="meanwh"):
            op.run(args)
        assert page.read_text() == "edited by hand"
        _bound(alone)("artifact_create", **REPORT, overwrite=True)


def test_a_page_that_is_no_report_can_be_kept_but_not_changed(use: Use, tmp_path: Path) -> None:
    page = tmp_path / "artifacts/html/old.html"
    page.parent.mkdir(parents=True)
    page.write_text("<p>Made before</p>")
    path = "artifacts/html/old.html"
    # A report is HTML there, and other HTML is not: the model would try to change it as one.
    assert use("artifact_list").text == f"- {path} (code, 18 bytes)"
    shown = use("artifact_list", path=path)
    assert (shown.text, shown.origin) == ("<p>Made before</p>", Origin.FILE)
    for call in (
        {"name": "artifact_update", "content": "<p>New</p>"},
        {"name": "artifact_update", "title": "New"},
    ):
        with pytest.raises(OperationError) as refused:
            use(**call, path=path)
        assert str(refused.value) == NOT_BUILT
    assert page.read_text() == "<p>Made before</p>"


@pytest.mark.parametrize(
    "change",
    [
        {"content": "<script>1</script>"},
        {"sections": []},
        {"kind": "markdown"},
        {"kind": "markdown", "content": "x"},
        {"kind": "code", "content": "x"},
    ],
)
def test_what_belongs_to_another_kind_is_refused(
    use: Use, tmp_path: Path, change: dict[str, Any]
) -> None:
    with pytest.raises(OperationError):
        use("artifact_create", **{**REPORT, **change})
    assert not list(tmp_path.rglob("*.*"))


def test_no_other_page_can_be_made(use: Use) -> None:
    for change in ({"kind": "html", "content": "<p>x</p>"}, {"category": "html"}):
        with pytest.raises(ArgumentError):
            use("artifact_create", **{**REPORT, **change})


def test_everything_the_program_takes_reaches_it(use: Use) -> None:
    most = contract.LIMITS["report"]
    long = "x" * most["source_characters"]
    section = {"icon": "findings", "content": "x"}
    fact = {"label": "Scope", "value": "x" * most["fact_characters"]}
    use(
        "artifact_create",
        **{
            **REPORT,
            "facts": [fact] * most["facts"],
            "sections": [{**section, "name": f"Part {n}"} for n in range(most["sections"])],
            "sources": [{"text": long}] * most["sources"],
        },
    )
    shown = _shown(use)
    assert len(shown["sections"]) == most["sections"]
    assert [len(source["text"]) for source in shown["sources"]] == [len(long)] * most["sources"]


def test_the_largest_report_in_hebrew_is_changed_whole(use: Use) -> None:
    # Each letter is two bytes, and six characters on the line to the program.
    share = contract.LIMITS["report"]["all_bytes"] // 2 // 4 - 200
    parts = [
        {"name": f"חלק {n}", "icon": "findings", "content": "שלום " * (share // 5)}
        for n in range(4)
    ]
    use("artifact_create", **{**REPORT, "sections": parts})
    changed = [{**part, "content": part["content"].replace("שלום", "עולם")} for part in parts]
    use("artifact_update", path=PATH, sections=changed)
    sections = _shown(use)["sections"]
    assert [section["content"].split()[0] for section in sections] == ["עולם"] * 4


def test_a_report_that_is_too_long_is_told_so(use: Use) -> None:
    use("artifact_create", **REPORT)
    parts = [{"name": f"Part {n}", "icon": "findings", "content": "ש" * 40_000} for n in range(24)]
    for name, given in (
        ("artifact_create", {**REPORT, "title": "Long", "sections": parts}),
        ("artifact_update", {"path": PATH, "sections": parts}),
    ):
        with pytest.raises(OperationError, match="longer than"):
            use(name, **given)
    assert [section["name"] for section in _shown(use)["sections"]] == ["Answer", "Limits"]


def test_a_report_comes_whole(tmp_path: Path) -> None:
    use = _bound(_turn(tmp_path).registry(Registry(artifact_ops(tmp_path))))
    with pytest.raises(OperationError, match="whole"):
        use("artifact_create", **REPORT, part=1, more=True)
    assert not list(tmp_path.rglob("*.html"))


@pytest.mark.parametrize(
    "path",
    ["artifacts/html/x.html", "./artifacts/plans/x.HTM"],
)
def test_a_file_tool_writes_no_page_among_the_artifacts(tmp_path: Path, path: str) -> None:
    turn = _turn(tmp_path)
    (tmp_path / "demo").mkdir()
    use = _bound(turn.registry(Registry(FileOps(turn.edits.boundary, max_chars=1600).operations())))
    with pytest.raises(OperationRefusedError) as refused:
        use("write_file", path=path, content="<p>x</p>")
    assert str(refused.value) == PAGE_REFUSED
    use("write_file", path="demo/index.html", content="<p>x</p>")
    assert [file.name for file in tmp_path.rglob("*.*") if file.is_file()] == ["index.html"]


def test_a_report_edited_by_hand_is_shown_as_its_text(use: Use, tmp_path: Path) -> None:
    use("artifact_create", **REPORT)
    page = tmp_path / PATH
    assert "(html, " in use("artifact_list").text
    edited = page.read_text(encoding="utf-8").replace(
        "<!doctype html>", "<!doctype html><!-- x -->"
    )
    page.write_text(edited, encoding="utf-8")
    assert "(code, " in use("artifact_list").text
    assert use("artifact_list", path=PATH, part=1).text in edited


def test_without_the_program_there_is_no_page_and_the_model_is_told_so(tmp_path: Path) -> None:
    missing = BuiltReports(lambda: ToolProgram(tmp_path / "none"))
    use = _bound({op.name: op for op in ArtifactOps.operations_for(tmp_path, missing)})
    with pytest.raises(OperationError) as failed:
        use("artifact_create", **REPORT)
    assert str(failed.value) == MISSING
    assert not list(tmp_path.rglob("*.html"))
    use("artifact_create", title="Notes", category="notes", kind="markdown", content="# Notes")
    assert (tmp_path / "artifacts/notes/notes.md").read_text() == "# Notes"


def test_the_shared_list_names_what_can_be_made() -> None:
    choices = contract.CHOICES
    assert set(choices["artifact_made"]) == BUILT | (set(choices["artifact_kind"]) - {"html"})
