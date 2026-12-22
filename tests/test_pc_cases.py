"""What Python judges of commands and paths, from the cases the Rust program is held to as well
(`contracts/cases/serious.json` and `pc_files.json`, `host-rs/tools-pc/tests/cases.rs`)."""

import fnmatch
import json
import operator
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import pytest

from jarvis_host.pc.boundary import Boundary, FileBoundaryError, FileRefusalError
from jarvis_host.pc.serious import serious_command

if TYPE_CHECKING:
    from collections.abc import Callable

FOLDER: Final = Path(__file__).parent.parent / "contracts" / "cases"
COMMANDS: Final[dict[str, str]] = json.loads((FOLDER / "serious.json").read_text("utf-8"))[
    "commands"
]
FILES: Final[dict[str, Any]] = json.loads((FOLDER / "pc_files.json").read_text("utf-8"))


def test_commands_are_judged_as_the_cases_say() -> None:
    assert {command: serious_command(command) for command in COMMANDS} == COMMANDS


def test_names_match_as_the_cases_say() -> None:
    for text, folded in FILES["folded"]:
        assert text.casefold() == folded
    for pattern, name, matches in FILES["names"]:
        assert fnmatch.fnmatchcase(name, pattern) is matches, (pattern, name)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """The folders and links that the cases are about."""
    for kind, path, *leads in FILES["tree"]:
        place = tmp_path / path
        place.parent.mkdir(parents=True, exist_ok=True)
        if kind == "folder":
            place.mkdir(exist_ok=True)
        elif kind == "file":
            place.write_text("x\n", encoding="utf-8")
        else:
            place.symlink_to(leads[0].replace("<root>", str(tmp_path)))
    return tmp_path


def _asked(root: Path, ask: Callable[..., Path], path: str, **how: bool) -> dict[str, str]:
    try:
        return {"path": str(ask(path, **how)).replace(str(root), "<root>")}
    except FileRefusalError as exc:
        kind = "refused" if isinstance(exc, FileBoundaryError) else "failed"
        said = {"kind": kind, "text": str(exc).replace(str(root), "<root>")}
        return {**said, "note": exc.note} if exc.note else said


@pytest.mark.parametrize("case", FILES["boundaries"], ids=operator.itemgetter("about"))
def test_paths_are_judged_as_the_cases_say(root: Path, case: dict[str, Any]) -> None:
    given = json.loads(json.dumps(case["boundary"]).replace("<root>", str(root)))
    workspace = Path(given["workspace"]) if given["workspace"] else None
    boundary = Boundary(
        Path(given["home"]),
        tuple(map(Path, given["read_roots"])),
        tuple(map(Path, given["write_roots"])),
        tuple(given["deny"]),
        tuple(given["deny_paths"]),
        tuple(map(Path, given["protected"])),
        tuple(given["hidden_allow"]),
        workspace,
        workspace,
        opens_every_name=given["opens_every_name"],
    )
    for ask in case["asks"]:
        path = ask["path"].replace("<root>", str(root))
        assert _asked(root, boundary.readable, path) == ask["read"], path
        assert _asked(root, boundary.readable, path, folder=True) == ask["list"], path
        assert _asked(root, boundary.writable, path) == ask["write"], path
    for path, unserved in case["unserved"]:
        assert boundary.unserved(Path(path.replace("<root>", str(root)))) is unserved, path
