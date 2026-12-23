# SPDX-FileCopyrightText: 2026 Jarvis contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""A model server that was turned off stays off, whatever restarts the voice service."""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import threading
from dataclasses import replace
from operator import itemgetter
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal

import httpx
import pytest

from jarvis import config, paths
from jarvis.agent import Agent, Hooks
from jarvis.audit import AuditLog
from jarvis.config import ChatConfig, Config, ModelConfig
from jarvis.model import StrataModel
from jarvis.operations import Registry
from jarvis_host import acp, app, services
from jarvis_host.app import SetupError, no_action_operation
from jarvis_host.cli import frontends, main
from jarvis_host.cli import run as cli_run
from jarvis_host.cli.units import KeptUnit, StrataUnits, restart_if_running
from jarvis_host.strataguard import Keeper, UnitState

if TYPE_CHECKING:
    from collections.abc import Callable

ROOT = Path(__file__).resolve().parent.parent
VOICE, MODEL, SPEECH = services.JARVIS_UNIT, services.STRATA_UNIT, services.SPEECH_UNIT
TRIED = "378055126592"  # when systemd last checked the unit's conditions


class _Systemd:
    """Stands for systemd as a trial showed it: a restart brings up what the voice unit wants."""

    def __init__(self, *running: str) -> None:
        super().__init__()
        # Before the test puts this in its place.
        self._run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run
        self.running = set(running)
        self.shown = {"LoadState": "loaded", "ActiveState": "inactive", "Result": "success"}
        self.asked: list[tuple[str, ...]] = []

    def __call__(self, args: list[str], **how: object) -> subprocess.CompletedProcess[str]:
        """Answer one `systemctl --user` command; another program is run as it is."""
        if args[0] != "systemctl":  # the Rust engine is asked for its version, say
            return self._run(args, **how)
        assert args[1] == "--user"
        self.asked.append(tuple(args[2:]))
        out = ""
        units = [arg for arg in args[2:] if arg.endswith(".service")]
        if "is-active" in args:
            out = "active" if units[0] in self.running else "inactive"
        elif "show" in args:
            out = "\n".join(f"{name}={value}" for name, value in self.shown.items())
        elif "restart" in args or "start" in args:
            alone = "--job-mode=ignore-requirements" in args
            self.running |= {*units, *([] if alone or VOICE not in units else [MODEL, SPEECH])}
        return subprocess.CompletedProcess(args, 0, out, "")


@pytest.fixture
def systemd(monkeypatch: pytest.MonkeyPatch) -> _Systemd:
    stand_in = _Systemd(VOICE, SPEECH)
    monkeypatch.setattr(subprocess, "run", stand_in)
    config.save(Config())
    return stand_in


def _restarts(systemd: _Systemd) -> list[tuple[str, ...]]:
    return [args for args in systemd.asked if "restart" in args]


CHANGES = [
    ["tools", "web_search", "off"],
    ["pc-audio", "--authority", "on"],
    ["pc-audio", "--apps", "firefox"],
    ["wake", "--words", "hey_jarvis"],
    ["language", "add", "fr"],
    ["profile", "sandbox"],
]


@pytest.mark.parametrize("change", CHANGES, ids=" ".join)
def test_a_changed_setting_leaves_a_model_that_was_off_alone(
    systemd: _Systemd, change: list[str]
) -> None:
    assert main(change) == 0

    assert _restarts(systemd) == [("restart", VOICE, "--job-mode=ignore-requirements")]
    assert systemd.running == {VOICE, SPEECH}


@pytest.mark.parametrize("change", CHANGES, ids=" ".join)
def test_a_changed_setting_restarts_as_before_while_the_model_runs(
    systemd: _Systemd, change: list[str]
) -> None:
    systemd.running.add(MODEL)

    assert main(change) == 0

    assert _restarts(systemd) == [("restart", VOICE)]


CASES = json.loads(
    (ROOT / "contracts" / "cases" / "voice-restarts.json").read_text(encoding="utf-8")
)


