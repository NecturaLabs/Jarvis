"""What a switch of the mode does and leaves, made by `jarvis-tools` for a made-up home."""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import pytest
from rust_relay import RELAYED
from switching_home import Home, home, request_of
from switching_setups import Setup, in_step

from jarvis import config, contract, paths
from jarvis.audit import AuditLog
from jarvis.operations import handling
from jarvis_host import modes, services
from jarvis_host.cli import main
from jarvis_host.switching import Switcher

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis_host.modes import By, Mode
    from jarvis_host.switching import Switched

__all__ = ["home"]

pytestmark = pytest.mark.skipif(not RELAYED, reason="needs the test build of jarvis-tools")

SAID: dict[str, str] = contract.SERVICES["said"]
SAME: dict[str, object] = {"context": 49152, "reasoning_budget_tokens": 4096}  # as `[strata]` has
FAILED = SAID["switch_failed"].format(to="coding", mode="normal")
NOT_BACK = SAID["switch_not_back"].format(mode="normal")


def _mode(mode: str = "coding", **more: object) -> str:
    return json.dumps({"version": 1, "mode": mode, "by": "owner", "load_s": {}, **more})


def _coding(**more: Any) -> Setup:  # ruff: ignore[any-type] - the fields of a home
    more = {"mode": _mode(used=time.time()), **more}
    return Setup(profile="coding", unit="coding", **more)


def _switch(home: Home, to: Mode = "coding", by: By = "owner") -> Switched:
    return home.switcher().switch(to, by, home.lines.append)


def _restarts(home: Home) -> int:
    return sum("restart" in line for line in home.machine.changes())


def _served() -> str:
    profile = json.loads(services.strata_profile_file().read_text(encoding="utf-8"))
    args = profile["args"]
    return str(args[args.index("--native") + 1]).rpartition("/")[2]


def _unit() -> str:
    return (services.unit_dir() / services.STRATA_UNIT).read_text(encoding="utf-8")


def _events() -> list[dict[str, Any]]:
    log = paths.audit_file()
    lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return [json.loads(line) for line in lines]


def _asks(busy: Callable[[], bool]) -> Switcher:
    return Switcher(config.load(), AuditLog(None), busy=busy)


def test_a_switch_serves_the_coding_model_and_is_audited(home: Home) -> None:
    home.make(Setup())

    done = _switch(home)

    assert (done.mode, done.changed, done.error) == ("coding", True, "")
    assert done.line.startswith("Now in coding mode: flash-coder, loaded in ")
    assert home.lines == [
        "Switching to the coding model, Flash Coder. It can take a minute or two."
    ]
    assert (_served(), _restarts(home), home.machine.requests) == ("coder.gguf", 1, ["/v1/load"])
    assert "models/coder.gguf" in next(
        line for line in _unit().splitlines() if line.startswith("ConditionPathExists=")
    )
    (event,) = _events()
    told = {"to": "coding", "was": "normal", "by": "owner", "model": "flash-coder"}
    assert {"event": "mode_switched", "restarted": True, **told}.items() <= event.items()
    assert "pending" not in json.loads(modes.state_file().read_text(encoding="utf-8"))
    assert in_step(home.machine)


@pytest.mark.parametrize(
    ("coding", "restarts"),
    [
        (SAME, 0),
        (SAME | {"reasoning_budget_tokens": 12288}, 0),  # each call has a limit of its own
        (SAME | {"keep_in_ram": False}, 1),  # which only the unit says
    ],
)
def test_the_server_restarts_only_for_what_it_runs_with(
    home: Home, coding: dict[str, object], restarts: int
) -> None:
    home.make(Setup(own_model=False, strata={"keep_in_ram": True}, coding=coding))

    done = _switch(home)

    assert (done.changed, done.error, modes.current()) == (True, "", "coding")
    assert _restarts(home) == restarts
    assert ("MemorySwapMax" in _unit()) is not bool(restarts)
    if not restarts:
        assert home.lines == ["Switching to coding mode."]


def test_the_time_the_last_load_took_is_told(home: Home) -> None:
    home.make(Setup(mode=_mode("normal", load_s={"coding": 22.0})))
    _switch(home)
    assert home.lines == ["Switching to the coding model, Flash Coder. It takes about 20 seconds."]


