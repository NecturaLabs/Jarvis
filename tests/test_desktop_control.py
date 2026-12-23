"""What Python does to the volume, the media players and the power, from the cases the Rust program
is held to as well (`contracts/cases/desktop.json`, `host-rs/tools-desktop/tests/control.rs`)."""

import json
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import pytest

from jarvis.operations import (
    OperationError,
    OperationRefusedError,
    UncertainOutcomeError,
    request_scope,
)
from jarvis.policy import Origin
from jarvis_host.pc import power, soundcontrol
from jarvis_host.pc.media import MediaOps
from jarvis_host.pc.power import PowerOps
from jarvis_host.pc.volume import VolumeOps

if TYPE_CHECKING:
    from collections.abc import Callable

FILE: Final = Path(__file__).parent.parent / "contracts" / "cases" / "desktop.json"
CASES: Final[list[dict[str, Any]]] = json.loads(FILE.read_text("utf-8"))["controls"]


def _failed(error: OperationError | UncertainOutcomeError) -> dict[str, object]:
    if isinstance(error, UncertainOutcomeError):
        said = {"kind": "uncertain", "text": str(error), "note": "", "outside": False}
        return {"failed": said}
    kind = "refused" if isinstance(error, OperationRefusedError) else "operation"
    text, _, why = str(error).partition(", and this request ")  # which only Python says
    if why:
        text += ". Tell the owner they can ask for it themselves."
    outside = error.origin is Origin.PROCESS
    return {"failed": {"kind": kind, "text": text, "note": error.note, "outside": outside}}


def _tried(run: Callable[[], dict[str, object]]) -> dict[str, object]:
    try:
        return {"done": run()}
    except (OperationError, UncertainOutcomeError) as error:
        return _failed(error)


@pytest.mark.parametrize("case", CASES)
def test_volume_players_and_power_are_changed_as_the_cases_say(
    case: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[list[str]] = []
    answers = list(case["answers"])

    def run(argv: list[str], **_how: object) -> subprocess.CompletedProcess[str]:
        ran.append([part.removeprefix("/usr/bin/") for part in argv])
        status, output, errors = answers.pop(0) if len(answers) > 1 else answers[0]
        return subprocess.CompletedProcess(argv, status, output, errors)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(Path, "is_file", lambda path: case["uwsm"] and str(path) == power.UWSM)
    ops = {
        "pc_volume": VolumeOps(soundcontrol.wpctl),
        "pc_media": MediaOps(soundcontrol.playerctl),
        "pc_power": PowerOps(),
    }[case["tool"]]
    (op,) = ops.operations()
    args: dict[str, Any] = case["args"]
    bound = dict(args)

    def look() -> dict[str, object]:
        assert op.prepare is not None
        bound.update(op.prepare(args))
        return {name: value for name, value in bound.items() if name not in args}

    def act() -> dict[str, object]:
        result = op.run(bound)
        said = {name: getattr(result, name) for name in ("text", "spoken", "ok", "acted")}
        return {**said, "outside": result.origin is Origin.PROCESS}

    who = {name: case["caller"][name] for name in ("foreign", "scheduled", "noted")}
    with request_scope(**who):
        assert _tried(look) == case["checked"]
        if case["done"] is not None:
            assert _tried(act) == case["done"]
    assert ran == case["ran"]
