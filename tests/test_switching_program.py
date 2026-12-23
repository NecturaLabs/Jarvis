"""The model's `switch_model` and `switch_profile`, made by `jarvis-tools` as Python makes them.

`JARVIS_TOOLS_RELAYED` names the program's test build (`host-rs/tools/examples/relayed.rs`).
"""

from __future__ import annotations

import fcntl
import json
import os
import random
import re
import shutil
import socket
import subprocess
import time
from typing import TYPE_CHECKING, Any, Never

import pytest
from rust_relay import RELAYED, Nowhere, Relay
from switching_setups import RUNS, Machine, Setup, in_step, made_up, run_as_systemctl

from jarvis import config, contract, paths, profiles
from jarvis.audit import AuditLog
from jarvis.operations import OperationError, OperationRefusedError, Request, handling
from jarvis.policy import Origin
from jarvis_host import modes, profileops, ramguard, rustswitching, services, toolprogram
from jarvis_host.agentmodes import AgentModes
from jarvis_host.cli.common import strata_client
from jarvis_host.cli.units import StrataUnits

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator
    from pathlib import Path


pytestmark = pytest.mark.skipif(not RELAYED, reason="needs the test build of jarvis-tools")

SEED = int(os.environ.get("JARVIS_SWITCHING_SEED", "1"))
CASES = int(os.environ.get("JARVIS_SWITCHING_CASES", "40"))
SAID: dict[str, str] = contract.SERVICES["said"]


def _request(typed: str = "switch to the sandbox, to live", **about: Any) -> Request:  # ruff: ignore[any-type] - the fields of a request
    fields: dict[str, Any] = {"foreign": False, "typed": typed, **about}
    return Request(**fields)


class Both:
    """One Jarvis whose model switches: by the program, or by Python."""

    def __init__(self, folder: Path, stub: Callable[..., Path]) -> None:
        super().__init__()
        self.folder = folder
        self.machine = Machine(folder / "systemd")
        script = self.machine.script()
        stub("systemctl", script=script)
        self.stand_in = stub("stand-in-for-systemctl", script=script)
        self.started = 0
        self.relay: Relay[Never] | None = None
        self.start()
        self.homes = {
            "config": paths.config_dir(),
            "state": paths.state_dir(),
            "units": services.unit_dir(),
            "systemd": self.machine.folder,
        }
        self.lines: list[str] = []
        self.busy = False

    def start(self) -> None:
        """Start with a new program: one that crashed a few times is not started again."""
        if self.relay is not None:
            self.relay.close()
        self.started += 1
        relay = self.folder / f"relay{self.started}"
        relay.mkdir()
        self.relay = Relay(Nowhere(), relay)
        self.program = self.relay.program

    def close(self) -> None:
        if self.relay is not None:
            self.relay.close()
        self.machine.close()

    def make(self, setup: Setup) -> None:
        for folder in self.homes.values():
            shutil.rmtree(folder, ignore_errors=True)
            folder.mkdir(parents=True)
        self.machine.script()
        (self.folder / "home").mkdir(exist_ok=True)
        setup.make(self.folder / "home", self.machine)
        kept = self.folder / "before"
        shutil.rmtree(kept, ignore_errors=True)
        for name, folder in self.homes.items():
            shutil.copytree(folder, kept / name, symlinks=True)

    def again(self) -> None:
        for name, folder in self.homes.items():
            shutil.rmtree(folder)
            shutil.copytree(self.folder / "before" / name, folder, symlinks=True)
        self.machine.requests.clear()
        self.lines.clear()

    def switcher(self, side: str) -> rustswitching.RustSwitcher:
        """Return what an agent switches with."""
        cfg = config.load()
        switcher = rustswitching.RustSwitcher(
            cfg,
            StrataUnits(),
            strata_client,
            AuditLog(paths.audit_file(), tags={"via": "voice"}, privacy=cfg.privacy),
            busy=lambda: self.busy,
            ram_reason=ramguard.switch_reason,
        )
        switcher.program = self.program if side == "rust" else None
        return switcher

    def modes(self, side: str) -> AgentModes:
        """Return the modes as an agent has them."""
        return AgentModes(
            self.switcher(side), lambda _mode, _chat: pytest.fail("no setup is needed")
        )

    def switch(self, side: str, to: str, request: Request | None = None) -> str:
        """Switch as an agent does during a request, and return what it is told."""
        agent = self.modes(side)
        with agent.answering(), handling(request or _request()):
            return agent.switch(to, self.lines.append)

    def left(self, error: str) -> dict[str, object]:
        """Look at what there is now."""
        files = {
            f"{kind}/{re.sub(r'[.]bad-.*', '.bad', path.name)}": path.read_text(encoding="utf-8")
            for kind in ("config", "state", "units")
            for path in sorted(self.homes[kind].glob("*"))
            if path.is_file()
            and path.suffix not in {".lock", ".jsonl", ".log"}
            and path.name != "mode.json"
        }
        state = modes.read_state()
        events = paths.audit_file()
        told = events.read_text(encoding="utf-8").splitlines() if events.exists() else []
        return {
            "error": re.sub(
                r"\d+(\.\d+)? (GiB|MiB)|(config \S+: ).*", r"\3why", error
            ),  # JSON's own words, and this PC's memory
            "lines": [*self.lines],
            "files": files,
            "state": (state.mode, state.by, state.pending, sorted(state.load_s)),
            "events": [_plain(json.loads(line)) for line in told],
            "changes": self.machine.changes(),
            "server": (self.machine.read("state"), self.machine.serves()),
            "requests": [*self.machine.requests],
        }


