"""What Python does with a look that `jarvis-tools` made for a watch, and without the program."""

import base64
import threading
from typing import TYPE_CHECKING, Any

import pytest
import test_pc_watch
from scripted_program import scripts
from test_pc_watch import WINDOW_PID, FakeJudge, Rig, Time, freeze_target

from jarvis.audit import AuditLog
from jarvis.operations import OperationError, request_scope
from jarvis_host.pc import rustwatch
from jarvis_host.pc.processes import ProcessOps
from jarvis_host.pc.rustprocesses import RustProcesses
from jarvis_host.pc.rustwatch import RustWatch, screen_watch
from jarvis_host.pc.watch import ScreenWatch, Wait, Watch

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from scripted_program import Make, Scripted

rig = test_pc_watch.rig  # a fixture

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
    ours = RustProcesses(script.link, proc=rig.proc.root)
    rig.watch = RustWatch(
        rig.windows, rig.shots, ours, clock=rig.clock, freeze_clock=rig.awake, audit=rig.audit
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
    monkeypatch.setattr(rustwatch, "WITHIN_S", 0.3)
    _screen(_behind(rig, program("hear()\nhear()\n")))

    assert rig.watch.check_due() == []

    assert rig.grim.calls == []  # Python does not wait for the same once more
    assert rig.events()[-1] == "watch_check_failed"


def test_a_look_that_came_too_late_breaks_a_wait_on_a_disk(
    rig: Rig, program: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rustwatch, "WITHIN_S", 0.3)
    _behind(rig, program("hear()\nhear()\n"))
    waits = Wait("stuck", since=50.0, looks=4)
    watch = Watch(1, "process", "", 10, repeat=True, ends_at=1.0, next_at=1.0, pid=7, wait=waits)

    seen = rig.watch.look(watch, lambda: False, judged=False)

    assert (seen.failed, seen.wait) == (rustwatch.LATE, Wait("stuck"))


@pytest.mark.parametrize(
    "body",
    [
        "hear()\n",
        "answer(hear(), done={'frame': 'private words'})\nhear()\n",
        "answer(hear(), done={'picture': '*'})\nhear()\n",
        "reply(hear(), None)\nhear()\n",
    ],
)
def test_python_looks_when_the_program_has_no_look(
    rig: Rig, program: Make, caplog: pytest.LogCaptureFixture, body: str
) -> None:
    _screen(_behind(rig, program(body)))
    rig.judge.answers = [True]

    assert rig.watch.check_due() == ["Heads up: a dialog."]

    assert rig.grim.calls == [[]]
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


def test_the_watches_go_where_the_process_tools_go(rig: Rig, program: Make) -> None:
    given: dict[str, Callable[[], float]] = {"clock": Time()}

    ours = screen_watch(rig.windows, rig.shots, ProcessOps(), **given)
    theirs = screen_watch(rig.windows, rig.shots, RustProcesses(program("").link), **given)

    assert (type(ours), type(theirs)) == (ScreenWatch, RustWatch)
    assert isinstance(rig.judge, FakeJudge)
    assert isinstance(rig.audit, AuditLog)
