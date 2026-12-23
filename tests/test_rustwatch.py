"""What a watch does with a look that `jarvis-tools` made, and without the program."""

import base64
import threading
from typing import TYPE_CHECKING, Any

import pytest
import test_pc_watch
from run_processes import process_programs
from scripted_program import scripts
from test_pc_watch import WINDOW_PID, Rig, freeze_target

from jarvis.operations import OperationError, request_scope
from jarvis_host.pc import watch as watches
from jarvis_host.pc.processes import ProcessOps
from jarvis_host.pc.watch import ScreenWatch, Wait, Watch

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from scripted_program import Make, Scripted

rig = test_pc_watch.rig  # a fixture
__all__ = ["process_programs"]

_WAIT: dict[str, Any] = {"trouble": None, "since": 0.0, "looks": 0}
_SEEN: dict[str, Any] = {
    "wait": _WAIT,
    "change": None,
    "waited": 0.0,
    "gone": False,
    "freeze": None,
    "compared": False,
    "moves": None,
    "frame": "",
    "picture": None,
    "failed": None,
}


@pytest.fixture
def program(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Make]:
    monkeypatch.delenv("HYPRLAND_INSTANCE_SIGNATURE", raising=False)
    (tmp_path / "scripts").mkdir()
    with scripts(tmp_path / "scripts", monkeypatch) as make:
        yield make


def _looks(*seen: dict[str, Any]) -> str:
    """Return a script that answers each look with one of these."""
    return "".join(f"answer(hear(), done={_SEEN | one!r})\n" for one in seen) + "hear()\n"


def _behind(rig: Rig, script: Scripted) -> Rig:
    """Put the watches of `rig` behind the program."""
    ours = ProcessOps(script.link, proc=rig.proc.root)
    rig.watch = ScreenWatch(
        rig.windows, ours, clock=rig.clock, freeze_clock=rig.awake, audit=rig.audit
    )
    rig.watch.attach(rig.judge)
    return rig


def _screen(rig: Rig) -> Rig:
    with request_scope(foreign=False):
        rig.start(of="screen", condition="a dialog")
    return rig


def _png(rig: Rig) -> str:
    return base64.b64encode(rig.grim([])).decode()


def test_the_model_judges_the_programs_picture_and_the_next_look_knows_it(
    rig: Rig, program: Make
) -> None:
    first = {"frame": "aa", "picture": _png(rig)}
    rig.grim.calls.clear()
    script = program(_looks(first, {"frame": "aa"}))
    rig.judge.answers = [True]
    _screen(_behind(rig, script))

    assert rig.watch.check_due() == ["Heads up: a dialog."]
    assert rig.tick(100) == []

    assert len(rig.judge.shown) == 1
    assert rig.grim.calls == []  # the program takes the pictures
    one, two = (call["args"] for call in script.told[1:3])
    assert one == {
        "of": "screen",
        "process": None,
        "wait": _WAIT,
        "freeze": None,
        "has_condition": True,
        "judged": True,
        "sees": True,
        "frame": "",
    }
    assert two["frame"] == "aa"
    assert script.told[2]["setting"]["awake"] == rig.awake.now


def test_what_one_look_left_goes_with_the_next(rig: Rig, program: Make) -> None:
    freeze = {
        "frame": "aa",
        "changes": 2,
        "identical": 3,
        "elapsed": 60.0,
        "ticks": 1,
        "last": [5.0, 7],
        "alarmed": True,
        "explained": False,
    }
    seen = {"frame": "aa", "freeze": freeze, "compared": True, "moves": "frozen"}
    script = program(
        "for _ in range(2):\n"
        "    call = hear()\n"
        "    window = dict(address='0xa1', stable='a1', klass='window-class', title='', monitor=0,"
        " workspace='2', x=0, y=0, width=1, height=1, focused=False, fullscreen=False,"
        f" floating=False, pid={WINDOW_PID}, game=False)\n"
        "    process = dict(program='worker', started=500, own=True)\n"
        "    answer(call, done=dict(window=window, process=process))\n"
        "answer(hear(), done=dict(window=window, process=process))\n"
        "answer(hear(), done=dict(window=window, process=process))\n" + _looks(seen, {})
    )
    freeze_target(rig)
    with request_scope(foreign=False):
        test_pc_watch.seen(rig.windows)
        _behind(rig, script).start(of="window", window=1, frozen=True)

    (line,) = rig.watch.check_due()
    rig.tick()

    assert "worker's picture has not changed for about a minute" in line
    look = script.told[-1]["args"]
    assert look["freeze"] == freeze
    assert look["process"] == {"pid": WINDOW_PID, "started": 500}
    assert look["of"] == {"window": ["0xa1", "a1", "window-class", WINDOW_PID]}


def test_a_look_that_did_not_get_to_its_end_is_a_failed_check(rig: Rig, program: Make) -> None:
    script = program(_looks(*[{"failed": "no picture came in time"}] * 3))
    _screen(_behind(rig, script))

    said = [rig.watch.check_due(), rig.tick(), rig.tick()]

    assert [len(lines) for lines in said] == [0, 0, 1]
    assert "can't check the screen" in said[2][0]


def test_a_look_is_left_as_soon_as_the_service_is_busy_and_the_program_goes_on(
    rig: Rig, program: Make
) -> None:
    script = program("call = hear()\nassert hear()['type'] == 'cancel'\n" + _looks({}))
    _screen(_behind(rig, script))
    busy = threading.Event()
    waiting = threading.Timer(0.3, busy.set)
    waiting.start()

    assert rig.watch.check_due(busy.is_set) == []
    assert rig.watch.ready() is True  # due again, and no failure
    assert rig.watch.check_due() == []

    assert script.starts == 1
    assert rig.events() == ["watch_started"]


