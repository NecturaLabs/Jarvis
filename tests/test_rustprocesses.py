"""What the process tools do with what `jarvis-tools` says, and without the program."""

import time
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from run_processes import NOW, OWNER, PAGE, SELF, TICKS
from scripted_program import scripts

from jarvis.config_tools import ToolsConfig
from jarvis.operations import (
    OperationError,
    OperationRefusedError,
    Result,
    UncertainOutcomeError,
    request_scope,
)
from jarvis.policy import Origin
from jarvis_host.pc.desktopapps import application_dirs
from jarvis_host.pc.processes import WITHIN_S, ProcessOps, process_ops
from jarvis_host.pc.spawned import SPAWNS, CallerSpawns, WindowId

if TYPE_CHECKING:
    from collections.abc import Iterator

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


_PROC = Path("/nonexistent/proc")
# As the program is told of a process: as it was listed, and that the user asks.
_LISTED: dict[str, object] = {
    "pid": 4242,
    "program": "orbit",
    "started": 500_000,
    "foreign": False,
    "opened": [],
}


def _ops(script: Scripted, spawns: CallerSpawns = SPAWNS) -> ProcessOps:
    return ProcessOps(
        script.link,
        spawns=spawns,
        proc=_PROC,
        uid=OWNER,
        self_pid=SELF,
        clock=lambda: NOW,
        ticks_per_s=TICKS,
        page_size=PAGE,
        cpus=4,
    )


def test_the_program_is_told_where_to_look_and_its_list_may_be_stopped_from(
    program: Make,
) -> None:
    script = program(f"answer(hear(), done={_DONE!r})\nanswer(hear(), done=None)\nhear()\n")
    ops = _ops(script)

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
        "processes": str(_PROC),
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


def test_a_name_that_is_none_is_said_in_the_one_shape(program: Make) -> None:
    failed = {"kind": "operation", "text": "that is not a program name"}
    script = program(f"answer(hear(), failed={failed!r})\nhear()\n")

    said = _ops(script).find({"name": "the"})

    assert not said.ok
    assert said.text == ("Failed: that is not a program name. Ask the owner which one they mean.")


def _absent(program: Make) -> Scripted:
    script = program("")
    script.path.unlink()
    return script


@pytest.mark.parametrize(
    "body",
    [None, "hear()\n", "answer(hear(), done={'text': 'half'})\nhear()\n", "reply(hear(), None)"],
)
def test_without_a_list_of_the_program_none_is_made_up(program: Make, body: str | None) -> None:
    ops = _ops(_absent(program) if body is None else program(body))

    with pytest.raises(OperationError, match="could not be listed"):
        ops.find({"name": "orbit"})


def test_the_settings_name_the_program(program: Make) -> None:
    script = program("answer(hear(), done={'window': None, 'process': None})\nhear()\n")
    ops = process_ops(ToolsConfig(program=str(script.path)))

    assert not ops.runs(4242, 500_000)
    ops.tools.close()

    assert script.starts == 1


def _stopped(ops: ProcessOps, *, force: bool = False, foreign: bool = False) -> Result:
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
    program: Make, *, force: bool, ended: bool
) -> None:
    script = program(f"{_MAY}answer(hear(), done={{'ended': {ended}}})\nhear()\n")

    said = _stopped(_ops(script), force=force)

    assert said.ok is ended
    assert ("orbit has ended." in said.text) is ended
    call = script.told[3]
    until = call["args"].pop("until")
    assert 0 < until - time.clock_gettime(time.CLOCK_BOOTTIME) <= WITHIN_S / 2
    assert (call["name"], call["args"]) == ("stop_process", {**_LISTED, "force": force})


def test_the_program_learns_which_windows_a_call_may_close(program: Make) -> None:
    spawns = CallerSpawns(started=lambda _pid: 500_000, now=lambda: 0)
    spawns.add(WindowId("0xa1", "a1", "orbit", 4242), since=0)
    script = program(f"{_MAY}answer(hear(), done={{'ended': True}})\nhear()\n")

    assert _stopped(_ops(script, spawns), foreign=True).ok

    heard = {"foreign": True, "opened": [["0xa1", "a1", "orbit", 4242]]}
    for call in script.told[2:4]:
        assert call["args"].items() >= (_LISTED | heard).items()


