"""`jarvisctl profile`: what the sandbox starts with, and how the voice service follows (ADR 0043).

Switching into a sandbox that has no `config.toml` makes one from live's machine settings (where
the models are, the model server, the microphone, speech-to-text, the wake words, the voice), so
the sandbox can run at all. Everything else of live's config stays out, and a config the sandbox
already has is left as it is.
"""

from __future__ import annotations

import fcntl
import json
import stat
import tomllib
from typing import TYPE_CHECKING

import pytest
from ctl_cases import (
    STATUS,
    ask_program,
    environment,
    keep_file,
    pytestmark,
    tree_of,
    voice_service,
)
from strata_key import make_key

from jarvis import config, paths, profiles
from jarvis.longterm.store import MemoryStore
from jarvis_host import services

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    type Profile = Callable[..., tuple[int, str, str]]

__all__ = ["environment", "pytestmark"]

LIVE_CONFIG = """\
schema_version = {version}
data_dir = "{data}"

[strata]
port = 9191
run_config = "/models/run.toml"

[model]
model = "served-name"

[audio]
source = "alsa_input.usb-mic"
wake_words = ["hey_jarvis", "yo_jarvis"]
wake_thresholds = {{ hey_jarvis = 0.7 }}
wake_engine = "livekit"
speech_server = "http://100.64.0.9:8178"
transcribe_engine = "qwen"
transcribe_model = "large"
voice = "kokoro:am_michael"
speech_speed = 1.1
listen_to_pc = true
acknowledge = "off"
keep_request_audio = true

[persona]
name = "Marlowe"

[weather]
place = "Springfield"

[spotify]
client_id = "abc123"

[files]
read_roots = ["/home/owner/private"]

[plugins]
enabled = ["something"]
"""


def _live_config(tmp_path: Path) -> Path:
    data = tmp_path / "models"
    (data / "wake").mkdir(parents=True)
    path = paths.live_config_dir() / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(LIVE_CONFIG.format(version=config.SCHEMA_VERSION, data=data), encoding="utf-8")
    return data


@pytest.fixture
def restarts(stub_program: Callable[..., Path], tmp_path: Path) -> Callable[[], list[str]]:
    """The restarts of a running voice service that were asked for since the last look."""
    calls = tmp_path / "calls"
    unit = services.JARVIS_UNIT

    def place(code: int = 0) -> None:
        states = f'"--user is-active {unit}") echo active;; "--user is-active "*) echo inactive;;'
        stub_program(
            "systemctl",
            script=f'echo "$*" >>"{calls}"\ncase "$*" in {states} *) exit {code};; esac',
        )

    def asked(*, code: int = 0) -> list[str]:
        """Return them, and have those from now on end with `code`."""
        place(code)
        lines = calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []
        calls.unlink(missing_ok=True)
        return [line for line in lines if "restart" in line]

    place()
    return asked


@pytest.fixture
def profile(
    environment: Path, host_namespace: None, restarts: Callable[[], list[str]]
) -> Iterator[Profile]:
    """Ask `jarvisctl profile`; what it said and what it ended with."""
    del host_namespace, restarts

    def ask(*words: str) -> tuple[int, str, str]:
        done = ask_program(environment, "profile", *words)
        return done.returncode, done.stdout, done.stderr

    yield ask
    paths.select_profile(paths.LIVE)


def _into_the_sandbox(profile: Profile) -> None:
    make_key()
    assert profile("sandbox")[0] == 0
    profiles.start_process()


def test_a_sandbox_with_no_config_gets_the_machine_settings_of_lives(
    profile: Profile, tmp_path: Path
) -> None:
    data = _live_config(tmp_path)

    _into_the_sandbox(profile)
    loaded = config.load()
    assert loaded.data_dir == data
    assert loaded.strata.port == 9191
    assert str(loaded.strata.run_config) == "/models/run.toml"
    assert loaded.model.model == "served-name"
    assert loaded.audio.source == "alsa_input.usb-mic"
    assert loaded.audio.wake_words == ["hey_jarvis", "yo_jarvis"]
    assert loaded.audio.wake_thresholds == {"hey_jarvis": 0.7}
    assert loaded.audio.speech_server == "http://100.64.0.9:8178"
    assert loaded.audio.transcribe_engine == "qwen"
    assert loaded.audio.transcribe_model == "large"
    assert loaded.audio.voice == "kokoro:am_michael"
    assert loaded.audio.speech_speed == pytest.approx(1.1)