@pytest.mark.parametrize("kind", ["not in memory", "goes on", "done"])
def test_only_a_load_that_was_seen_to_end_is_timed(home: Home, kind: str) -> None:
    if kind == "not in memory":  # the switch back only restarts, in a moment
        home.make(_coding(model="unloaded", mode=_mode(load_s={"normal": 22.0})))
        done = _switch(home, "normal")
        assert (home.machine.requests, modes.read_state().load_s) == ([], {"normal": 22.0})
        assert done.line == "Now in normal mode: flash-q4, model server restarted."
        return
    home.make(Setup())
    home.machine.goes_on = kind == "goes on"
    home.machine.load_takes = 0.2
    done = _switch(home)
    loads = modes.read_state().load_s
    if kind == "goes on":
        assert (done.error, loads) == ("", {})
        assert done.line == "Now in coding mode: flash-coder, still loading."
    else:
        assert loads["coding"] >= 0.2


def test_the_mode_jarvis_is_in_changes_nothing(home: Home) -> None:
    home.make(Setup())
    done = _switch(home, "normal")
    assert (done.changed, done.error, done.line) == (
        False,
        "",
        "Already in normal mode (flash-q4).",
    )
    assert (home.machine.changes(), home.lines, _events()) == ([], [], [])


@pytest.mark.parametrize("who", ["another process", "the voice service", "a call beside it"])
def test_no_switch_cuts_off_a_request(home: Home, who: str) -> None:
    home.make(Setup())
    mark = modes.Answering()
    match who:
        case "another process":
            with mark:  # as `jarvisctl -p` holds it through a request
                cut = _switch(home)
        case "the voice service":
            home.busy = True
            cut = _switch(home)
            home.busy = False
        case _:
            # A summary runs beside the request, on the same mark: it is not let go.
            with mark, mark:
                assert not mark.release()
                cut = _switch(home)

    assert (cut.error, cut.changed) == (modes.BUSY, False)
    assert (modes.current(), home.machine.changes(), _served()) == ("normal", [], "q4.gguf")
    assert _switch(home).changed  # the request is over


def test_requests_are_held_off_before_the_voice_service_is_asked(home: Home) -> None:
    home.make(Setup())
    free: list[bool] = []

    def busy() -> bool:
        with modes.nobody_answering() as nobody:
            free.append(nobody)  # none can begin after this look
        return False

    assert not _asks(busy).switch("coding", "owner").error
    assert free == [False]


def test_a_model_that_is_not_there_leaves_everything_as_it_was(home: Home) -> None:
    home.make(Setup())
    (home.folder / "home" / "models" / "coder.gguf").unlink()
    done = _switch(home)
    assert "coder.gguf" in done.error
    assert (done.mode, _served(), home.machine.changes()) == ("normal", "q4.gguf", [])
    assert modes.read_state().pending is None


def test_a_server_that_is_off_gets_its_files_and_no_start(home: Home) -> None:
    home.make(Setup(state="inactive"))
    done = _switch(home)
    assert (done.changed, _served(), _restarts(home)) == (True, "coder.gguf", 0)
    assert done.line.endswith(SAID["switch_off"])


def test_a_server_that_systemd_does_not_tell_of_keeps_its_model(home: Home) -> None:
    home.make(Setup(state=""))
    done = _switch(home)
    assert done.error == SAID["switch_unknown"].format(mode="normal")
    assert (modes.current(), _served(), home.machine.changes()) == ("normal", "q4.gguf", [])
    assert modes.read_state().pending is None


@pytest.mark.parametrize(
    ("was", "loads", "how", "whole"),
    [
        ("loaded", 1, "", True),  # the model that was in memory is loaded again
        ("unloaded", 0, "", True),
        ("loaded", 1, "goes on", True),  # that load must not be cut for a note of no use
        ("loaded", 1, "is refused", False),
        ("loaded", 1, "takes the server with it", False),
    ],
)
def test_a_restart_that_fails_brings_the_old_mode_back(
    home: Home, was: str, loads: int, how: str, *, whole: bool
) -> None:
    home.make(Setup(model=was))
    home.machine.keep("fails", "1")
    home.machine.goes_on = how == "goes on"
    home.machine.refuses_loads = int(how == "is refused")
    home.machine.leaves = how == "takes the server with it"

    done = _switch(home)

    assert done.error.startswith(FAILED)
    assert (NOT_BACK in done.error) is not whole
    assert (modes.current(), _served()) == ("normal", "q4.gguf")
    assert home.machine.requests == ["/v1/load"] * loads
    assert modes.read_state().pending == (None if whole else "coding")
    assert _events()[-1]["event"] == "mode_switch_failed"


