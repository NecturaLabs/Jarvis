"""The rest of the sandbox review (#116, ADR 0043): the shared model server, a stranded switch,
links in the sandbox's folders, and announcements that cross from one profile to the other.
"""

import argparse
import json
import socket
import threading
from contextlib import contextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from scripted_model import ScriptedModel, call, say

from jarvis import config, paths, profiles
from jarvis.agent import Hooks
from jarvis.config import AgentConfig, Config, ToolsConfig
from jarvis.secretfile import ensure_api_key
from jarvis_host import announce, control
from jarvis_host.app import build, files_boundary, strata_key_file
from jarvis_host.cli import frontends as cli_frontends
from jarvis_host.cli import lifecycle as cli_lifecycle
from jarvis_host.cli import main
from jarvis_host.cli import profile as cli_profile
from jarvis_host.cli import run as cli_run
from jarvis_host.cli import status as cli_status
from jarvis_host.services import JARVIS_UNIT, STRATA_UNIT

if TYPE_CHECKING:
    from collections.abc import Generator, Iterator
    from pathlib import Path


PYTHON = AgentConfig(engine="python")  # the engine is no part of what these tests are about
GATE = ToolsConfig(gate="python")  # without its program the gate in Rust refuses every call


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - `main` selects the profile, and it must not outlive the test
def _live_after() -> Iterator[None]:
    yield
    paths.select_profile(paths.LIVE)


@pytest.fixture
def sandbox() -> Iterator[None]:
    """Run the test in the sandbox, as a service restarted after a switch does."""
    ensure_api_key(strata_key_file())
    profiles.switch(paths.SANDBOX, source="test")
    profiles.start_process()
    yield
    paths.select_profile(paths.LIVE)