@pytest.mark.parametrize("case", CASES["cases"], ids=itemgetter("about"))
def test_a_restart_for_a_setting_asks_systemd_what_the_shared_cases_say(
    monkeypatch: pytest.MonkeyPatch, case: dict[str, Any]
) -> None:
    calls: list[str] = []

    def run(args: list[str], **_how: object) -> subprocess.CompletedProcess[str]:
        calls.append(" ".join(args[2:]))
        failed = "restart" in args and case.get("fails", False)
        out = case["units"].get(args[-1], "") if "is-active" in args else ""
        return subprocess.CompletedProcess(args, int(failed), out, "")

    monkeypatch.setattr(subprocess, "run", run)

    assert restart_if_running(no_block=case.get("at_once", False)) is case["restarted"]
    assert calls == case["calls"]


def test_a_changed_setting_starts_nothing_while_the_voice_service_is_off(systemd: _Systemd) -> None:
    systemd.running.clear()

    assert main(["wake", "--words", "hey_jarvis"]) == 0

    assert systemd.running == set()


def test_a_setting_changed_in_the_chat_leaves_a_model_that_was_off_alone(
    systemd: _Systemd, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli_run, "PENDING_CHECK_S", 0.01)
    monkeypatch.setattr(cli_run, "RESTART_WAIT_S", 0.0)
    note = paths.restart_pending_file()
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("x", encoding="utf-8")
    stop = threading.Event()
    watch = threading.Thread(
        target=cli_run.restart_when_pending, args=(SimpleNamespace(state="idle"), stop), daemon=True
    )
    watch.start()
    for _ in range(500):
        if not note.exists():
            break
        threading.Event().wait(0.01)
    stop.set()
    watch.join(5)

    job = ("--no-block", "restart", VOICE, "--job-mode=ignore-requirements")
    assert _restarts(systemd) == [job]
    assert systemd.running == {VOICE, SPEECH}


# --- the voice service's own look at the model server ----------------------------------------


@pytest.mark.parametrize(
    ("checked", "met", "starts"),
    [
        ("0", "no", False),  # nobody started it, or systemd forgot it while nothing needed it
        (TRIED, "yes", False),  # somebody stopped it
        (TRIED, "no", True),  # its memory check skipped the start
    ],
)
def test_the_voice_service_starts_only_a_model_server_whose_start_was_skipped(
    systemd: _Systemd, checked: str, met: str, starts: bool
) -> None:
    systemd.shown |= {"ConditionTimestampMonotonic": checked, "ConditionResult": met}
    unit = KeptUnit(MODEL)
    keeper = Keeper(
        unit,
        tell=pytest.fail,
        audit=AuditLog(None),
        lock=lambda: contextlib.nullcontext(True),
        clock=lambda: 1.0,
    )

    assert StrataUnits.turned_off() is not starts

    keeper.check()

    assert (MODEL in systemd.running) is starts
    assert unit.state() == UnitState("inactive", "success", condition=not starts)


# --- what is said ----------------------------------------------------------------------------


def _model(naps: list[float]) -> StrataModel:
    """Return a client of a model server that is down."""

    def refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    moments = iter(range(1000))
    return StrataModel(
        ModelConfig(base_url=Config().model_base_url()),
        "key",
        transport=httpx.MockTransport(refused),
        sleep=naps.append,
        clock=lambda: float(next(moments)),
    )


def _reply(naps: list[float]) -> str:
    model = replace(_model(naps), server_off=StrataUnits.turned_off)
    agent = Agent(model, Registry([no_action_operation()]), "system", AuditLog(None), {})
    spoken: list[str] = []
    reply = agent.handle("hi", Hooks(speak=spoken.append))
    assert spoken == [reply]
    return reply


def test_a_request_with_the_model_off_is_told_so_at_once_and_starts_nothing(
    systemd: _Systemd,
) -> None:
    systemd.shown |= {"ConditionTimestampMonotonic": TRIED, "ConditionResult": "yes"}
    naps: list[float] = []

    reply = _reply(naps)

    assert reply == "My model is turned off, so I can't answer. Run jarvisctl start to turn it on."
    assert naps == []
    assert systemd.running == {VOICE, SPEECH}