def test_a_switch_that_could_not_be_put_back_is_made_whole_when_a_mode_is_asked_for(
    home: Home,
) -> None:
    home.make(Setup())
    home.machine.keep("fails", "2")
    assert NOT_BACK in _switch(home).error
    assert modes.read_state().pending == "coding"  # the server may run either mode's files
    home.machine.keep("state", "active")

    done = _switch(home, "normal")

    assert (done.changed, done.error) == (True, "")
    assert (modes.current(), modes.read_state().pending) == ("normal", None)
    assert in_step(home.machine)


def test_files_that_a_killed_switch_left_are_repaired_when_the_mode_is_asked_for(
    home: Home,
) -> None:
    home.make(Setup(profile="coding"))
    assert _switch(home, "normal").changed
    assert (_served(), _restarts(home)) == ("q4.gguf", 1)
    assert not _switch(home, "normal").changed  # nothing is left to do


@pytest.mark.parametrize("state", ["active", "inactive"])
def test_a_killed_switch_is_mended_and_no_server_started_for_it(home: Home, state: str) -> None:
    home.make(Setup(state=state))
    assert home.switcher().mend() is None
    home.make(Setup(profile="coding", mode=_mode("normal", pending="coding"), state=state))

    done = home.switcher().mend()

    assert done is not None
    assert (done.mode, done.error, _served()) == ("normal", "", "q4.gguf")
    assert _restarts(home) == (state == "active")
    assert modes.read_state().pending is None
    assert home.switcher().mend() is None


def test_coding_mode_left_unused_goes_back_and_says_so_first(home: Home) -> None:
    home.make(_coding(coding={"back_after_s": 600.0}, mode=_mode(used=time.time() - 601)))
    seen: list[tuple[str, int, list[str]]] = []

    done = home.switcher().back_if_idle(
        lambda line: seen.append((line, _restarts(home), [*home.machine.requests]))
    )

    assert done is not None
    assert (done.mode, done.error, modes.current()) == ("normal", "", "normal")
    ((line, restarts, loads),) = seen
    assert line.startswith("Switching to the usual model")
    assert (restarts, loads) == (0, [])  # told before the server restarts and loads
    assert _events()[-1]["by"] == "idle"
    assert _served() == "q4.gguf"


@pytest.mark.parametrize(("after", "unused"), [(600.0, 590.0), (0.0, 10.0**6)])
def test_coding_mode_stays_while_its_time_is_not_up(
    home: Home, after: float, unused: float
) -> None:
    home.make(_coding(coding={"back_after_s": after}, mode=_mode(used=time.time() - unused)))
    assert home.switcher().back_if_idle() is None
    assert (modes.current(), home.machine.read("calls")) == ("coding", "")


def test_coding_mode_is_not_left_while_a_request_is_answered_in_it(home: Home) -> None:
    home.make(_coding(coding={"back_after_s": 600.0}, mode=_mode(used=5)))
    with modes.Answering():  # a long request, begun before the time ran out
        cut = home.switcher().back_if_idle()
    assert cut is not None
    assert (cut.error, modes.current(), _restarts(home)) == (modes.BUSY, "coding", 0)


def test_coding_mode_used_meanwhile_is_not_left_by_a_look_that_came_too_late(home: Home) -> None:
    home.make(_coding(coding={"back_after_s": 600.0}, mode=_mode(used=5)))

    def busy() -> bool:  # asked under the locks: a request ended just before them
        text = _mode(used=time.time())
        modes.state_file().write_text(text, encoding="utf-8")
        return False

    done = _asks(busy).back_if_idle()

    assert done is not None
    assert (done.changed, done.error) == (False, "")
    assert (modes.current(), home.machine.changes()) == ("coding", [])


def test_two_switches_at_once_end_in_one_mode(home: Home) -> None:
    home.make(Setup())
    home.machine.load_takes = 0.2
    ends: list[Switched] = []

    def other() -> None:
        ends.append(_asks(lambda: False).switch("normal", "owner"))

    beside = threading.Thread(target=other)
    home.machine.on_load = lambda: None if beside.ident else beside.start()
    ends.append(_switch(home))
    beside.join(20)

    assert [done.error for done in ends] == ["", ""]
    assert modes.current() == "normal"  # the second waited for the first
    assert in_step(home.machine)


