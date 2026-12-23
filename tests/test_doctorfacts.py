"""What the Rust `jarvisctl doctor` asks Python for (`jarvis_host.doctorfacts`)."""

from __future__ import annotations

import json
import sys
from typing import TYPE_CHECKING

from jarvis_host import doctorfacts, pluginsync
from jarvis_host.cli import doctor

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

    from jarvis import config


def test_it_answers_what_it_is_asked_and_nothing_else(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pluginsync, "doctor_notes", lambda *_: ["a plugin is held"])
    waited: list[bool] = []

    def check(_cfg: config.Config, *, wait: bool) -> tuple[bool, str, str]:
        waited.append(wait)
        return False, "the server", "start it"

    monkeypatch.setattr(doctor, "far_server_check", check)

    assert doctorfacts.told({}) == {}
    assert doctorfacts.told({"plugins": True}) == {"plugins": ["a plugin is held"]}
    for asked in (True, "wait"):
        assert doctorfacts.told({"server": asked}) == {"server": (False, "the server", "start it")}
    assert waited == [False, True]
    monkeypatch.setattr(doctor, "waited_status", lambda _cfg, *, wait: "slow" if wait else None)
    assert doctorfacts.told({"state": True}) == {"state": None}
    assert doctorfacts.told({"state": "wait"}) == {"state": "slow"}


def test_it_names_each_wake_word_file_that_does_not_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    broken = tmp_path / "hey_jarvis.onnx"
    broken.write_bytes(b"no model")
    monkeypatch.setattr(sys, "argv", ["doctorfacts", json.dumps({"wake": [str(broken)]})])

    assert doctorfacts.main() == 0

    [line] = capsys.readouterr().out.splitlines()
    told = json.loads(line)
    assert told.keys() == {"wake"}
    assert "not a valid ONNX model" in told["wake"][str(broken)]
