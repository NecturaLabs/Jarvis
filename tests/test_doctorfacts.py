"""What the Rust `jarvisctl doctor` asks Python for (`jarvis_host.doctorfacts`)."""

from __future__ import annotations

import json
import sys
from typing import TYPE_CHECKING

from jarvis_host import doctorfacts

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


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