def test_a_program_that_hangs_is_a_failed_check(
    rig: Rig, program: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(watches, "WITHIN_S", 0.3)
    _screen(_behind(rig, program("hear()\nhear()\n")))

    assert rig.watch.check_due() == []

    assert rig.grim.calls == []  # Python does not wait for the same once more
    assert rig.events()[-1] == "watch_check_failed"


def test_a_look_that_came_too_late_breaks_a_wait_on_a_disk(
    rig: Rig, program: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(watches, "WITHIN_S", 0.3)
    _behind(rig, program("hear()\nhear()\n"))
    waits = Wait("stuck", since=50.0, looks=4)
    watch = Watch(1, "process", "", 10, repeat=True, ends_at=1.0, next_at=1.0, pid=7, wait=waits)

    seen = rig.watch.look(watch, lambda: False, judged=False)

    assert (seen.failed, seen.wait) == (watches.LATE, Wait("stuck"))


@pytest.mark.parametrize(
    "body",
    [
        "hear()\n",
        "answer(hear(), done={'frame': 'private words'})\nhear()\n",
        "answer(hear(), done={'picture': '*'})\nhear()\n",
        "reply(hear(), None)\nhear()\n",
    ],
)
def test_a_look_that_the_program_has_not_is_a_failed_check(
    rig: Rig, program: Make, caplog: pytest.LogCaptureFixture, body: str
) -> None:
    _screen(_behind(rig, program(body)))
    rig.judge.answers = [True]

    said = [rig.watch.check_due(), rig.tick(), rig.tick()]

    assert [len(lines) for lines in said] == [0, 0, 1]
    assert "can't check the screen" in said[2][0]
    assert "private words" not in caplog.text


def test_windows_that_are_not_known_are_said_to_be(rig: Rig, program: Make) -> None:
    failed = {"kind": "operation", "text": "the windows are unknown"}
    script = program(f"answer(hear(), failed={failed!r})\nhear()\n")
    with request_scope(foreign=False):
        test_pc_watch.seen(rig.windows)
        _behind(rig, script)
        with pytest.raises(OperationError, match="unknown"):
            rig.start(of="window", window=1, condition="x")


def test_a_request_heard_in_pc_audio_asks_the_program_nothing(rig: Rig, program: Make) -> None:
    script = program("")
    _behind(rig, script)

    with request_scope(foreign=True), pytest.raises(OperationError, match="heard in PC audio"):
        rig.start(of="window", window=1, frozen=True)

    assert script.starts == 0


_ENDS = {"change": "ended"}
_STUCK = {"change": "stuck", "waited": 41.4, "wait": _WAIT | {"trouble": "stuck"}}


@pytest.mark.parametrize(
    ("seen", "spoken", "written"),
    [
        (_ENDS, "worker has exited", "worker (PID 7) has exited"),
        ({"change": "stopped"}, "worker is stopped", "worker (PID 7) is stopped"),
        (_STUCK, "worker has been stuck for about 40 seconds", "(PID 7) has been stuck for 41 s"),
        ({"change": "running"}, "worker is running again", "worker (PID 7) is running again"),
    ],
    ids=["ended", "stopped", "stuck", "running"],
)
def test_what_is_new_of_a_process_is_said_and_written_down(
    rig: Rig, program: Make, seen: dict[str, Any], spoken: str, written: str
) -> None:
    _process(rig, program(_LISTS + _looks(seen)))

    (line,) = rig.watch.check_due()

    assert spoken in line
    assert "PID" not in line  # nobody wants to hear a number
    assert written in rig.watch.written_lines[0]
    assert ("watch_stopped" in rig.events()) is (seen is _ENDS)


def test_a_process_that_cannot_be_looked_at_any_more_ends_its_watch(
    rig: Rig, program: Make
) -> None:
    _process(rig, program(_LISTS + _looks(*[{"failed": "Linux does not say"}] * 3)))

    said = [rig.watch.check_due(), rig.tick(), rig.tick()]

    assert [len(lines) for lines in said] == [0, 0, 1]
    assert "can't check on worker any more" in said[2][0]
    assert "worker (PID 7)" in rig.watch.written_lines[0]
    assert not rig.watch.ready()


def test_a_watch_on_a_process_is_over_when_its_time_is(rig: Rig, program: Make) -> None:
    _process(rig, program(_LISTS + "hear()\n"), for_min=10)

    assert rig.tick(601) == ["My watch on worker is over."]
    assert rig.watch.written_lines == ["My watch on worker (PID 7) is over."]


_ROW = "- PID 7: worker"
_SHOWN = {"pid": 7, "program": "worker", "started": 500, "title": "", "row": _ROW}
_LISTED = {"text": f"Theirs:\n{_ROW}", "note": "", "shown": [_SHOWN]}
_LISTS = (
    f"answer(hear(), done={_LISTED!r})\n"
    "there = dict(window=None, process=dict(program='worker', started=500, own=True))\n"
    "answer(hear(), done=there)\n"
)


def _process(rig: Rig, script: Scripted, **args: object) -> None:
    """Have the process that the program lists be watched."""
    _behind(rig, script)
    with request_scope(foreign=False) as request:
        found = rig.watch.processes.find({"name": "worker"})
        assert found.delivered is not None
        found.delivered(found.text)
        request.next_message()
        rig.start(of="process", pid=7, **args)
