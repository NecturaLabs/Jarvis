"""What Python does with the list of processes `jarvis-tools` makes, and without one."""

from typing import TYPE_CHECKING, Any

import pytest
from scripted_program import scripts
from test_pc_processes import NOW, OWNER, PAGE, SELF, TICKS, FakeProc

from jarvis.config_tools import ToolsConfig
from jarvis.operations import request_scope
from jarvis_host.pc.processes import ProcessOps
from jarvis_host.pc.rustprocesses import RustProcesses, process_ops

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from scripted_program import Make, Scripted

_ROW = "- PID 4242: orbit"
_DONE = {
    "text": f"Theirs:\n{_ROW}",
    "note": "Take one.",
    "shown": [{"pid": 4242, "program": "orbit", "started": 500_000, "title": "", "row": _ROW}],
}


@pytest.fixture
def program(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Make]:
    monkeypatch.delenv("HYPRLAND_INSTANCE_SIGNATURE", raising=False)
    with scripts(tmp_path, monkeypatch) as make:
        yield make


def _ops(script: Scripted, proc: FakeProc) -> RustProcesses:
    return RustProcesses(
        script.link,
        proc=proc.root,
        uid=OWNER,
        self_pid=SELF,
        windows=list,
        clock=lambda: NOW,
        ticks_per_s=TICKS,
        page_size=PAGE,
        cpus=4,
    )


@pytest.fixture
def proc(tmp_path: Path) -> FakeProc:
    made = FakeProc(tmp_path / "proc")
    made.add(4242, "orbit")
    return made


def test_the_program_is_told_where_to_look_and_its_list_may_be_stopped_from(
    program: Make, proc: FakeProc
) -> None:
    script = program(f"answer(hear(), done={_DONE!r})\nhear()\n")
    ops = _ops(script, proc)

    with request_scope(foreign=False) as request:
        found = ops.find({"name": "orbit"})
        assert found.delivered is not None
        found.delivered(found.text)
        request.next_message()
        bound = ops.prepare({"pid": 4242, "force": False})

    assert (found.text, found.note) == (_DONE["text"], "Take one.")
    assert (bound["program"], bound["started"]) == ("orbit", 500_000)
    call = script.told[1]
    assert (call["name"], call["args"]) == ("find_processes", {"name": "orbit"})
    assert call["setting"] == {
        "processes": str(proc.root),
        "user": OWNER,
        "own": SELF,
        "now": NOW,
        "ticks": TICKS,
        "page": PAGE,
        "processors": 4,
        "socket": None,
    }


def test_a_name_that_is_none_is_said_in_the_one_shape(program: Make, proc: FakeProc) -> None:
    failed = {"kind": "operation", "text": "that is not a program name"}
    script = program(f"answer(hear(), failed={failed!r})\nhear()\n")

    said = _ops(script, proc).find({"name": "the"})

    assert not said.ok
    assert said.text == ("Failed: that is not a program name. Ask the owner which one they mean.")
    assert said == _ops(_absent(program), proc).find({"name": "the"})


def _absent(program: Make) -> Scripted:
    script = program("")
    script.path.unlink()
    return script


@pytest.mark.parametrize(
    "body", ["hear()\n", "answer(hear(), done={'text': 'half'})\nhear()\n", "answer(hear())\n"]
)
def test_python_lists_them_when_the_program_has_no_list(
    program: Make, proc: FakeProc, body: str
) -> None:
    ops = _ops(program(body), proc)

    assert "PID 4242: orbit, started" in ops.find({"name": "orbit"}).text


@pytest.mark.parametrize(("side", "kind"), [("python", ProcessOps), ("rust", RustProcesses)])
def test_the_settings_choose_who_lists_them(tmp_path: Path, side: Any, kind: type) -> None:  # ruff: ignore[any-type] - one of two words
    settings = ToolsConfig(processes=side, program=str(tmp_path / "jarvis-tools"))

    assert type(process_ops(settings)) is kind
    assert type(process_ops(ToolsConfig())) is ProcessOps