@pytest.mark.parametrize("before", [_FOUND, _MAY], ids=["check", "stop"])
@pytest.mark.parametrize("kind", ["refused", "operation"])
def test_what_the_program_refuses_is_told_as_it_says(program: Make, before: str, kind: str) -> None:
    failed = {"kind": kind, "text": "that one stays", "note": "Say so.", "origin": "process"}
    ops = _ops(program(f"{before}answer(hear(), failed={failed!r})\nhear()\n"))

    with pytest.raises(OperationError, match="that one stays") as raised:
        _stopped(ops)

    assert isinstance(raised.value, OperationRefusedError) is (kind == "refused")
    assert (raised.value.note, raised.value.origin) == ("Say so.", Origin.PROCESS)


_GONE = "answer({call}, done={{'window': None, 'process': {process}}})\nhear()\n"
_SAME = {"program": "orbit", "started": 500_000, "own": True}


def _ends_with_the_call(process: object) -> str:
    """Return a program that ends with a stop, and then says that this has the number."""
    return "call = hear()\nif call['name'] == 'stop_process': sys.exit()\n" + _GONE.format(
        call="call", process=repr(process)
    )


@pytest.mark.parametrize("left", [_SAME, "nobody knows"], ids=["it runs", "not known"])
def test_a_process_is_not_told_to_stop_again_when_the_program_ended_with_the_call(
    program: Make, left: object
) -> None:
    script = program(_ends_with_the_call(left))

    with pytest.raises(UncertainOutcomeError, match="orbit may or may not have been told"):
        _ops(script).end(4242, "orbit", 500_000, force=False, foreign=False)

    asked = [call["name"] for call in script.told if "name" in call]
    assert asked == ["stop_process", "watch_target"]


def test_a_stop_that_nobody_knows_of_is_said_to_be_uncertain(program: Make) -> None:
    said = _stopped(_ops(program(f"{_MAY}hear()\n")))

    assert "orbit may or may not have been told" in said.text
    # A program and its window choose their names, so they are nobody's words but theirs.
    assert (said.ok, said.uncertain, said.origin) == (False, True, Origin.PROCESS)


@pytest.mark.parametrize("left", [None, _SAME | {"started": 600_000}], ids=["nothing", "another"])
def test_a_process_that_is_gone_has_ended_though_the_program_did_not_say_so(
    program: Make, left: object
) -> None:
    ops = _ops(program(_ends_with_the_call(left)))

    assert ops.end(4242, "orbit", 500_000, force=False, foreign=False)


def test_without_the_program_nothing_is_stopped(program: Make) -> None:
    ops = _ops(_absent(program))

    with pytest.raises(OperationError, match="nothing was stopped"):
        ops.check(4242, "orbit", 500_000, foreign=False)
    with pytest.raises(OperationError, match="nothing was stopped"):
        ops.end(4242, "orbit", 500_000, force=False, foreign=False)


@pytest.mark.parametrize("own", [True, False])
def test_only_a_process_of_the_users_is_watched_with_its_window(
    program: Make, *, own: bool
) -> None:
    script = program(_GONE.format(call="hear()", process=repr(_SAME | {"own": own})))
    ops = _ops(script)

    if own:
        assert ops.window_target(4242) == ("orbit", 500_000)
    else:
        with pytest.raises(OperationError, match="cannot be read"):
            ops.window_target(4242)


def test_without_the_program_a_window_and_a_process_are_not_known(program: Make) -> None:
    ops = _ops(_absent(program))

    with pytest.raises(OperationError, match="windows were not listed"):
        ops.target(window=("0xa1", "a1", "orbit", 4242))
    with pytest.raises(OperationError, match="could not be listed"):
        ops.runs(4242, 500_000)