@pytest.mark.parametrize("state", ["activating", "failed"])
def test_a_model_server_that_comes_back_by_itself_is_not_called_off(
    systemd: _Systemd, state: str
) -> None:
    systemd.shown["ActiveState"] = state
    naps: list[float] = []

    assert _reply(naps) == "My model isn't answering right now."
    assert naps


# --- who is told -----------------------------------------------------------------------------


@pytest.fixture
def asked(systemd: _Systemd, monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """Return what each Jarvis that is built asks to know whether the model was turned off."""
    del systemd
    found: list[object] = []

    def build(_config: Config, **given: object) -> SimpleNamespace:
        found.append(given.get("model_off"))
        agent = SimpleNamespace(
            handle=lambda *_args, **_more: "Done.",
            memory=SimpleNamespace(adopt=lambda _memory: None),
        )
        return SimpleNamespace(agent=agent, todos=None)

    monkeypatch.setattr(frontends, "build", build)
    return found


def test_a_typed_question_asks_whether_the_model_was_turned_off(
    asked: list[object], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO())

    assert main(["-p", "hi"]) == 0

    assert asked == [StrataUnits.turned_off]


@pytest.mark.parametrize(
    ("options", "changed", "built"),
    [([], False, 1), (["--coding"], False, 1), (["--coding"], True, 2)],
)
def test_an_editor_s_conversation_asks_whether_the_model_was_turned_off(
    asked: list[object],
    monkeypatch: pytest.MonkeyPatch,
    options: list[str],
    built: int,
    *,
    changed: bool,
) -> None:
    """Also once it is built anew because the settings changed."""

    def serve(
        _source: object, _out: object, make: Callable[[str], acp.AgentSession], **_more: object
    ) -> int:
        session = make("s1")
        if changed:
            config.save(Config(chat=ChatConfig(max_steps=7)))
        session.handle("hi", Hooks())
        return 0

    monkeypatch.setattr(frontends, "_claim_stdio", lambda: (io.StringIO(), io.StringIO()))
    monkeypatch.setattr(frontends.acp, "serve", serve)

    assert main(["acp", *options]) == 0
    assert asked == [StrataUnits.turned_off] * built


@pytest.mark.usefixtures("systemd")
def test_the_voice_service_asks_whether_the_model_was_turned_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    found: list[object] = []

    def build(_config: Config, **given: object) -> None:
        found.append(given.get("model_off"))
        msg = "far enough"
        raise SetupError(msg)

    monkeypatch.setattr(cli_run, "build", build)

    assert main(["run"]) == 2
    assert found == [StrataUnits.turned_off]


@pytest.mark.parametrize("far", [True, False])
def test_only_a_model_server_on_this_computer_is_asked_about(
    monkeypatch: pytest.MonkeyPatch, *, far: bool
) -> None:
    def model(cfg: Config) -> tuple[Config, str, StrataModel]:
        return cfg, "key", replace(_model([]), remote=far)

    monkeypatch.setattr(app, "_agent_model", model)

    jarvis = app.build(Config(), via="ask", model_off=StrataUnits.turned_off)

    assert (jarvis.model.server_off is None) is far


@pytest.mark.parametrize("mode", ["coding", "normal"])
def test_a_request_in_either_mode_can_say_that_the_model_is_off(
    monkeypatch: pytest.MonkeyPatch, mode: Literal["coding", "normal"]
) -> None:
    client = _model([])
    monkeypatch.setattr(app, "_agent_model", lambda cfg: (cfg, "key", client))
    monkeypatch.setattr(app, "strata_model", lambda _cfg, _key: client)

    jarvis = app.build(Config(), via="acp", mode=mode, model_off=lambda: True)

    assert jarvis.modes is not None
    served = jarvis.modes.setup(mode).model
    assert isinstance(served, StrataModel)
    assert served.server_off is not None
    assert served.server_off()
