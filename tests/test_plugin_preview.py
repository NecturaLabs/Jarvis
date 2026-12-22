"""`tools/plugin_preview.py` fakes the programs the Omarchy panel runs."""

import re
from pathlib import Path
from typing import TYPE_CHECKING

import plugin_preview

if TYPE_CHECKING:
    import pytest

_PANEL = Path(__file__).resolve().parents[1] / "omarchy-plugin" / "nectura.jarvis" / "Panel.qml"


def test_the_preview_fakes_the_host_command_the_panel_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran = set(re.findall(r'"(jarvis\w*)", "--agent"', _PANEL.read_text(encoding="utf-8")))
    monkeypatch.setattr(plugin_preview, "_corners", lambda: "{}")

    folder = plugin_preview.fake_cli(tmp_path / "bin", [])

    assert ran == {"jarvisctl"}
    assert all((folder / name).is_file() for name in ran)