def _plain(event: dict[str, object]) -> dict[str, object]:
    return {k: v for k, v in event.items() if k not in {"ts", "seconds", "available", "credit"}}


@pytest.fixture
def both(
    host_namespace: None,
    tmp_path: Path,
    stub_program: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[Both]:
    del host_namespace
    paths.state_dir().mkdir(parents=True, exist_ok=True)
    made = Both(tmp_path, stub_program)
    monkeypatch.setattr(subprocess, "run", run_as_systemctl(made.stand_in))
    yield made
    made.close()


def test_made_up_homes_end_as_in_python(both: Both) -> None:
    for number in range(CASES):
        chance = random.Random(f"tool-{SEED}-{number}")  # ruff: ignore[suspicious-non-cryptographic-random-usage] - made-up homes, the same each time
        setup, to = made_up(chance)
        both.make(setup)
        both.busy = not chance.randrange(8)
        refuses, fails = chance.choice([0, 0, 0, 1]), chance.choice([0, 0, 0, 1, 2])
        ends: list[dict[str, object]] = []
        for side in ("rust", "python"):
            both.again()
            both.machine.keep("fails", str(fails))
            both.machine.refuses_loads = refuses
            ends.append(both.left(both.switch(side, to)))
        rust, python = ends
        assert {k: (v, python[k]) for k, v in rust.items() if v != python[k]} == {}, (setup, to)
        if setup.state not in RUNS and setup.state:
            assert both.machine.read("state") == setup.state  # it starts nothing that is off


REFUSED: dict[str, dict[str, Any]] = {
    "a guest": {"foreign": True},
    "a scheduled request": {"scheduled": True},
    "a guest's scheduled request": {"foreign": True, "scheduled": True},
}


@pytest.mark.parametrize("who", REFUSED)
def test_only_the_user_s_own_request_switches_the_model(both: Both, who: str) -> None:
    both.make(Setup())

    said = both.switch("rust", "coding", _request(**REFUSED[who]))

    assert said == SAID["switch_not_owner"]
    assert not both.machine.read("calls")
    assert modes.current() == "normal"


def test_the_sandbox_never_switches_the_model_it_shares(both: Both) -> None:
    both.make(Setup())
    switcher = both.switcher("rust")
    try:
        paths.select_profile(paths.SANDBOX)
        with handling(_request()):
            done = switcher.switch("coding", "model")
    finally:
        paths.select_profile(paths.LIVE)
    assert done.error == SAID["switch_sandbox"]
    assert not both.machine.read("calls")
    assert in_step(both.machine)
    assert modes.current() == "normal"


def test_a_call_without_a_request_switches_nothing(both: Both) -> None:
    both.make(Setup())
    switcher = both.switcher("rust")
    assert switcher.switch("coding", "model").error == SAID["switch_not_owner"]
    assert modes.current() == "normal"


def test_a_request_of_another_process_is_not_cut_off(both: Both) -> None:
    both.make(Setup())
    with (paths.state_dir() / "mode-answering.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        assert both.switch("rust", "coding") == SAID["switch_answering"]
    assert modes.current() == "normal"
    assert both.machine.changes() == []


def test_the_request_has_its_mark_again_before_another_switch_can_begin(both: Both) -> None:
    both.make(Setup())
    agent = both.modes("rust")
    with agent.answering(), handling(_request()):
        assert not agent.switch("coding", both.lines.append)
        # The request goes on: nobody switches now.
        other = both.switcher("python")
        assert other.switch("normal", "owner").error == modes.BUSY
    assert modes.current() == "coding"


def test_no_other_switch_can_begin_before_the_mark_is_taken_back(both: Both) -> None:
    both.make(Setup())
    switcher = both.switcher("rust")
    free: list[bool] = []

    def rehold() -> None:
        with modes.locked_if_free() as held:
            free.append(bool(held))

    with handling(_request()):
        assert not switcher.switch("coding", "model", rehold=rehold).error
    assert free == [False]


@pytest.mark.parametrize("when", ["before", "after"])
def test_a_program_that_is_killed_in_a_switch_leaves_one_mode(both: Both, when: str) -> None:
    both.make(Setup())
    told: set[str] = set()
    for call in range(1, 40):
        both.again()
        both.machine.keep("kill", str(call))
        both.machine.keep("signal", f"KILL {when}")
        error = both.switch("rust", "coding")
        both.machine.settled()
        assert in_step(both.machine), (call, error)
        assert both.machine.read("state") == "active"
        assert (not error) == (modes.current() == "coding"), (call, error)
        if both.machine.read("kill") != "0":
            break
        told.add(error)
        both.machine.keep("kill", "0")
        both.start()
    assert SAID["switch_cut_off"].format(mode="normal") in told


def test_a_program_that_hangs_leaves_one_mode(both: Both, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rustswitching, "SWITCH_S", 1.0)
    both.make(Setup())
    both.machine.load_takes = 3

    error = both.switch("rust", "coding")

    assert not error  # the server had answered: the mode is the new one, and the load goes on
    assert modes.current() == "coding"
    assert both.machine.requests == ["/v1/load"]


def test_a_call_that_is_given_up_lets_go_of_the_lock(both: Both) -> None:
    both.make(Setup())

    def breaks(_line: str) -> None:
        msg = "nobody hears it"
        raise RuntimeError(msg)

    with handling(_request()), pytest.raises(RuntimeError, match="nobody hears it"):
        both.switcher("rust").switch("coding", "model", breaks)

    until = time.monotonic() + 10
    while True:
        with modes.locked_if_free() as free:
            if free:
                break
        assert time.monotonic() < until, "the program holds the lock for good"
        time.sleep(0.05)
    assert in_step(both.machine)


def test_a_program_whose_jarvis_is_gone_lets_go_of_the_lock(
    both: Both, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It asks whether a request is at work, and nobody is left to answer."""
    both.make(Setup())
    settings: list[object] = []

    def call(*_asked: object, setting: object, **_how: object) -> dict[str, object]:
        settings.append(setting)
        return {"done": {"error": "only its setting is wanted"}}

    with monkeypatch.context() as patched, handling(_request()):
        patched.setattr(both.program, "call", call)
        both.switcher("rust").switch("coding", "model")
    program = both.folder / f"relay{both.started}" / toolprogram.NAME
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
    assert in_step(both.machine)


@pytest.mark.parametrize("by", ["owner", "model", "idle"])
def test_a_killed_switch_is_mended_whoever_had_set_the_mode(both: Both, by: str) -> None:
    """The voice service looks each minute, and no request asks for that."""
    state = {"version": 1, "mode": "coding", "by": by, "used": 5, "pending": "normal"}
    both.make(Setup(unit="coding", mode=json.dumps(state)))

    done = both.switcher("rust").mend()

    assert done is not None
    assert not done.error
    assert in_step(both.machine)
    assert modes.current() == "coding"


def test_without_the_program_python_switches(both: Both, tmp_path: Path) -> None:
    both.make(Setup())
    program = rustswitching.switcher_for(
        config.load().model_copy(
            update={"tools": config.ToolsConfig(switching="rust", program=str(tmp_path / "none"))}
        ),
        StrataUnits(),
        strata_client,
        AuditLog(None),
    )
    assert isinstance(program, rustswitching.RustSwitcher)
    with handling(_request()):
        assert not program.switch("coding", "model").error
    assert in_step(both.machine)
    assert modes.current() == "coding"


def test_what_the_user_or_the_idle_time_switches_is_python_s(both: Both) -> None:
    both.make(Setup())
    both.program.close()
    switcher = both.switcher("rust")
    assert not switcher.switch("coding", "owner").error
    assert both.program.pid == 0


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
def rust_profile(both: Both, monkeypatch: pytest.MonkeyPatch) -> Iterator[Both]:
    monkeypatch.setattr(rustswitching, "_program", lambda _tools: both.program)
    both.make(Setup())
    yield both
    paths.select_profile(paths.LIVE)


def _profile(to: str, side: str, request: Request) -> tuple[str, str]:
    tools = config.ToolsConfig(switching="rust") if side == "rust" else None
    try:
        with handling(request):
            done = profileops.operation(tools).run({"profile": to})
    except OperationRefusedError as exc:
        return "refused", str(exc)
    except OperationError as exc:
        return "failed", str(exc)
    return done.text, done.spoken


@pytest.mark.parametrize("to", ["sandbox", "live"])
@pytest.mark.parametrize("who", ["the user", *PROFILE_REFUSED])
def test_a_profile_is_switched_for_whom_it_is_in_python(
    rust_profile: Both, who: str, to: str
) -> None:
    ends: list[object] = []
    for side in ("rust", "python"):
        rust_profile.again()
        if to == "live":
            profiles.switch("sandbox", source="test")
        said = _profile(to, side, _request(**PROFILE_REFUSED.get(who, {})))
        note = paths.restart_pending_file()
        ends.append((said, profiles.chosen(), note.exists(), rust_profile.left("")))

    assert ends[0] == ends[1]
    assert (profiles.chosen() == to) is (who == "the user")


def test_the_profile_that_is_chosen_is_only_said(rust_profile: Both) -> None:
    del rust_profile
    said = _profile("live", "rust", _request())
    assert said == (SAID["profile_same"].format(to="live"), "")
    assert not paths.restart_pending_file().exists()


def test_a_folder_with_a_link_is_not_switched_to(rust_profile: Both) -> None:
    (paths.state_dir() / "sandbox").symlink_to(rust_profile.folder)
    for side in ("rust", "python"):
        assert _profile("sandbox", side, _request()) == ("failed", SAID["profile_failed"])
        assert profiles.chosen() == "live"


@pytest.mark.parametrize("chosen", ["sandbox", "live"])
def test_what_a_program_that_ended_had_chosen_is_said(
    rust_profile: Both, monkeypatch: pytest.MonkeyPatch, chosen: str
) -> None:
    def ends(*_args: object, **_how: object) -> dict[str, object]:
        if chosen == "sandbox":
            profiles.switch("sandbox", source="tool")
        return {}

    monkeypatch.setattr(rust_profile.program, "call", ends)

    said = _profile("sandbox", "rust", _request())

    if chosen == "sandbox":
        assert said[1] == SAID["profile_spoken"].format(to="sandbox")
    else:
        assert said == ("failed", SAID["profile_failed"])
