"""What Python does with what `jarvis-tools` says of processes, and without the program."""

import signal
import time
from typing import TYPE_CHECKING, Any

import pytest
from scripted_program import scripts
from test_pc_processes import NOW, OWNER, PAGE, SELF, TICKS, FakeProc, FakeStopper

from jarvis.config_tools import ToolsConfig
from jarvis.operations import (
    OperationError,
    OperationRefusedError,
    Result,
    request_scope,
)
from jarvis.policy import Origin
from jarvis_host.pc.desktopapps import application_dirs
from jarvis_host.pc.processes import ProcessOps, Window
from jarvis_host.pc.rustprocesses import WITHIN_S, RustProcesses, process_ops
from jarvis_host.pc.spawned import SPAWNS, CallerSpawns, WindowId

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


# As the program is told of a process: as it was listed, and that the user asks.
_LISTED: dict[str, object] = {
    "pid": 4242,
    "program": "orbit",
    "started": 500_000,
    "foreign": False,
    "opened": [],
}


def _ops(
    script: Scripted,
    proc: FakeProc,
    stopper: FakeStopper | None = None,
    spawns: CallerSpawns = SPAWNS,
    windows: list[Window] | None = None,
) -> RustProcesses:
    return RustProcesses(
        script.link,
        spawns=spawns,
        proc=proc.root,
        uid=OWNER,
        self_pid=SELF,
        windows=lambda: windows or [],
        stopper=stopper or FakeStopper(),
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
    script = program(f"answer(hear(), done={_DONE!r})\nanswer(hear(), done=None)\nhear()\n")
    ops = _ops(script, proc)

    with request_scope(foreign=False) as request:
        found = ops.find({"name": "orbit"})
        assert found.delivered is not None
        found.delivered(found.text)
        request.next_message()
        bound = ops.prepare({"pid": 4242, "force": False})

    assert (found.text, found.note) == (_DONE["text"], "Take one.")
    assert (bound["program"], bound["started"]) == ("orbit", 500_000)
    call, check = script.told[1:]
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
        "entries": [str(folder) for folder in application_dirs()],
    }
    assert check["args"] == _LISTED
    assert (check["name"], check["setting"]) == ("check_process", call["setting"])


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
    assert type(process_ops(ToolsConfig())) is RustProcesses


def _stopped(ops: RustProcesses, *, force: bool = False, foreign: bool = False) -> Result:
    """Stop the process that a request was shown, from its listing on."""
    with request_scope(foreign=foreign, delegated=foreign) as request:
        ops.find({"name": "orbit"})
        request.next_message()
        return ops.stop(ops.prepare({"pid": 4242, "force": force}))


_FOUND = f"answer(hear(), done={_DONE!r})\n"  # the listing, then what is made of the check
_MAY = f"{_FOUND}answer(hear(), done=None)\n"


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("ended", [False, True])
def test_the_program_stops_the_process_it_is_told_and_only_it(
    program: Make, proc: FakeProc, *, force: bool, ended: bool
) -> None:
    script, stopper = (
        program(f"{_MAY}answer(hear(), done={{'ended': {ended}}})\nhear()\n"),
        FakeStopper(),
    )

    said = _stopped(_ops(script, proc, stopper), force=force)

    assert said.ok is ended
    assert ("orbit has ended." in said.text) is ended
    assert (stopper.opened, stopper.sent) == ([], [])
    call = script.told[3]
    until = call["args"].pop("until")
    assert 0 < until - time.clock_gettime(time.CLOCK_BOOTTIME) <= WITHIN_S / 2
    assert (call["name"], call["args"]) == ("stop_process", {**_LISTED, "force": force})


def test_the_program_learns_which_windows_a_call_may_close(program: Make, proc: FakeProc) -> None:
    spawns = CallerSpawns(started=lambda _pid: 500_000, now=lambda: 0)
    spawns.add(WindowId("0xa1", "a1", "orbit", 4242), since=0)
    script = program(f"{_MAY}answer(hear(), done={{'ended': True}})\nhear()\n")

    assert _stopped(_ops(script, proc, spawns=spawns), foreign=True).ok

    heard = {"foreign": True, "opened": [["0xa1", "a1", "orbit", 4242]]}
    for call in script.told[2:4]:
        assert call["args"].items() >= (_LISTED | heard).items()


def test_python_spares_the_users_windows_too_when_there_is_no_program(
    program: Make, proc: FakeProc
) -> None:
    stopper = FakeStopper()
    theirs = [Window(4242, "Notes", "orbit", "3", address="0xa1", stable="a1")]
    ops = _ops(_absent(program), proc, stopper, windows=theirs)

    with pytest.raises(OperationRefusedError, match="PC audio"):
        ops.end(4242, "orbit", 500_000, force=False, foreign=True)

    assert not stopper.sent


@pytest.mark.parametrize("before", [_FOUND, _MAY], ids=["check", "stop"])
@pytest.mark.parametrize("kind", ["refused", "operation"])
def test_what_the_program_does_not_stop_is_not_stopped_by_python(
    program: Make, proc: FakeProc, before: str, kind: str
) -> None:
    failed = {"kind": kind, "text": "that one stays", "note": "Say so.", "origin": "process"}
    stopper = FakeStopper()
    ops = _ops(program(f"{before}answer(hear(), failed={failed!r})\nhear()\n"), proc, stopper)

    with pytest.raises(OperationError, match="that one stays") as raised:
        _stopped(ops)

    assert isinstance(raised.value, OperationRefusedError) is (kind == "refused")
    assert (raised.value.note, raised.value.origin) == ("Say so.", Origin.PROCESS)
    assert (stopper.opened, stopper.sent) == ([], [])


def test_a_process_is_not_told_to_stop_again_when_the_program_ended_with_the_call(
    program: Make, proc: FakeProc
) -> None:
    stopper = FakeStopper()

    said = _stopped(_ops(program(f"{_MAY}hear()\n"), proc, stopper))

    assert "orbit may or may not have been told" in said.text
    # A program and its window choose their names, so they are nobody's words but theirs.
    assert (said.ok, said.uncertain, said.origin) == (False, True, Origin.PROCESS)
    assert (stopper.opened, stopper.sent) == ([], [])


@pytest.mark.parametrize("left", [None, "Z", "R"], ids=["nothing", "its number", "another"])
def test_a_process_that_is_gone_has_ended_though_the_program_did_not_say_so(
    program: Make, proc: FakeProc, monkeypatch: pytest.MonkeyPatch, left: str | None
) -> None:
    stopper = FakeStopper()
    script = program(f"{_MAY}hear()\n")
    ops = _ops(script, proc, stopper)
    call = script.link.call

    def asked(name: str, args: dict[str, Any], **how: Any) -> dict[str, Any] | None:  # ruff: ignore[any-type] - as `ToolProgram.call`
        said = call(name, args, **how)
        if name == "stop_process":
            proc.remove(4242)
            if left is not None:
                start = 500_000 if left == "Z" else 600_000
                proc.add(4242, "orbit", state=left, start=start)
        return said

    monkeypatch.setattr(script.link, "call", asked)

    assert _stopped(ops).text == "orbit has ended."
    assert not stopper.sent


def test_python_stops_it_when_there_is_no_program(program: Make, proc: FakeProc) -> None:
    stopper = FakeStopper()

    assert _stopped(_ops(_absent(program), proc, stopper)).text == "orbit has ended."
    assert stopper.sent == [(4242, signal.SIGTERM)]
