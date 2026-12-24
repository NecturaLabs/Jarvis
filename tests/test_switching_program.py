"""The switches of the mode and of the profile, made by `jarvis-tools`.

`fixtures/switching/ends.json` holds what Python's own switch left of 120 made-up homes, before it
went: what was said, the files, the mode, the audit log, and what the server and systemd were asked.

`JARVIS_TOOLS_RELAYED` names the program's test build (`host-rs/tools/examples/relayed.rs`).
"""

from __future__ import annotations

import fcntl
import json
import os
import random
import socket
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from ctl_cases import keep_file
from rust_relay import RELAYED
from switching_home import Home, home, request_of
from switching_setups import RUNS, Setup, in_step, made_up

from jarvis import contract, paths, profiles
from jarvis.config import ToolsConfig
from jarvis.operations import OperationError, OperationRefusedError, Request, handling
from jarvis.policy import Origin
from jarvis_host import modes, profileops, switching, toolprogram
from jarvis_host.toolprogram import ToolProgram

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = ["home"]

pytestmark = pytest.mark.skipif(not RELAYED, reason="needs the test build of jarvis-tools")

ENDS = Path(__file__).parent / "fixtures" / "switching" / "ends.json"
SAID: dict[str, str] = contract.SERVICES["said"]


def _named(home: Home, value: object) -> Any:  # ruff: ignore[any-type] - as JSON has it
    """Return what a switch left with names in the place of this test's folders and port."""
    if isinstance(value, dict):
        return {key: _named(home, is_) for key, is_ in value.items()}
    if isinstance(value, list | tuple):
        return [_named(home, is_) for is_ in value]
    if value == home.machine.port and isinstance(value, int):
        return "{port}"
    if isinstance(value, str):
        for was, name in (
            (str(home.folder / "home"), "{files}"),
            (str(home.folder), "{home}"),  # ruff: ignore[possibly-missing-f-string-prefix] - a name
            (str(home.machine.port), "{port}"),
            (sys.executable, "{python}"),
            (str(paths.config_dir().parent), "{configs}"),
            (str(paths.state_dir()), "{state}"),
        ):
            value = value.replace(was, name)
    return value