def test_the_command_switches_and_says_so(home: Home, capsys: pytest.CaptureFixture[str]) -> None:
    home.make(Setup(state="inactive"))
    assert main(["model", "coding"]) == 0
    assert "Now in coding mode: flash-coder." in capsys.readouterr().out
    (event,) = _events()
    assert (event["to"], event["by"], event["via"]) == ("coding", "owner", "cli")
    assert main(["model", "coding"]) == 0
    assert "Already in coding mode" in capsys.readouterr().out
    assert _restarts(home) == 0


def test_a_server_on_another_computer_is_left_alone(home: Home) -> None:
    home.make(Setup(where="remote", profile="none", unit="none"))
    done = _switch(home)
    assert (done.changed, done.line) == (True, SAID["switch_now_remote"].format(mode="coding"))
    assert home.lines == [SAID["switch_told_remote"].format(to="coding")]
    assert modes.current() == "coding"
    cfg = config.load()
    coding = modes.effective(cfg, "coding")
    assert coding.chat.max_steps == cfg.coding.chat.max_steps
    assert coding.strata.context == cfg.strata.context
    assert not services.strata_profile_file().exists()
    assert (home.machine.read("calls"), home.machine.requests) == ("", [])


NO_ROOM: dict[str, object] = {"min_free_ram_mib": 1048576}  # more than any computer has


@pytest.mark.parametrize(
    ("setup", "asks"),
    [
        (Setup(), True),
        (Setup(own_model=False, coding=SAME | {"memory_max": "48G"}), True),  # only the unit
        (Setup(own_model=False, coding=SAME | {"context": 50176}), True),  # only the profile
        (Setup(own_model=False, coding=SAME, mode=_mode("normal", pending="coding")), True),
        (Setup(own_model=False, coding=SAME), False),  # nothing restarts
        (Setup(state="inactive"), False),  # nothing is loaded
    ],
)
def test_a_server_is_not_restarted_into_too_little_memory(
    home: Home, setup: Setup, *, asks: bool
) -> None:
    home.make(replace(setup, strata={**setup.strata, **NO_ROOM}))
    old = time.time() - 1000
    files = [services.strata_profile_file(), services.unit_dir() / services.STRATA_UNIT]
    for path in files:
        os.utime(path, (old, old))
    before = modes.read_state()

    done = _switch(home)

    if not asks:
        assert (done.error, modes.current()) == ("", "coding")
        return
    assert done.error.startswith("There isn't enough free memory to load the coding model right")
    assert "strata.allow_low_ram" in done.error
    assert (modes.read_state(), home.machine.changes()) == (before, [])
    # A newer file would have the next look reload the model for nothing.
    assert not services.strata_changed_since(old + 500)
    (event,) = _events()
    assert (event["event"], event["where"]) == ("ram_refused", "mode switch")
    if setup.own_model:
        assert event["path"].endswith("coder.gguf")


def test_a_request_s_own_switch_is_made_and_no_other_during_it(home: Home) -> None:
    home.make(Setup())
    chat, voice = home.modes(), home.modes()
    with chat.answering(), handling(request_of()):
        refused = voice.switch("coding", home.lines.append)
        mine = chat.switch("coding", home.lines.append)
        back = voice.switch("normal", home.lines.append)
    assert (refused, mine, back) == (modes.BUSY, "", modes.BUSY)
    assert (_restarts(home), modes.current()) == (1, "coding")


@pytest.mark.parametrize("idled", [False, True])
def test_a_request_that_starts_keeps_its_mark_also_when_it_goes_back(
    home: Home, *, idled: bool
) -> None:
    used = 5 if idled else time.time()
    home.make(_coding(coding={"back_after_s": 600.0}, mode=_mode(used=used)))
    chat, other = home.modes(), home.modes()
    with chat.answering(), handling(request_of()):
        chat.rest(home.lines.append)
        meanwhile = other.switch("coding" if idled else "normal", home.lines.append)
    assert meanwhile == modes.BUSY
    assert modes.current() == ("normal" if idled else "coding")
