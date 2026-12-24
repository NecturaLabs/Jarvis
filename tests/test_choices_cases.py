"""The voices and languages there are to choose from, by the cases that Rust answers too
(`host-rs/settings/tests/choices.rs`)."""

import json
from pathlib import Path
from typing import Any

import pytest

from jarvis import config
from jarvis_host import voices

CASES = Path(__file__).resolve().parent.parent / "contracts" / "cases"
VOICES: dict[str, Any] = json.loads((CASES / "voices.json").read_text(encoding="utf-8"))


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