def test_the_sandbox_gets_nothing_of_the_owners_own_in_it(profile: Profile, tmp_path: Path) -> None:
    _live_config(tmp_path)

    _into_the_sandbox(profile)
    loaded = config.load()
    assert loaded.persona.name == "Jarvis"
    assert not loaded.weather.place
    assert not loaded.spotify.client_id
    assert "/home/owner/private" not in loaded.files.read_roots
    assert loaded.plugins.enabled == []
    assert loaded.audio.listen_to_pc is False
    assert loaded.audio.acknowledge == config.Config().audio.acknowledge
    assert loaded.audio.keep_request_audio is False
    text = paths.config_file().read_text(encoding="utf-8")
    for private in ("Marlowe", "Springfield", "abc123", "/home/owner/private", "something"):
        assert private not in text


def test_the_sandbox_config_is_private(profile: Profile, tmp_path: Path) -> None:
    _live_config(tmp_path)

    assert profile("sandbox")[0] == 0

    assert stat.S_IMODE((paths.sandbox_config_dir() / "config.toml").stat().st_mode) == 0o600


def test_a_sandbox_config_that_exists_is_left_alone(profile: Profile, tmp_path: Path) -> None:
    _live_config(tmp_path)
    mine = 'schema_version = 1\n\n[audio]\nsource = "my-own-mic"\n'
    target = paths.sandbox_config_dir() / "config.toml"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(mine, encoding="utf-8")

    assert profile("sandbox")[0] == 0
    assert profile("sandbox")[0] == 0

    assert target.read_text(encoding="utf-8") == mine


def test_the_seed_is_made_once_and_later_changes_of_lives_do_not_follow(
    profile: Profile, tmp_path: Path
) -> None:
    data = _live_config(tmp_path)
    assert profile("sandbox")[0] == 0
    live = paths.live_config_dir() / "config.toml"
    live.write_text(live.read_text(encoding="utf-8").replace("9191", "9292"), encoding="utf-8")

    assert profile("sandbox")[0] == 0

    seeded = tomllib.loads((paths.sandbox_config_dir() / "config.toml").read_text("utf-8"))
    assert seeded["strata"]["port"] == 9191
    assert seeded["data_dir"] == str(data)


@pytest.mark.parametrize("live", [None, "persona = ["], ids=["no live config", "unreadable"])
def test_without_a_usable_live_config_the_sandbox_runs_on_the_defaults(
    profile: Profile, live: str | None
) -> None:
    if live is not None:
        path = paths.live_config_dir() / "config.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(live, encoding="utf-8")

    assert profile("sandbox")[0] == 0

    assert not (paths.sandbox_config_dir() / "config.toml").exists()
    assert profiles.chosen() == paths.SANDBOX


def test_the_sandbox_gets_the_model_servers_key_and_nothing_else_of_lives_state(
    profile: Profile,
) -> None:
    key = make_key()
    keep_file(paths.live_state_dir() / "spotify-token.json", "{}")
    MemoryStore(paths.live_state_dir() / "memory.sqlite").save("The dentist is Dr. Okafor.")

    assert profile("sandbox")[0] == 0

    own = tree_of(paths.sandbox_state_dir())
    assert set(own) == {"strata.env", "audit.jsonl"}
    assert own["strata.env"] == f"STRATA_API_KEY={key}\n"
    for folder in (paths.sandbox_config_dir(), paths.sandbox_state_dir()):
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    for file in (paths.sandbox_state_dir() / "strata.env", paths.profile_file()):
        assert stat.S_IMODE(file.stat().st_mode) == 0o600


def test_each_switch_is_audited_in_the_logs_of_both(profile: Profile) -> None:
    assert profile("sandbox")[0] == profile("live")[0] == 0

    for folder in (paths.live_state_dir(), paths.sandbox_state_dir()):
        lines = (folder / "audit.jsonl").read_text(encoding="utf-8").splitlines()
        events = [json.loads(line) for line in lines]
        assert [(e["event"], e["was"], e["to"], e["source"]) for e in events] == [
            ("profile_switched", "live", "sandbox", "cli"),
            ("profile_switched", "sandbox", "live", "cli"),
        ]


