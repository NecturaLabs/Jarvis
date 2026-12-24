"""How an installed Jarvis from before `jarvis-ctl finish` has this version finish its update.

It starts the Python of the new environment with `OLD_WAY`. This goes with
`hostprogram.finish_update`, one release after 1.0.
"""

import sys
from typing import TYPE_CHECKING

import pytest

from jarvis import contract
from jarvis_host import hostprogram

if TYPE_CHECKING:
    from pathlib import Path

# The line in the contract of those versions.
OLD_WAY = "from jarvis_host.cli import finish_update; raise SystemExit(finish_update())"
SERVICES = [
    "jarvis_host.cli.run",
    "jarvis_host.cli.speech",
    "jarvis_host.cli.say",
    "jarvis_host.cli.frontends",
    "jarvis_host.reader.__main__",
    "jarvis_host.speechproc.server",
    "jarvis_host.voice.loop",
    "jarvis_host.webchat.__main__",
]


@pytest.fixture
def program(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The place of the Rust program of a checkout, whose environment this Python is of."""
    program = tmp_path / "host-rs/target/release/jarvis-ctl"
    program.parent.mkdir(parents=True)
    monkeypatch.setattr(sys, "prefix", str(tmp_path / ".venv"))
    return program


def _asked(monkeypatch: pytest.MonkeyPatch, *words: str) -> object:
    monkeypatch.setattr(sys, "argv", ["-c", *words])
    with pytest.raises(SystemExit) as ended:
        exec(OLD_WAY, {})  # ruff: ignore[exec] - as an older Jarvis does
    return ended.value.code


@pytest.mark.parametrize("words", [("health",), ("ready", "strata", "voice"), ("programs",)])
def test_the_rust_program_takes_the_step(
    tmp_path: Path, program: Path, monkeypatch: pytest.MonkeyPatch, words: tuple[str, ...]
) -> None:
    program.write_text(f'#!/bin/sh\necho "$*" >"{tmp_path}/asked"\nexit 7\n', encoding="utf-8")
    program.chmod(0o755)

    assert _asked(monkeypatch, *words) == 7

    asked = (tmp_path / "asked").read_text(encoding="utf-8")
    assert asked == f"finish {tmp_path}/.venv {' '.join(words)}\n"


@pytest.mark.parametrize("damaged", [True, False])
def test_the_update_goes_back_without_a_whole_program(
    tmp_path: Path,
    program: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    damaged: bool,
) -> None:
    """A Jarvis from before the programs were built for it brings none."""
    if damaged:
        program.write_text(f'#!/bin/sh\n: >"{tmp_path}/asked"\n', encoding="utf-8")
        program.chmod(0o755)
        sums = f"{'0' * 64}  jarvis-ctl\n"
        program.with_name(hostprogram.SUMS).write_text(sums, encoding="ascii")

    assert _asked(monkeypatch, "health") == 1

    said = capsys.readouterr().err
    assert str(program) in said
    assert said.endswith(f"run git pull and then bash install.sh in {tmp_path}\n")
    assert not (tmp_path / "asked").exists()


@pytest.mark.parametrize("broken", SERVICES)
def test_the_line_that_loads_the_services_misses_none(
    monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    """`jarvis-ctl finish … health` gives it to Python: a service loads its code when it starts."""
    monkeypatch.setitem(sys.modules, broken, None)
    with pytest.raises(ImportError, match=broken):
        exec(contract.UPDATES["own"]["loads"], {})  # ruff: ignore[exec] - as Python does with it
