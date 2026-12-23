"""Jarvis workspace artifact operations: create, update, list, delete and safety checks."""

import json
from pathlib import Path

import pytest
from rust_reports import SIDE, artifact_ops, both_sides

from jarvis.artifacts import (
    MAX_ARTIFACT_BYTES,
    artifact_extension,
    artifact_kind,
    slugify,
    validate_artifact_path,
)
from jarvis.operations import ArgumentError, OperationError, validate_args
from jarvis.policy import Verdict, decide

CASES = json.loads((Path(__file__).parent.parent / "contracts/cases/artifacts.json").read_text())


pytestmark = pytest.mark.usefixtures("side")


@pytest.fixture(params=both_sides())
def side(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """Have Python do the operations, then Rust."""
    monkeypatch.setitem(SIDE, "now", request.param)
    return request.param


def test_slugify_and_extension_helpers() -> None:
    assert slugify("Q4 Migration Plan!") == "q4-migration-plan"
    assert slugify("   ???   ") == "untitled"
    assert artifact_extension("markdown") == ".md"
    assert artifact_extension("html") == ".html"
    assert artifact_extension("report") == artifact_extension("plan") == ".html"
    assert artifact_extension("code", "python") == ".py"
    assert artifact_extension("code", "unknown") == ".txt"
    assert artifact_kind("artifacts/research/report.md") == "markdown"
    assert artifact_kind("artifacts/html/demo.html") == "html"
    assert artifact_kind("artifacts/code/script.py") == "code"


@pytest.mark.parametrize(("title", "slug"), CASES["slugs"])
def test_a_title_becomes_the_same_name_as_in_the_client(title: str, slug: str) -> None:
    assert slugify(title) == slug


def test_kinds_and_paths_are_the_same_as_in_the_client() -> None:
    for kind, language, extension in CASES["extensions"]:
        assert artifact_extension(kind, language) == f".{extension}", (kind, language)
    for path, kind in CASES["kinds"]:
        assert artifact_kind(path) == kind, path
    for path in CASES["paths"]:
        assert validate_artifact_path(path) == tuple(path.split("/")[1:])
    for path in CASES["no_paths"]:
        with pytest.raises(ValueError, match="artifact"):
            validate_artifact_path(path)


def test_artifact_crud_lifecycle_and_sorting(tmp_path: Path) -> None:
    ops = {op.name: op for op in artifact_ops(tmp_path)}

    # Create research and code artifacts
    created = ops["artifact_create"].run(
        {
            "title": "Database Comparison",
            "category": "research",
            "kind": "markdown",
            "content": "# DBs\nSQLite vs DuckDB",
        }
    )
    assert "artifacts/research/database-comparison.md" in created.text
    assert (tmp_path / "artifacts/research/database-comparison.md").read_text(
        encoding="utf-8"
    ) == "# DBs\nSQLite vs DuckDB"

    code_res = ops["artifact_create"].run(
        {
            "title": "Parser Helper",
            "category": "code",
            "kind": "code",
            "language": "python",
            "content": "def parse() -> int:\n    return 1\n",
        }
    )
    assert "artifacts/code/parser-helper.py" in code_res.text

    # Duplicate refuses unless overwrite=True
    with pytest.raises(OperationError, match="already exists"):
        ops["artifact_create"].run(
            {
                "title": "Database Comparison",
                "category": "research",
                "kind": "markdown",
                "content": "dup",
            }
        )
    ops["artifact_create"].run(
        {
            "title": "Database Comparison",
            "category": "research",
            "kind": "markdown",
            "content": "# Updated via overwrite",
            "overwrite": True,
        }
    )

    # Update replaces existing artifact
    updated = ops["artifact_update"].run(
        {
            "path": "artifacts/research/database-comparison.md",
            "content": "# Final Report",
        }
    )
    assert "Updated artifact artifacts/research/database-comparison.md" in updated.text
    assert (tmp_path / "artifacts/research/database-comparison.md").read_text(
        encoding="utf-8"
    ) == "# Final Report"

    # List all and filtered by category
    listed = ops["artifact_list"].run({})
    assert "artifacts/research/database-comparison.md" in listed.text
    assert "artifacts/code/parser-helper.py" in listed.text
    only_code = ops["artifact_list"].run({"category": "code"})
    assert "artifacts/code/parser-helper.py" in only_code.text
    assert "database-comparison.md" not in only_code.text

    # Delete removes file
    deleted = ops["artifact_delete"].run({"path": "artifacts/code/parser-helper.py"})
    assert "Deleted artifact artifacts/code/parser-helper.py" in deleted.text
    assert not (tmp_path / "artifacts/code/parser-helper.py").exists()
    assert "No saved artifacts" in ops["artifact_list"].run({"category": "code"}).text


def test_artifact_validation_limits_and_symlink_refusal(tmp_path: Path) -> None:
    ops = {op.name: op for op in artifact_ops(tmp_path)}

    # Argument validation rejects bad category, extra keys, and non-artifact paths
    with pytest.raises(ArgumentError):
        validate_args(
            ops["artifact_create"],
            {"title": "x", "category": "bad", "kind": "markdown", "content": "hi"},
        )
    with pytest.raises(ArgumentError):
        validate_args(
            ops["artifact_create"],
            {"title": "x", "category": "plans", "kind": "markdown", "content": "hi", "extra": 1},
        )
    with pytest.raises(ArgumentError):
        validate_args(ops["artifact_delete"], {"path": "../secret.txt"})

    # Null bytes and oversized content refused
    with pytest.raises(OperationError, match="null bytes"):
        ops["artifact_create"].run(
            {"title": "bad", "category": "notes", "kind": "markdown", "content": "a\x00b"}
        )
    with pytest.raises(OperationError, match="size limit"):
        ops["artifact_create"].run(
            {
                "title": "huge",
                "category": "notes",
                "kind": "markdown",
                "content": "x" * (MAX_ARTIFACT_BYTES + 1),
            }
        )

    # Symlinks inside artifacts/ are never followed or overwritten
    outside = tmp_path / "secret.txt"
    outside.write_text("keep", encoding="utf-8")
    folder = tmp_path / "artifacts" / "notes"
    folder.mkdir(parents=True)
    (folder / "evil.md").symlink_to(outside)
    with pytest.raises(OperationError, match="symbolic link"):
        ops["artifact_create"].run(
            {
                "title": "evil",
                "category": "notes",
                "kind": "markdown",
                "content": "pwn",
                "overwrite": True,
            }
        )
    with pytest.raises(OperationError, match="not found"):
        ops["artifact_update"].run({"path": "artifacts/notes/evil.md", "content": "pwn"})
    with pytest.raises(OperationError, match="not found"):
        ops["artifact_delete"].run({"path": "artifacts/notes/evil.md"})
    assert outside.read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize(
    ("name", "to"),
    [
        ("artifact_create", {"title": "Tides", "category": "plans", "kind": "markdown"}),
        ("artifact_update", {"path": "artifacts/plans/tides.md"}),
    ],
)
def test_a_text_may_be_as_long_as_a_file(name: str, to: dict[str, object], tmp_path: Path) -> None:
    ops = {op.name: op for op in artifact_ops(tmp_path)}
    longest = "a" * MAX_ARTIFACT_BYTES

    assert validate_args(ops[name], {**to, "content": longest})["content"] == longest
    with pytest.raises(ArgumentError, match="content is too long"):
        validate_args(ops[name], {**to, "content": longest + "a"})


def test_artifact_policy_deny_refuses_call(tmp_path: Path) -> None:
    ops = {op.name: op for op in artifact_ops(tmp_path)}
    verdict = decide(ops["artifact_delete"], "artifact_delete", {"artifact_delete": "deny"})
    assert verdict.verdict is Verdict.DENY


def test_artifact_names_cannot_add_lines_to_the_listing(tmp_path: Path) -> None:
    folder = tmp_path / "artifacts" / "notes"
    folder.mkdir(parents=True)
    (folder / "ok.md").write_text("ok")
    (folder / "extra\nforged.md").write_text("hidden")
    ops = {op.name: op for op in artifact_ops(tmp_path)}
    assert ops["artifact_list"].run({}).text == "- artifacts/notes/ok.md (markdown, 2 bytes)"
