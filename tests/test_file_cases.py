"""The searches and listings in `contracts/cases/files.json`, which the engine answers as well."""

import json
import re
from operator import itemgetter
from pathlib import Path
from typing import Any

import pytest
from worked_files import FileOps, kept_program

from jarvis_host.pc.boundary import Boundary
from jarvis_host.pc.files import FileRefusalError

__all__ = ["kept_program"]  # it works beside every test here

CASES = json.loads(Path("contracts/cases/files.json").read_text(encoding="utf-8"))
# What the cases call the arguments, and what the Python tools do.
WORDS = {"text": "pattern", "any_case": "case_insensitive"}
_HIT = re.compile(r"(?P<path>.+?)(?P<mark>[:-])(?P<line>\d+)(?P=mark) (?P<text>.*)")


def _found(rows: list[str], args: dict[str, Any]) -> dict[str, Any]:
    """Return the rows of a search as the cases have them."""
    if args.get("mode") == "count":
        return {"counts": {path: int(n) for path, _, n in (r.rpartition(": ") for r in rows)}}
    if args.get("mode") == "files" or "text" not in args:
        return {"files": sorted(rows)}
    said: dict[str, Any] = {"lines": [], "around": []}
    for row in rows:
        if hit := _HIT.fullmatch(row):
            kind = "lines" if hit["mark"] == ":" else "around"
            said[kind].append([hit["path"], int(hit["line"]), hit["text"].strip()])
    return {kind: sorted(rows) for kind, rows in said.items() if rows or kind == "lines"}


def _names(rows: list[str], folder: str) -> dict[str, Any]:
    """Return the rows of a listing as the cases have them: paths, a folder's with a slash."""
    below = f"{folder}/" if folder != "." else ""
    return {"names": [f"{below}{row[2:].split('  ')[0]}" for row in rows if row.startswith("- ")]}


def _ordered(found: dict[str, Any]) -> dict[str, Any]:
    return {kind: sorted(v) if isinstance(v, list) else v for kind, v in found.items()}


@pytest.fixture(name="ops")
def _ops(tmp_path: Path) -> FileOps:
    root = tmp_path / "work"
    for name, text in CASES["files"].items():
        file = root / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8")
    boundary = Boundary(tmp_path / "home", (root,), (root,), opens_every_name=True)
    return FileOps(boundary, max_chars=20_000)


@pytest.mark.parametrize("case", CASES["cases"], ids=itemgetter("about"))
def test_files_are_searched_and_listed_as_agreed(
    ops: FileOps, tmp_path: Path, case: dict[str, Any]
) -> None:
    root, folder = tmp_path / "work", case["args"].get("path", ".")
    asked = {WORDS.get(key, key): value for key, value in case["args"].items()}
    asked["path"] = str(root / folder)
    searches = case["tool"] == "search"
    if case["expect"] == {"refused": True}:
        with pytest.raises(FileRefusalError):
            ops.search_files(asked)
        return
    result = ops.search_files(asked) if searches else ops.list_dir({**asked, "hidden": True})
    _, *rows = result.text.replace(f"{root}/", "").splitlines()
    found = _found(rows, case["args"]) if searches else _names(rows, folder)
    assert _ordered(found) == _ordered(case["expect"])