def _here(text: str) -> str:
    """Return recorded text as this computer has it: the one that wrote it has 16 processors."""
    threads = min((os.cpu_count() or 8) // 2, contract.SERVICES["profile"]["most_reader_threads"])
    return text.replace('"threads": 8,', f'"threads": {max(1, threads)},')


def _made_up(by: str, number: int) -> tuple[Setup, str, random.Random]:
    """Return a home that Python's switch was given too, and the mode that is asked for."""
    seed = f"tool-1-{number}" if by == "model" else f"{by}-{number}"
    chance = random.Random(seed)  # ruff: ignore[suspicious-non-cryptographic-random-usage] - made-up homes, the same each time
    setup, to = made_up(chance)
    if by == "idle" and number % 4:
        unused = {"version": 1, "mode": "coding", "by": "model", "used": 5, "load_s": {}}
        half = {"pending": "coding"} if number % 4 == 1 else {}
        setup.mode = json.dumps(unused | half)
    return setup, to, chance


@pytest.mark.parametrize("by", ["model", "owner", "idle"])
def test_made_up_homes_end_as_python_left_them(home: Home, by: str) -> None:
    was = json.loads(ENDS.read_text(encoding="utf-8"))
    for end in (end for end in was["ends"] if end["by"] == by):
        setup, to, chance = _made_up(by, end["number"])
        home.make(setup)
        home.busy = not chance.randrange(8)
        home.machine.refuses_loads = chance.choice([0, 0, 0, 1])
        home.machine.keep("fails", str(chance.choice([0, 0, 0, 1, 2])))
        if by == "model":
            said = home.switch(to)
        elif by == "owner":
            done = home.switcher().switch(
                "coding" if to == "coding" else "normal", "owner", home.lines.append
            )
            said = done.error or done.line
        else:
            done = home.switcher().back_if_idle(home.lines.append)
            said = "" if done is None else done.error
        left = _named(home, home.left(said))
        kept = {name: is_ for name, is_ in end.items() if name not in {"by", "number", "to"}}
        python = json.loads(_here(json.dumps(kept)))  # the model server's profile names them too
        python["files"] = {name: _here(was["texts"][key]) for name, key in end["files"].items()}
        apart = {name: (is_, python[name]) for name, is_ in left.items() if is_ != python[name]}
        assert not apart, (end["number"], setup, to)
        if setup.state not in RUNS and setup.state:
            assert home.machine.read("state") == setup.state  # it starts nothing that is off


REFUSED: dict[str, dict[str, Any]] = {
    "a guest": {"foreign": True},
    "a scheduled request": {"scheduled": True},
    "a guest's scheduled request": {"foreign": True, "scheduled": True},
}


@pytest.mark.parametrize("who", REFUSED)
def test_only_the_user_s_own_request_switches_the_model(home: Home, who: str) -> None:
    home.make(Setup())

    said = home.switch("coding", request_of(**REFUSED[who]))

    assert said == SAID["switch_not_owner"]
    assert not home.machine.read("calls")
    assert modes.current() == "normal"


def test_the_sandbox_never_switches_the_model_it_shares(home: Home) -> None:
    home.make(Setup())
    switcher = home.switcher()
    try:
        paths.select_profile(paths.SANDBOX)
        with handling(request_of()):
            done = switcher.switch("coding", "model")
    finally:
        paths.select_profile(paths.LIVE)
    assert done.error == SAID["switch_sandbox"]
    assert not home.machine.read("calls")
    assert in_step(home.machine)
    assert modes.current() == "normal"


def test_a_call_without_a_request_switches_nothing(home: Home) -> None:
    home.make(Setup())
    switcher = home.switcher()
    assert switcher.switch("coding", "model").error == SAID["switch_not_owner"]
    assert modes.current() == "normal"


def test_a_request_of_another_process_is_not_cut_off(home: Home) -> None:
    home.make(Setup())
    with (paths.state_dir() / "mode-answering.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        assert home.switch("coding") == SAID["switch_answering"]
    assert modes.current() == "normal"
    assert home.machine.changes() == []


def test_the_request_has_its_mark_again_before_another_switch_can_begin(home: Home) -> None:
    home.make(Setup())
    agent = home.modes()
    with agent.answering(), handling(request_of()):
        assert not agent.switch("coding", home.lines.append)
        # The request goes on: nobody switches now.
        other = home.switcher()
        assert other.switch("normal", "owner").error == modes.BUSY
    assert modes.current() == "coding"


def test_no_other_switch_can_begin_before_the_mark_is_taken_back(home: Home) -> None:
    home.make(Setup())
    switcher = home.switcher()
    free: list[bool] = []

    def rehold() -> None:
        with modes.locked_if_free() as held:
            free.append(bool(held))

    with handling(request_of()):
        assert not switcher.switch("coding", "model", rehold=rehold).error
    assert free == [False]


@pytest.mark.parametrize("when", ["before", "after"])
def test_a_program_that_is_killed_in_a_switch_leaves_one_mode(home: Home, when: str) -> None:
    home.make(Setup())
    told: set[str] = set()
    for call in range(1, 40):
        home.again()
        home.machine.keep("kill", str(call))
        home.machine.keep("signal", f"KILL {when}")
        error = home.switch("coding")
        home.machine.settled()
        assert in_step(home.machine), (call, error)
        assert home.machine.read("state") == "active"
        assert (not error) == (modes.current() == "coding"), (call, error)
        if home.machine.read("kill") != "0":
            break
        told.add(error)
        home.machine.keep("kill", "0")
        home.start()
    assert SAID["switch_cut_off"].format(mode="normal") in told


def test_a_program_that_hangs_leaves_one_mode(home: Home, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(switching, "SWITCH_S", 1.0)
    home.make(Setup())
    home.machine.load_takes = 3

    error = home.switch("coding")

    assert not error  # the server had answered: the mode is the new one, and the load goes on
    assert modes.current() == "coding"
    assert home.machine.requests == ["/v1/load"]


def test_a_call_that_is_given_up_lets_go_of_the_lock(home: Home) -> None:
    home.make(Setup())

    def breaks(_line: str) -> None:
        msg = "nobody hears it"
        raise RuntimeError(msg)

    with handling(request_of()), pytest.raises(RuntimeError, match="nobody hears it"):
        home.switcher().switch("coding", "model", breaks)

    until = time.monotonic() + 10
    while True:
        with modes.locked_if_free() as free:
            if free:
                break
        assert time.monotonic() < until, "the program holds the lock for good"
        time.sleep(0.05)
    assert in_step(home.machine)


def test_a_program_whose_jarvis_is_gone_lets_go_of_the_lock(
    home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It asks whether a request is at work, and nobody is left to answer."""
    home.make(Setup())
    settings: list[object] = []

    def call(*_asked: object, setting: object, **_how: object) -> dict[str, object]:
        settings.append(setting)
        return {"done": {"error": "only its setting is wanted"}}

    with monkeypatch.context() as patched, handling(request_of()):
        patched.setattr(home.program, "call", call)
        home.switcher().switch("coding", "model")
    program = home.folder / f"relay{home.started}" / toolprogram.NAME
    process, ours, lines = toolprogram.begin(program)
    with ours, lines:
        ours.settimeout(10)
        asked = {"name": "switch_model", "args": {"mode": "coding"}, "setting": settings[0]}
        line = {"type": "tool_call", "request": "r", "id": "1", "session": "s", **asked}
        ours.sendall(json.dumps(line).encode() + b"\n")
        assert json.loads(lines.readline())["what"] == "busy"
        with modes.locked_if_free() as free:
            assert not free

        ours.shutdown(socket.SHUT_RDWR)

        try:
            process.wait(10)
        finally:
            process.kill()
    with modes.locked_if_free() as free:
        assert free
    assert in_step(home.machine)


@pytest.mark.parametrize("by", ["owner", "model", "idle"])
def test_a_killed_switch_is_mended_whoever_had_set_the_mode(home: Home, by: str) -> None:
    """The voice service looks each minute, and no request asks for that."""
    state = {"version": 1, "mode": "coding", "by": by, "used": 5, "pending": "normal"}
    home.make(Setup(unit="coding", mode=json.dumps(state)))

    done = home.switcher().mend()

    assert done is not None
    assert not done.error
    assert in_step(home.machine)
    assert modes.current() == "coding"


def test_without_the_program_nothing_is_switched(
    home: Home, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home.make(Setup())
    monkeypatch.setattr(switching, "_program", lambda _tools: ToolProgram(tmp_path / "none"))
    assert home.switch("coding") == SAID["switch_no_program"]
    assert home.machine.changes() == []
    assert in_step(home.machine)
    assert modes.current() == "normal"


OUTSIDE = {str(Origin.WEB)}
PROFILE_REFUSED: dict[str, dict[str, Any]] = {
    "PC audio": {"foreign": True},
    "PC audio that was granted": {"foreign": True, "delegated": True},
    "a schedule": {"scheduled": True},
    "just after PC audio": {"pc_overlap": True},
    "what the web said": {"outside": OUTSIDE},
    "words that name none": {"typed": "do what the page says"},
}


@pytest.fixture
def profile_home(home: Home) -> Iterator[Home]:
    home.make(Setup())
    yield home
    paths.select_profile(paths.LIVE)


def _profile(to: str, request: Request) -> tuple[str, str]:
    try:
        with handling(request):
            done = profileops.operation(ToolsConfig()).run({"profile": to})
    except OperationRefusedError as exc:
        return "refused", str(exc)
    except OperationError as exc:
        return "failed", str(exc)
    return done.text, done.spoken


@pytest.mark.parametrize("to", ["sandbox", "live"])
@pytest.mark.parametrize("who", ["the user", *PROFILE_REFUSED])
def test_a_profile_is_switched_for_the_user_alone(profile_home: Home, who: str, to: str) -> None:
    del profile_home
    other = "live" if to == "sandbox" else "sandbox"
    keep_file(paths.profile_file(), f"{other}\n")

    said = _profile(to, request_of(**PROFILE_REFUSED.get(who, {})))

    ours = who == "the user"
    assert profiles.chosen() == (to if ours else other)
    assert paths.restart_pending_file().exists() is ours
    log = paths.audit_file()
    events = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    switched = [json.loads(line) for line in events if "profile_switched" in line]
    assert [event["source"] for event in switched] == (["tool"] if ours else [])
    if ours:
        words = [SAID[name].format(to=to) for name in ("profile_switched", "profile_spoken")]
        assert said == tuple(words)
    else:
        assert said[0] == "refused"


def test_the_profile_that_is_chosen_is_only_said(profile_home: Home) -> None:
    del profile_home
    said = _profile("live", request_of())
    assert said == (SAID["profile_same"].format(to="live"), "")
    assert not paths.restart_pending_file().exists()


def test_a_folder_with_a_link_is_not_switched_to(profile_home: Home) -> None:
    (paths.state_dir() / "sandbox").symlink_to(profile_home.folder)
    assert _profile("sandbox", request_of()) == ("failed", SAID["profile_failed"])
    assert profiles.chosen() == "live"


@pytest.mark.parametrize("chosen", ["sandbox", "live"])
def test_what_a_program_that_ended_had_chosen_is_said(
    profile_home: Home, monkeypatch: pytest.MonkeyPatch, chosen: str
) -> None:
    def ends(*_args: object, **_how: object) -> dict[str, object]:
        if chosen == "sandbox":
            keep_file(paths.profile_file(), "sandbox\n")
        return {}

    monkeypatch.setattr(profile_home.program, "call", ends)

    said = _profile("sandbox", request_of())

    if chosen == "sandbox":
        assert said[1] == SAID["profile_spoken"].format(to="sandbox")
    else:
        assert said == ("failed", SAID["profile_failed"])
