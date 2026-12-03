"""`jarvis language`: the languages Jarvis hears and speaks, checked against fake engines."""

import json
import struct
import tomllib
from typing import TYPE_CHECKING

import pytest

from jarvis import config, config_migrate, languages, paths
from jarvis.cli import main
from jarvis.cli import shared as cli_shared
from jarvis.cli import units as cli_units

if TYPE_CHECKING:
    from pathlib import Path

QWEN = "/models/stt/Qwen3-ASR-1.7B-Q8_0.gguf"


@pytest.fixture
def voice_service(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Stand in for systemd: the voice service runs, and a restart of it is recorded."""
    restarts: list[str] = []

    def state(_unit: str) -> str:
        return "active"

    def systemctl(*args: str) -> int:
        restarts.append(" ".join(args))
        return 0

    monkeypatch.setattr(cli_units, "unit_state", state)
    monkeypatch.setattr(cli_units, "systemctl", systemctl)
    return restarts


pytestmark = pytest.mark.usefixtures("voice_service")


def _engine(engine: str = "", model: str = "small.en", heard: tuple[str, ...] = ("en",)) -> None:
    audio = config.AudioConfig(
        transcribe_engine=engine, transcribe_model=model, transcribe_languages=list(heard)
    )
    config.save(config.Config(audio=audio))


def _heard() -> list[str]:
    return config.load().audio.transcribe_languages


def test_list_shows_heard_languages_checked_against_the_engine_and_the_spoken_ones(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _engine(model="small.en", heard=("en", "es"))

    assert main(["language"]) == 0

    out = capsys.readouterr().out
    assert "heard (speech to text, whisper small.en):" in out
    assert "  en   English\n" in out
    assert "es   Spanish  (not heard: small.en is an English-only Whisper model)" in out
    assert (
        "spoken: English, Spanish, French, Hindi, Italian, Japanese, Brazilian Portuguese, "
        "Mandarin Chinese" in out
    )


def test_an_engine_that_does_not_hear_a_language_refuses_it_and_says_why(
    capsys: pytest.CaptureFixture[str], voice_service: list[str]
) -> None:
    _engine(model="small.en")

    assert main(["language", "add", "es"]) == 2

    assert _heard() == ["en"]
    err = capsys.readouterr().err
    assert "whisper small.en does not hear Spanish (es)" in err
    assert "English-only Whisper model" in err
    assert voice_service == []


def test_add_saves_the_language_audits_it_and_restarts_the_voice(
    capsys: pytest.CaptureFixture[str], voice_service: list[str]
) -> None:
    _engine(model="large-v3-turbo")

    assert main(["language", "add", "es"]) == 0

    assert _heard() == ["en", "es"]
    raw = tomllib.loads(paths.config_file().read_text(encoding="utf-8"))
    assert raw["schema_version"] == config_migrate.SCHEMA_VERSION  # the versioned config
    out = capsys.readouterr().out
    assert "heard: added Spanish (es); now en, es" in out
    assert "spoken: no change; Jarvis speaks Spanish when asked to" in out
    assert "restart jarvis.service" in voice_service
    rows = [
        json.loads(line)
        for line in paths.audit_file().read_text(encoding="utf-8").splitlines()
        if '"setting_changed"' in line
    ]
    assert rows[-1]["setting"] == "audio.transcribe_languages"
    assert (rows[-1]["was"], rows[-1]["to"]) == (["en"], ["en", "es"])


def test_add_says_when_jarvis_hears_a_language_it_cannot_speak(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _engine(model="large-v3")

    assert main(["language", "add", "de"]) == 0

    out = capsys.readouterr().out
    assert "heard: added German (de)" in out
    assert "spoken: no change; Jarvis has no voice for German" in out


def test_a_region_is_dropped_from_the_code(capsys: pytest.CaptureFixture[str]) -> None:
    _engine(engine="gguf", model=QWEN)

    assert main(["language", "add", "pt-BR"]) == 0

    assert _heard() == ["en", "pt"]
    assert "spoken: no change; Jarvis speaks Brazilian Portuguese" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("engine", "model", "heard", "refused"),
    [
        ("gguf", QWEN, "de", "sw"),  # Qwen3-ASR: no Swahili
        ("gguf", "/models/gigaam-v3-e2e-rnnt-Q8_0.gguf", "ru", "de"),
        ("parakeet", "parakeet-tdt-0.6b-v3-Q8_0.gguf", "pl", "ja"),
        ("parakeet", "parakeet-tdt-0.6b-v2", "en", "fr"),
        ("sensevoice", "sensevoice-small", "ko", "fr"),
        ("moonshine", "base", "en", "es"),
    ],
)
def test_each_known_engine_hears_its_own_languages(
    engine: str, model: str, heard: str, refused: str
) -> None:
    _engine(engine=engine, model=model, heard=("en",) if heard != "en" else ("ru",))

    assert main(["language", "add", heard]) == 0
    assert main(["language", "add", refused]) == 2

    assert heard in _heard()
    assert refused not in _heard()


def test_an_engine_jarvis_cannot_check_takes_a_known_code_and_says_it_cannot_tell(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _engine(engine="dolphin", model="dolphin-base")

    assert main(["language", "add", "ja"]) == 0
    assert main(["language", "add", "xx"]) == 2
    assert main(["language", "list"]) == 0

    assert _heard() == ["en", "ja"]
    captured = capsys.readouterr()
    assert "'xx' is not a language code Jarvis knows" in captured.err
    assert "cannot tell which languages it hears" in captured.out


def test_english_cannot_be_removed_while_it_is_the_only_language(
    capsys: pytest.CaptureFixture[str], voice_service: list[str]
) -> None:
    _engine(model="small")

    assert main(["language", "remove", "en"]) == 2

    assert _heard() == ["en"]
    assert "English is the only language Jarvis hears" in capsys.readouterr().err
    assert voice_service == []


def test_remove_takes_a_language_out_and_a_missing_one_changes_nothing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _engine(model="small", heard=("en", "fr"))

    assert main(["language", "remove", "fr"]) == 0
    assert main(["language", "remove", "fr"]) == 0
    assert main(["language", "remove", "en"]) == 2  # the only one now

    assert _heard() == ["en"]
    out = capsys.readouterr().out
    assert "heard: removed French (fr); now en" in out
    assert "heard: French (fr) is not heard; nothing changed (en)" in out


def test_add_and_remove_need_a_language(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["language", "add"]) == 2
    assert "name the language to add" in capsys.readouterr().err


def test_the_list_is_full_at_ten(capsys: pytest.CaptureFixture[str]) -> None:
    ten = ("en", "fr", "de", "es", "it", "nl", "pl", "pt", "sv", "da")
    _engine(model="small", heard=ten)

    assert main(["language", "add", "fi"]) == 2

    assert "at most 10" in capsys.readouterr().err


def test_an_agent_gets_the_languages_as_keys(capsys: pytest.CaptureFixture[str]) -> None:
    _engine(model="small.en", heard=("en", "es"))

    assert main(["language", "--agent"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert main(["language", "remove", "es", "--agent"]) == 0
    changed = json.loads(capsys.readouterr().out)
    assert main(["language", "add", "es", "--agent"]) == 2
    refused = json.loads(capsys.readouterr().out)

    assert listed["heard"] == [
        {"code": "en", "name": "English", "engine_hears": True},
        {"code": "es", "name": "Spanish", "engine_hears": False},
    ]
    assert {"code": "zh", "name": "Mandarin Chinese"} in listed["spoken"]
    assert listed["engine"]["languages"] == ["en"]
    assert changed["changed"] is True
    assert [h["code"] for h in changed["heard"]] == ["en"]
    assert "English-only" in refused["errors"][0]


def test_a_piper_voice_speaks_english_only() -> None:
    audio = config.AudioConfig(voice="piper:en_US-lessac-medium")

    assert languages.spoken(audio) == {"en": "English"}
    assert languages.spoken_code("es", audio) is None


def test_the_chat_shows_and_sets_the_languages_heard_with_the_same_check() -> None:
    _engine(model="small", heard=("en", "fr"))

    shown = {s.key: s for s in cli_shared.shared_settings()}["audio.transcribe_languages"]
    cli_shared.set_shared("audio.transcribe_languages", "en, de, DE")

    assert shown.value == "en, fr"
    assert shown.section == "Listening"
    assert "Speaks: en, es, fr, hi, it, ja, pt-br, zh." in shown.about
    assert _heard() == ["en", "de"]
    row = paths.audit_file().read_text(encoding="utf-8").splitlines()[-1]
    assert json.loads(row)["to"] == "en, de"


def test_the_chat_refuses_a_language_the_engine_cannot_hear() -> None:
    _engine(model="small.en")

    with pytest.raises(config.ConfigError, match="English-only"):
        cli_shared.set_shared("audio.transcribe_languages", "en, es")

    assert _heard() == ["en"]


def test_a_gguf_file_named_otherwise_is_known_by_its_architecture(tmp_path: Path) -> None:
    model = tmp_path / "my-renamed-asr.gguf"
    text = b"general.architecture"
    name = b"qwen3_asr"
    model.write_bytes(
        b"GGUF"
        + struct.pack("<IQQ", 3, 0, 1)
        + struct.pack("<Q", len(text))
        + text
        + struct.pack("<I", 8)
        + struct.pack("<Q", len(name))
        + name
        + b"\0" * 64
    )
    _engine(engine="gguf", model=str(model))

    assert main(["language", "add", "ko"]) == 0
    assert main(["language", "add", "sw"]) == 2

    assert _heard() == ["en", "ko"]
