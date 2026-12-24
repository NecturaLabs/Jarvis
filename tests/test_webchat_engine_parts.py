"""What Jarvis Web answers with, and what doctor says of it."""

from typing import TYPE_CHECKING

from jarvis.config import Config
from jarvis.config_webchat import WebchatConfig
from jarvis_host import enginelink
from jarvis_host.cli import doctor

if TYPE_CHECKING:
    from pathlib import Path


def test_doctor_says_whether_the_engine_can_answer(tmp_path: Path) -> None:
    path = tmp_path / "jarvis-engine"
    cfg = Config(webchat=WebchatConfig(engine_program=str(path)))

    def check() -> tuple[bool, str, str]:
        (found,), notes = doctor.engine_program_check(cfg)
        assert not notes
        return found

    ok, what, fix = check()
    assert not ok
    assert "the Rust engine for Jarvis Web: there is no program" in what
    assert "so Jarvis answers none of them" in what
    assert "host-rs/Cargo.toml" in fix
    path.write_text(f"#!/bin/sh\necho jarvis-engine 0.1.0 protocol {enginelink.PROTOCOL}\n")
    path.chmod(0o755)
    assert check() == (True, "the Rust engine for Jarvis Web", "")
    path.write_text("#!/bin/sh\necho jarvis-engine 0.1.0 protocol 0\n")
    assert not check()[0]
