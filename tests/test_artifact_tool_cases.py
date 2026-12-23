"""The artifact tools as `contracts/cases/artifact_tools.json` has them.

`host-rs/tools-artifacts/tests/cases.rs` holds the program to the same cases.
"""

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from rust_reports import PROGRAM, SIDE, artifact_ops, both_sides

from jarvis.operations import OperationError, OperationRefusedError, inert, request_scope

if TYPE_CHECKING:
    from jarvis.operations import Operation

_FILE = Path("contracts/cases/artifact_tools.json")
CASES: list[dict[str, Any]] = json.loads(_FILE.read_text(encoding="utf-8"))
pytestmark = pytest.mark.skipif(not PROGRAM, reason="only the program writes the pages of these")


def _lay(root: Path, tree: list[list[str]]) -> None:
    for kind, name, *more in tree:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        match kind:
            case "file":
                path.write_text(more[0] * int(more[1]) if len(more) > 1 else more[0])
            case "bytes":
                path.write_bytes(bytes.fromhex(more[0]))
            case "folder":
                path.mkdir()
            case "link":
                path.symlink_to(more[0])
            case _:
                path.hardlink_to(root / more[0])


def _done(ops: dict[str, Operation], step: dict[str, Any]) -> dict[str, Any]:
    op, args = ops[step["tool"]], step["args"]
    try:
        with request_scope(foreign=False, words="x"):
            result = op.run(op.prepare(args) if op.prepare else args)
    except OperationRefusedError as exc:
        return {"fails": str(exc), "again": exc.category == "incomplete"}
    except OperationError as exc:
        return {"fails": str(exc)}
    if result.delivered and not step.get("lost"):
        result.delivered(inert(result.text))
    return {"text": result.text, **({"note": result.note} if result.note else {})}


@pytest.mark.parametrize("side", both_sides())
@pytest.mark.parametrize("case", CASES, ids=[case["about"] for case in CASES])
def test_the_tools_answer_as_the_cases_say(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: dict[str, Any], side: str
) -> None:
    monkeypatch.setitem(SIDE, "now", side)
    root = tmp_path / "workspace"
    root.mkdir()
    _lay(root, case.get("before", []))

    def anew() -> dict[str, Operation]:
        return {op.name: op for op in artifact_ops(root, case.get("room", 5000))}

    ops = anew()
    for step in case["steps"]:
        if "again" in step:  # another chat, which has seen nothing
            ops = anew()
            continue
        said = json.dumps(_done(ops, step), ensure_ascii=False)
        if (page := root / case.get("page", "none")).is_file():  # how long ours is may change
            said = said.replace(f"{page.stat().st_size:,} bytes", "{size} bytes")
        assert json.loads(said) == step["says"], step["args"]
    for name, text in case.get("after", {}).items():
        path = root / name
        assert (path.read_text() if path.exists() else None) == text, name
