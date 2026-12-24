"""The rest of the sandbox review (#116, ADR 0043): the shared model server, a stranded switch,
links in the sandbox's folders, and announcements that cross from one profile to the other.
"""

import json
import socket
import threading
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from announcement_feed import subscribe
from profile_chosen import choose
from scripted_model import ScriptedModel, call, say
from strata_key import make_key

from jarvis import paths, profiles
from jarvis.agent import Hooks
from jarvis.config import AgentConfig, Config, ToolsConfig
from jarvis_host import announce, control
from jarvis_host.app import build, files_boundary
from jarvis_host.cli import run as cli_run

if TYPE_CHECKING:
    from collections.abc import Iterator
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
    make_key()
    choose(paths.SANDBOX)
    profiles.start_process()
    yield
    paths.select_profile(paths.LIVE)


# --- #8: the sandbox never manages the model server it shares -----------------------------------


# --- #7: a switch that never finished is finished ------------------------------------------------


def test_the_voice_service_restarts_into_the_choice_it_has_not_followed_with_no_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    restarts: list[bool] = []
    monkeypatch.setattr(
        cli_run, "restart_if_running", lambda **_known: restarts.append(True) or True
    )
    monkeypatch.setattr(cli_run, "PENDING_CHECK_S", 0.01)
    make_key()
    choose(paths.SANDBOX)  # this process still runs in live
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


# --- #4: no link in the sandbox's folders --------------------------------------------------------


def _live_folders() -> tuple[Path, Path]:
    live_config, live_state = paths.live_config_dir(), paths.live_state_dir()
    live_config.mkdir(parents=True, exist_ok=True)
    live_state.mkdir(parents=True, exist_ok=True)
    return live_config, live_state


def test_a_link_made_after_the_switch_sends_the_next_process_back_to_live(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _live_folders()
    make_key()
    choose(paths.SANDBOX)
    (paths.live_state_dir() / "notes.json").write_text("{}", encoding="utf-8")
    (paths.sandbox_state_dir() / "notes.json").symlink_to(paths.live_state_dir() / "notes.json")

    said = profiles.start_process()

    assert paths.profile() == paths.LIVE
    assert profiles.chosen() == paths.LIVE
    assert "is a link" in said
    assert "runs in live" in said
    capsys.readouterr()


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
    jarvis = build(Config(agent=PYTHON, tools=GATE), via="ask")
    model = ScriptedModel([call("read_jarvis_file", {"file": "config"}), say("Done.")])
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(jarvis.agent, "_model", model)
        jarvis.agent.handle("show my config", Hooks())

    told = "\n".join(str(m["content"]) for m in model.seen[-1] if m["role"] == "tool")
    assert "LiveSecretName" not in told


def test_the_sandbox_reads_its_own_config_with_read_jarvis_file(
    sandbox: None, with_tools: None
) -> None:
    del sandbox, with_tools
    paths.config_file().write_text('[persona]\nname = "BoxName"\n', encoding="utf-8")
    jarvis = build(Config(agent=PYTHON, tools=GATE), via="ask")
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
    make_key()
    if running == "sandbox":
        choose(paths.SANDBOX)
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
    make_key()
    if running == "sandbox":
        choose(paths.SANDBOX)
        profiles.start_process()
    hub = announce.Hub()
    server = control.ControlServer(lambda _command: {}, hub=hub)
    server.start()
    try:
        feed = subscribe(server.path, timeout=5.0)
        assert feed is not None
        hub.publish("Reminder: tea", announce.REMINDER)
        assert next(feed).text == "Reminder: tea"
        feed.close()
    finally:
        server.close()


pytestmark = pytest.mark.usefixtures("host_namespace")