@pytest.fixture
def restarts(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Fake the voice service's restart; the list holds one entry for each one asked for."""
    asked: list[bool] = []
    monkeypatch.setattr(cli_profile, "restart_if_running", lambda: asked.append(True) or True)
    return asked


# --- #8: the sandbox never manages the model server it shares -----------------------------------


def _record(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    calls: list[tuple[str, ...]] = []

    def systemctl(*args: str) -> int:
        calls.append(args)
        return 0

    monkeypatch.setattr(cli_lifecycle, "systemctl", systemctl)
    monkeypatch.setattr(cli_lifecycle, "unit_state", lambda _unit: "inactive")
    monkeypatch.setattr(cli_lifecycle, "reset_failed", lambda *_units: None)
    return calls


def test_in_the_sandbox_stop_stops_the_voice_service_and_leaves_the_model_server(
    sandbox: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    del sandbox
    calls = _record(monkeypatch)

    assert cli_lifecycle.cmd_stop(argparse.Namespace()) == 0

    assert calls == [("stop", JARVIS_UNIT)]


def test_in_live_stop_still_stops_both(monkeypatch: pytest.MonkeyPatch) -> None:
    config.save(Config())
    calls = _record(monkeypatch)

    assert cli_lifecycle.cmd_stop(argparse.Namespace()) == 0

    assert calls == [("stop", JARVIS_UNIT, STRATA_UNIT)]


def test_in_the_sandbox_restart_restarts_the_voice_service_and_writes_nothing_of_the_server(
    sandbox: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    del sandbox
    calls = _record(monkeypatch)

    def refreshed() -> None:
        msg = "the sandbox's restart rewrote the shared model server's profile"
        raise AssertionError(msg)

    monkeypatch.setattr(cli_lifecycle, "_refresh_strata", refreshed)

    assert cli_lifecycle.cmd_restart(argparse.Namespace()) == 0

    assert calls == [("restart", JARVIS_UNIT)]


def test_in_the_sandbox_the_chat_and_acp_cannot_switch_the_model_server_mode(
    sandbox: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    del sandbox

    def switcher(*_args: object, **_known: object) -> None:
        msg = "the sandbox reached the model server's mode switch"
        raise AssertionError(msg)

    monkeypatch.setattr(cli_status, "_switcher", switcher)
    said: list[str] = []

    line = cli_status.switch_model(Config(), "coding", said.append, "chat")

    assert "shares the model server" in line
    assert said == []


def test_in_the_sandbox_no_front_end_offers_coding_mode(sandbox: None) -> None:
    del sandbox
    cfg = Config()

    assert [c.id for c in cli_frontends.acp_models(cfg, coding_first=True)] == ["normal"]


def test_in_live_the_front_ends_still_offer_both_modes() -> None:
    config.save(Config())

    assert next(iter(cli_frontends.acp_models(Config(), coding_first=True))).id == "coding"


def test_in_the_sandbox_a_coding_acp_session_is_a_normal_one(
    sandbox: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    del sandbox
    config.save(Config())
    made: dict[str, Any] = {}

    def serve(*_args: object, **known: object) -> int:
        made.update(known)
        made["args"] = _args
        return 0

    monkeypatch.setattr(cli_frontends.acp, "serve", serve)
    monkeypatch.setattr(cli_frontends, "_claim_stdio", lambda: (None, None))
    monkeypatch.setattr(cli_frontends, "setup_logging", lambda _name: None)
    sessions: list[str] = []
    monkeypatch.setattr(
        cli_frontends,
        "_NormalSession",
        lambda _cfg, _sid: sessions.append("normal") or SimpleNamespace(),
    )
    monkeypatch.setattr(
        cli_frontends,
        "_CodingSession",
        lambda *_a: sessions.append("coding") or SimpleNamespace(),
    )

    cli_frontends.cmd_acp(argparse.Namespace(coding=True))
    make = made["args"][2]
    make("one")
    make("two", "coding")

    assert sessions == ["normal", "normal"]
    assert [c.id for c in made["models"]] == ["normal"]


# --- #7: a switch that never finished is finished ------------------------------------------------


def test_the_voice_service_restarts_into_the_choice_it_has_not_followed_with_no_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    restarts: list[bool] = []
    monkeypatch.setattr(
        cli_run, "restart_if_running", lambda **_known: restarts.append(True) or True
    )
    monkeypatch.setattr(cli_run, "PENDING_CHECK_S", 0.01)
    ensure_api_key(strata_key_file())
    profiles.switch(paths.SANDBOX, source="test")  # this process still runs in live
    paths.restart_pending_file().unlink(missing_ok=True)  # the note was never written
    stop = threading.Event()
    idle = SimpleNamespace(state="idle")
    watcher = threading.Thread(target=cli_run.restart_when_pending, args=(idle, stop))
    watcher.start()
    try:
        for _ in range(300):
            if restarts:
                break
            threading.Event().wait(0.01)
    finally:
        stop.set()
        watcher.join(5)

    assert restarts == [True]


def test_asking_again_for_the_choice_finishes_a_switch_the_service_has_not_followed(
    restarts: list[bool], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["profile", "sandbox"]) == 0
    assert restarts == [True]
    capsys.readouterr()
    monkeypatch.setattr(cli_profile.control, "send", lambda _cmd: {"ok": True, "profile": "live"})

    assert main(["profile", "sandbox"]) == 0  # the same choice: the service still runs live

    assert restarts == [True, True]


def test_a_note_that_cannot_be_written_is_said_and_asking_again_retries(
    restarts: list[bool], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    @contextmanager
    def busy() -> Generator[bool]:
        yield False

    real = cli_profile.write_atomic

    def failing(*_args: object, **_known: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(cli_profile.modes, "voice_idle", busy)
    monkeypatch.setattr(cli_profile, "write_atomic", failing)
    assert main(["profile", "sandbox"]) == 1
    assert "run this again" in capsys.readouterr().err
    assert profiles.chosen() == paths.SANDBOX  # chosen, and the service follows it by itself

    monkeypatch.setattr(cli_profile, "write_atomic", real)
    monkeypatch.setattr(cli_profile.modes, "voice_idle", _idle)
    monkeypatch.setattr(cli_profile.control, "send", lambda _cmd: {"ok": True, "profile": "live"})
    assert main(["profile", "sandbox"]) == 0
    assert restarts == [True]


@contextmanager
def _idle() -> Generator[bool]:
    yield True


def test_env_with_no_name_says_when_the_running_service_has_not_followed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], restarts: list[bool]
) -> None:
    del restarts
    main(["profile", "sandbox"])
    capsys.readouterr()
    monkeypatch.setattr(cli_profile.control, "send", lambda _cmd: {"ok": True, "profile": "live"})

    assert main(["profile"]) == 0

    assert "has not switched from live yet" in capsys.readouterr().out


# --- #4: no link in the sandbox's folders --------------------------------------------------------


def _live_folders() -> tuple[Path, Path]:
    live_config, live_state = paths.live_config_dir(), paths.live_state_dir()
    live_config.mkdir(parents=True, exist_ok=True)
    live_state.mkdir(parents=True, exist_ok=True)
    return live_config, live_state


@pytest.mark.parametrize("which", ["config", "state"])
def test_a_sandbox_root_that_is_a_link_to_live_is_refused(which: str) -> None:
    live_config, live_state = _live_folders()
    (live_state / "memory.sqlite").write_bytes(b"live")
    target = live_config if which == "config" else live_state
    root = paths.sandbox_config_dir() if which == "config" else paths.sandbox_state_dir()
    root.symlink_to(target, target_is_directory=True)
    ensure_api_key(strata_key_file())

    with pytest.raises(profiles.SandboxLinkError, match="is a link"):
        profiles.switch(paths.SANDBOX, source="test")

    assert profiles.chosen() == paths.LIVE
    assert (live_state / "memory.sqlite").read_bytes() == b"live"


def test_a_link_to_a_file_of_lives_inside_the_sandbox_is_refused() -> None:
    _live_folders()
    ensure_api_key(strata_key_file())
    profiles.switch(paths.SANDBOX, source="test")
    paths.select_profile(paths.LIVE)
    (paths.live_state_dir() / "memory.sqlite").write_bytes(b"live")
    (paths.sandbox_state_dir() / "memory.sqlite").symlink_to(
        paths.live_state_dir() / "memory.sqlite"
    )

    with pytest.raises(profiles.SandboxLinkError):
        profiles.provision()


def test_a_link_made_after_the_switch_sends_the_next_process_back_to_live(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _live_folders()
    ensure_api_key(strata_key_file())
    profiles.switch(paths.SANDBOX, source="test")
    (paths.live_state_dir() / "notes.json").write_text("{}", encoding="utf-8")
    (paths.sandbox_state_dir() / "notes.json").symlink_to(paths.live_state_dir() / "notes.json")

    said = profiles.start_process()

    assert paths.profile() == paths.LIVE
    assert profiles.chosen() == paths.LIVE
    assert "is a link" in said
    assert "runs in live" in said
    capsys.readouterr()


def test_the_command_line_says_why_it_left_the_sandbox(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _live_folders()
    ensure_api_key(strata_key_file())
    profiles.switch(paths.SANDBOX, source="test")
    (paths.live_state_dir() / "notes.json").write_text("{}", encoding="utf-8")
    (paths.sandbox_state_dir() / "notes.json").symlink_to(paths.live_state_dir() / "notes.json")

    assert main(["profile"]) == 0

    captured = capsys.readouterr()
    assert "is a link" in captured.err
    assert captured.out == "profile: live\n"


def test_a_sandbox_without_links_starts_as_before(sandbox: None) -> None:
    del sandbox

    assert paths.profile() == paths.SANDBOX
    assert profiles.linked(paths.sandbox_state_dir()) is None


def test_read_jarvis_file_reads_nothing_of_lives_through_a_link_in_the_sandbox(
    sandbox: None,
) -> None:
    del sandbox
    paths.live_config_dir().mkdir(parents=True, exist_ok=True)
    live_file = paths.live_config_dir() / "config.toml"
    live_file.write_text('[persona]\nname = "LiveSecretName"\n', encoding="utf-8")
    paths.config_file().symlink_to(live_file)  # made after the process started
    jarvis = build(Config(agent=PYTHON, tools=GATE), via="acp")
    model = ScriptedModel([call("read_jarvis_file", {"file": "config"}), say("Done.")])
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(jarvis.agent, "_model", model)
        jarvis.agent.handle("show my config", Hooks())

    told = "\n".join(str(m["content"]) for m in model.seen[-1] if m["role"] == "tool")
    assert "LiveSecretName" not in told


def test_the_sandbox_reads_its_own_config_with_read_jarvis_file(sandbox: None) -> None:
    del sandbox
    paths.config_file().write_text('[persona]\nname = "BoxName"\n', encoding="utf-8")
    jarvis = build(Config(agent=PYTHON, tools=GATE), via="acp")
    model = ScriptedModel([call("read_jarvis_file", {"file": "config"}), say("Done.")])
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(jarvis.agent, "_model", model)
        jarvis.agent.handle("show my config", Hooks())

    told = "\n".join(str(m["content"]) for m in model.seen[-1] if m["role"] == "tool")
    assert "BoxName" in told


def test_the_boundary_still_protects_lives_folders_from_the_sandbox(sandbox: None) -> None:
    del sandbox

    assert {paths.live_state_dir(), paths.live_config_dir()} <= set(
        files_boundary(Config()).protected
    )


# --- #5: announcements stay in their own profile ---------------------------------------------


def _ask(server: control.ControlServer, request: dict[str, object]) -> dict[str, Any]:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(5.0)
        conn.connect(str(server.path))
        conn.sendall(json.dumps(request).encode() + b"\n")
        data = b""
        while b"\n" not in data:
            chunk = conn.recv(4096)
            if not chunk:
                break
            data += chunk
    return json.loads(data.split(b"\n", 1)[0])


@pytest.mark.parametrize(("running", "asked"), [("live", "sandbox"), ("sandbox", "live")])
def test_a_subscriber_of_the_other_environment_is_refused_and_gets_nothing(
    running: str, asked: str
) -> None:
    ensure_api_key(strata_key_file())
    if running == "sandbox":
        profiles.switch(paths.SANDBOX, source="test")
        profiles.start_process()
    hub = announce.Hub()
    server = control.ControlServer(lambda _command: {}, hub=hub)
    server.start()
    try:
        answer = _ask(server, {"command": "subscribe", "profile": asked})

        assert answer["ok"] is False
        assert running in answer["error"]
        hub.publish("Reminder: tea", announce.REMINDER)
        assert not hub.subscribers()
    finally:
        server.close()


@pytest.mark.parametrize("running", ["live", "sandbox"])
def test_a_subscriber_of_the_same_environment_gets_the_announcements(running: str) -> None:
    ensure_api_key(strata_key_file())
    if running == "sandbox":
        profiles.switch(paths.SANDBOX, source="test")
        profiles.start_process()
    hub = announce.Hub()
    server = control.ControlServer(lambda _command: {}, hub=hub)
    server.start()
    try:
        feed = control.subscribe(server.path, timeout=5.0)
        assert feed is not None
        hub.publish("Reminder: tea", announce.REMINDER)
        assert next(feed).text == "Reminder: tea"
        feed.close()
    finally:
        server.close()


pytestmark = pytest.mark.usefixtures("host_namespace")
