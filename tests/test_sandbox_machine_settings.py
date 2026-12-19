"""What the sandbox starts with: this PC's machine settings, never the owner's own (ADR 0043).

Switching into a sandbox that has no `config.toml` makes one from live's machine settings (where
the models are, the model server, the microphone, speech-to-text, the wake words, the voice), so
the sandbox can run at all. Everything else of live's config stays out, and a config the sandbox
already has is left as it is.
"""

import stat
import tomllib
from typing import TYPE_CHECKING

import pytest

from jarvis import config, paths, profiles
from jarvis.secretfile import ensure_api_key
from jarvis_host.app import strata_key_file

if TYPE_CHECKING:
    from pathlib import Path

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


def _into_the_sandbox() -> None:
    ensure_api_key(strata_key_file())
    profiles.switch(paths.SANDBOX, source="test")
    profiles.start_process()


def test_a_sandbox_with_no_config_gets_the_machine_settings_of_lives(tmp_path: Path) -> None:
    data = _live_config(tmp_path)

    _into_the_sandbox()
    try:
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
    finally:
        paths.select_profile(paths.LIVE)


def test_the_sandbox_gets_nothing_of_the_owners_own_in_it(tmp_path: Path) -> None:
    _live_config(tmp_path)

    _into_the_sandbox()
    try:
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
    finally:
        paths.select_profile(paths.LIVE)


def test_the_sandbox_config_is_private(tmp_path: Path) -> None:
    _live_config(tmp_path)

    profiles.switch(paths.SANDBOX, source="test")

    assert stat.S_IMODE((paths.sandbox_config_dir() / "config.toml").stat().st_mode) == 0o600


def test_a_sandbox_config_that_exists_is_left_alone(tmp_path: Path) -> None:
    _live_config(tmp_path)
    mine = 'schema_version = 1\n\n[audio]\nsource = "my-own-mic"\n'
    target = paths.sandbox_config_dir() / "config.toml"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(mine, encoding="utf-8")

    profiles.switch(paths.SANDBOX, source="test")
    profiles.switch(paths.SANDBOX, source="test")

    assert target.read_text(encoding="utf-8") == mine


def test_the_seed_is_made_once_and_later_changes_of_lives_do_not_follow(tmp_path: Path) -> None:
    data = _live_config(tmp_path)
    profiles.switch(paths.SANDBOX, source="test")
    live = paths.live_config_dir() / "config.toml"
    live.write_text(live.read_text(encoding="utf-8").replace("9191", "9292"), encoding="utf-8")

    profiles.switch(paths.SANDBOX, source="test")

    seeded = tomllib.loads((paths.sandbox_config_dir() / "config.toml").read_text("utf-8"))
    assert seeded["strata"]["port"] == 9191
    assert seeded["data_dir"] == str(data)


@pytest.mark.parametrize("live", [None, "persona = ["], ids=["no live config", "unreadable"])
def test_without_a_usable_live_config_the_sandbox_runs_on_the_defaults(live: str | None) -> None:
    if live is not None:
        path = paths.live_config_dir() / "config.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(live, encoding="utf-8")

    profiles.switch(paths.SANDBOX, source="test")

    assert not (paths.sandbox_config_dir() / "config.toml").exists()
    assert profiles.chosen() == paths.SANDBOX