@pytest.mark.parametrize("which", ["config", "state", "a file"])
def test_a_link_to_lives_is_refused(profile: Profile, which: str) -> None:
    memory = keep_file(paths.live_state_dir() / "memory.sqlite", "live")
    config_dir, state_dir = paths.sandbox_config_dir(), paths.sandbox_state_dir()
    paths.live_config_dir().mkdir(parents=True, exist_ok=True)
    make_key()
    if which == "a file":
        state_dir.mkdir()
        (state_dir / "memory.sqlite").symlink_to(memory)
    else:
        link, to = {
            "config": (config_dir, paths.live_config_dir()),
            "state": (state_dir, paths.live_state_dir()),
        }[which]
        link.symlink_to(to, target_is_directory=True)

    code, out, err = profile("sandbox")

    assert (code, out) == (1, "")
    assert "is a link" in err
    assert profiles.chosen() == paths.LIVE
    assert memory.read_text(encoding="utf-8") == "live"


def test_a_link_made_after_the_switch_has_the_next_command_in_live(profile: Profile) -> None:
    assert profile("sandbox")[0] == 0
    notes = keep_file(paths.live_state_dir() / "notes.json", "{}")
    (paths.sandbox_state_dir() / "notes.json").symlink_to(notes)

    code, out, err = profile()

    assert (code, out) == (0, "profile: live\n")
    assert "is a link" in err
    assert profiles.chosen() == paths.LIVE


# --- the voice service follows ----------------------------------------------------------------


def test_the_voice_service_restarts_into_the_sandbox_and_the_next_command_runs_there(
    profile: Profile, restarts: Callable[..., list[str]]
) -> None:
    code, out, _ = profile("sandbox", "--agent")

    assert (code, json.loads(out)) == (
        0,
        {
            "command": "profile",
            "ok": True,
            "exit": 0,
            "profile": "live",
            "switching_to": "sandbox",
            "chosen": "sandbox",
        },
    )
    assert len(restarts()) == 1
    assert not paths.restart_pending_file().exists()
    assert json.loads(profile("--agent")[1])["profile"] == "sandbox"
    assert restarts() == []


def test_the_profile_in_use_changes_nothing(
    profile: Profile, restarts: Callable[..., list[str]]
) -> None:
    assert profile("live") == (0, "profile: live\n", "")
    assert restarts() == []
    assert not paths.profile_file().exists()


def test_a_service_that_does_not_restart_is_said(
    profile: Profile, restarts: Callable[..., list[str]]
) -> None:
    restarts(code=1)

    code, out, err = profile("sandbox")

    assert (code, out) == (1, "profile: sandbox\n")
    assert "did not restart" in err


def test_a_service_that_has_not_followed_is_told_and_restarts_when_asked_again(
    profile: Profile, restarts: Callable[..., list[str]]
) -> None:
    assert profile("sandbox")[0] == 0
    restarts()

    with voice_service(json.dumps(STATUS | {"profile": "live"}).encode() + b"\n"):
        shown = profile()
        assert restarts() == []
        again = profile("sandbox")

    assert "has not switched from live yet" in shown[1]
    assert (again[0], len(restarts())) == (0, 1)


def test_a_note_that_cannot_be_written_is_said_and_asking_again_retries(
    profile: Profile, restarts: Callable[..., list[str]]
) -> None:
    lock = keep_file(paths.state_dir() / "voice-request.lock", "")
    paths.restart_pending_file().mkdir()  # nothing can take its place
    (paths.restart_pending_file() / "in the way").touch()
    with lock.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)  # a request is under way
        code, _, err = profile("sandbox")
    assert code == 1
    assert "run this again" in err
    assert profiles.chosen() == paths.SANDBOX  # chosen, and the service follows it by itself
    assert restarts() == []

    with voice_service(json.dumps(STATUS | {"profile": "live"}).encode() + b"\n"):
        assert profile("sandbox")[0] == 0
    assert len(restarts()) == 1
