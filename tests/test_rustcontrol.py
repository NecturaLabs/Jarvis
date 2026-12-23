"""`pc_volume`, `pc_media` and `pc_power` through the Rust program, seen from Python: one change for
one call (ADR 0072).

A small script stands in for the program, so nothing of this PC is told anything. What the program
itself does is tested in `host-rs`.
"""

import threading
import time
from typing import TYPE_CHECKING, Any, Final

import pytest
from scripted_program import scripts

from jarvis.config import ToolsConfig
from jarvis.operations import (
    OperationError,
    OperationRefusedError,
    OperationStoppedError,
    UncertainOutcomeError,
    request_scope,
)
from jarvis.policy import Origin
from jarvis_host import toolprogram
from jarvis_host.pc import rustdesktop
from jarvis_host.pc.media import MediaOps
from jarvis_host.pc.power import PowerOps
from jarvis_host.pc.rustdesktop import RustMedia, RustPower, RustVolume
from jarvis_host.pc.volume import VolumeOps
from jarvis_host.toolprogram import ToolProgram

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from scripted_program import Make

    from jarvis.operations import Result

    type Act = Callable[[ToolProgram], Result]

FAILED: Final = {
    "kind": "operation",
    "text": "Not now.",
    "note": "",
    "outside": False,
    "open": None,
}
SAID: Final = {"text": "Done.", "spoken": "Yes.", "ok": True, "outside": True, "acted": True}


class PythonDidError(Exception):
    """Python was asked to do it, and would have."""


def _python_did(*_args: object) -> None:
    raise PythonDidError


@pytest.fixture
def program(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Make]:
    with scripts(tmp_path, monkeypatch) as make:
        yield make


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - so that no test reaches this PC
def _python(monkeypatch: pytest.MonkeyPatch) -> None:
    """Have Python say that it was asked, and do nothing."""
    for ops, names in (
        (VolumeOps, ("prepare", "run")),
        (MediaOps, ("prepare", "run")),
        (PowerOps, ("allowed", "set_change")),
    ):
        for name in names:
            monkeypatch.setattr(ops, name, _python_did)


ACTS: Final = pytest.mark.parametrize(
    "act",
    [
        lambda link: RustVolume(link).run({"percent": 40}),
        lambda link: RustMedia(link).run({"action": "next", "players": ["vlc"]}),
        lambda link: RustPower(link).set_change({"action": "restart"}),
        lambda link: RustPower(link).set_change({"action": "cancel"}),
    ],
    ids=["volume", "media", "restart", "cancel"],
)
LOOKS: Final = pytest.mark.parametrize(
    "look",
    [
        lambda link: RustVolume(link).prepare({"delta": 10}),
        lambda link: RustVolume(link).run({}),
        lambda link: RustMedia(link).prepare({"action": "next"}),
        lambda link: RustMedia(link).run({"action": "status"}),
        lambda link: RustPower(link).allowed({"action": "restart"}),
    ],
    ids=["step", "volume", "players", "status", "power"],
)
UNREADABLE: Final = pytest.mark.parametrize(
    "body",
    ["hear(); sys.exit()", "hear(); time.sleep(60)", "reply(hear(), {'failed': {}})"],
)


@ACTS
@UNREADABLE
def test_what_may_have_been_done_is_not_done_again(
    program: Make, monkeypatch: pytest.MonkeyPatch, act: Act, body: str
) -> None:
    monkeypatch.setattr(rustdesktop, "WITHIN_S", dict.fromkeys(rustdesktop.WITHIN_S, 1.0))
    script = program(body)

    with request_scope(foreign=False), pytest.raises(UncertainOutcomeError):
        act(script.link)

    assert len([call for call in script.told if call.get("type") == "tool_call"]) == 1


@LOOKS
@UNREADABLE
def test_python_looks_when_the_program_gives_no_answer(
    program: Make, monkeypatch: pytest.MonkeyPatch, look: Act, body: str
) -> None:
    monkeypatch.setattr(rustdesktop, "WITHIN_S", dict.fromkeys(rustdesktop.WITHIN_S, 1.0))

    with request_scope(foreign=False), pytest.raises(PythonDidError):
        look(program(body).link)


@ACTS
def test_python_does_it_when_the_program_did_not_begin(
    program: Make, tmp_path: Path, act: Act
) -> None:
    for link in (program("reply(hear(), None)").link, ToolProgram(tmp_path / "none")):
        with request_scope(foreign=False), pytest.raises(PythonDidError):
            act(link)


