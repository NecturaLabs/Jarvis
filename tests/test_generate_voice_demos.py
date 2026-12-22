"""`tools/generate_voice_demos.py` speaks each clip with the host's command."""

from pathlib import Path
from typing import TYPE_CHECKING

import generate_voice_demos

if TYPE_CHECKING:
    import pytest


def test_the_demos_are_spoken_by_the_hosts_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []
    spoken: list[str] = []

    def which(name: str) -> str:
        asked.append(name)
        return f"/usr/bin/{name}"

    def run(command: list[str], **_options: object) -> None:
        spoken.append(command[0])
        Path(command[-1] if command[0].endswith("ffmpeg") else command[-3]).write_bytes(b"x")

    monkeypatch.setattr(generate_voice_demos.shutil, "which", which)
    monkeypatch.setattr(generate_voice_demos.subprocess, "run", run)
    monkeypatch.setattr(generate_voice_demos.sys, "executable", str(tmp_path / "python"))
    monkeypatch.setattr(generate_voice_demos, "OUT_DIR", tmp_path / "demos")

    generate_voice_demos.main()

    assert asked == ["ffmpeg", "jarvisctl"]
    assert set(spoken) == {"/usr/bin/jarvisctl", "/usr/bin/ffmpeg"}
