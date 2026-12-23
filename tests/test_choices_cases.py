"""The voices and languages there are to choose from, by the cases that Rust answers too
(`host-rs/settings/tests/choices.rs`)."""

import json
from pathlib import Path
from typing import Any

import pytest

from jarvis import config
from jarvis_host import languages, voices

CASES = Path(__file__).resolve().parent.parent / "contracts" / "cases"
VOICES: dict[str, Any] = json.loads((CASES / "voices.json").read_text(encoding="utf-8"))
LANGUAGES: dict[str, Any] = json.loads((CASES / "languages.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", VOICES["found"], ids=lambda case: ascii(case["name"]))
def test_a_voice_is_found_by_every_name_it_has(case: dict[str, Any]) -> None:
    audio = config.AudioConfig.model_validate(VOICES["audio"])

    found = voices.find(case["name"], audio.rvc, audio.bluetts, audio.pockettts)

    assert case["is"] == (
        found
        and {
            "setting": found.setting,
            "choice": found.choice,
            "called": found.name,
            "accent": found.accent,
            "gender": found.gender,
            "grade": found.grade,
            "summary": found.summary,
        }
    )


@pytest.mark.parametrize("case", LANGUAGES["engines"], ids=lambda case: json.dumps(case["set"]))
def test_a_language_is_held_against_what_the_speech_model_hears(case: dict[str, Any]) -> None:
    audio = config.AudioConfig.model_validate(VOICES["audio"] | case["set"])
    engine = languages.engine(audio)
    count = None if engine.codes is None else len(engine.codes)

    assert (engine.shown, count, engine.why) == (case["shown"], case["count"], case["why"])
    assert list(languages.spoken(audio)) == case["spoken"]
    for change, asked in ((languages.added, case["add"]), (languages.removed, case["remove"])):
        for code, after in asked.items():
            if isinstance(after, list):
                assert change(audio, code) == after
                continue
            with pytest.raises(languages.LanguageError) as refused:
                change(audio, code)
            assert str(refused.value) == after


def test_a_language_is_known_however_it_is_written() -> None:
    for text, code in LANGUAGES["written"]:
        assert languages.heard_code(text) == code