@ACTS
def test_a_request_that_is_cut_short_stops_the_program(program: Make, act: Act) -> None:
    stopped = threading.Event()
    script = program(f"""
        call = hear()
        assert hear()["type"] == "stop"
        reply(call, {{"failed": { ({**FAILED, "kind": "stopped"})!r}}})
    """)
    threading.Timer(0.3, stopped.set).start()

    with (
        request_scope(foreign=False, cancelled=stopped.is_set),
        pytest.raises(OperationStoppedError),
    ):
        act(script.link)


@ACTS
def test_the_program_is_told_until_when_it_may_begin(program: Make, act: Act) -> None:
    script = program(f"reply(hear(), {{'failed': {FAILED!r}}})")
    began = time.clock_gettime(time.CLOCK_BOOTTIME)

    with request_scope(foreign=False), pytest.raises(OperationError, match="Not now"):
        act(script.link)

    call = script.told[-1]
    # Three commands of systemd's take fifteen seconds each at most, and the others five.
    needs = 45 if call["name"] == "pc_power" else 15
    assert 0 < call["setting"]["until"] - began <= rustdesktop.WITHIN_S[call["name"]] - needs


@ACTS
def test_what_came_of_it_is_said(program: Make, act: Act) -> None:
    script = program(f"reply(hear(), {{'done': {SAID!r}}})")

    with request_scope(foreign=False):
        result = act(script.link)

    assert (result.text, result.ok, result.acted) == ("Done.", True, True)
    by_name = script.told[-1]["name"] == "pc_media"  # a player's own word
    assert result.origin is (Origin.PROCESS if by_name else Origin.TOOL_STATUS)


def test_a_change_is_bound_before_it_is_made(program: Make) -> None:
    script = program("""
        reply(hear(), {'done': {'current': 25, 'target': 35}})
        reply(hear(), {'failed': {}})
        reply(hear(), {'done': {'players': ['vlc']}})
        reply(hear(), {'failed': {}})
    """)
    volume, media = RustVolume(script.link), RustMedia(script.link)

    with request_scope(foreign=False):
        step = volume.prepare({"delta": 10})
        with pytest.raises(UncertainOutcomeError) as unheard:
            volume.run(step)
        assert unheard.value.origin is Origin.TOOL_STATUS
        skip = media.prepare({"action": "next", "everything": True})
        with pytest.raises(UncertainOutcomeError) as unheard:
            media.run(skip)
        assert unheard.value.origin is Origin.PROCESS  # it is told with the player's own word

    assert step == {"delta": 10, "current": 25, "target": 35}
    assert skip == {"action": "next", "everything": True, "players": ["vlc"]}
    told = [(call["name"], call["args"]) for call in script.told[-4:]]
    assert told == [
        ("check_volume", {"delta": 10}),
        ("pc_volume", {"target": 35}),
        ("check_media", {"action": "next", "everything": True}),
        ("pc_media", skip),
    ]


def test_power_is_told_whose_request_it_is_and_gets_little_of_the_environment(
    program: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/7")
    monkeypatch.setenv("A_SECRET", "x")
    script = program(f"reply(hear(), {{'failed': {FAILED!r}}})")

    with request_scope(foreign=False, pc_overlap=True), pytest.raises(OperationError):
        RustPower(script.link).allowed({"action": "cancel"})

    setting: dict[str, Any] = script.told[-1]["setting"]
    assert setting["programs"] == "/usr/bin"
    assert setting["caller"]["overlap"] is True
    assert setting["environment"]["XDG_RUNTIME_DIR"] == "/run/user/7"
    assert not {"A_SECRET", "PATH"} & set(setting["environment"])


def test_the_program_is_not_asked_to_change_the_power_for_those_who_may_not(program: Make) -> None:
    script = program("reply(hear(), None)")
    ops = RustPower(script.link)

    for foreign, scheduled, noted in (
        (True, False, ""),
        (False, True, ""),
        (False, False, "closed"),
    ):
        with request_scope(foreign=foreign, delegated=foreign, scheduled=scheduled, noted=noted):
            for ask in (ops.allowed, ops.set_change):
                with pytest.raises(OperationRefusedError):
                    ask({"action": "cancel"})

    assert script.told == []


def test_the_setting_chooses_who_does_it(program: Make, monkeypatch: pytest.MonkeyPatch) -> None:
    link = program("reply(hear(), None)").link
    monkeypatch.setattr(toolprogram, "shared", lambda _path: link)
    chosen = (rustdesktop.volume_ops, rustdesktop.media_ops, rustdesktop.power_ops)

    python = [type(choose(ToolsConfig(desktop="python"))) for choose in chosen]
    rust = [type(choose(ToolsConfig())) for choose in chosen]

    assert python == [VolumeOps, MediaOps, PowerOps]
    assert rust == [RustVolume, RustMedia, RustPower]
