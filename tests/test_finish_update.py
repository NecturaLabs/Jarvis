"""How an installed Jarvis from before `jarvis-ctl finish` has this version finish its update.

It starts the Python of the new environment with `OLD_WAY`. This goes with
`hostprogram.finish_update`, one release after 1.0.
"""

import contextlib
import os
import subprocess
import sys
import time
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


def _command(checkout: Path, *words: str) -> list[str]:
    """What an older Jarvis runs, with this Python as that of the checkout's environment."""
    code = f"import sys; sys.prefix = {str(checkout / '.venv')!r}; {OLD_WAY}"
    return [sys.executable, "-c", code, *words]


@pytest.mark.parametrize("words", [("health",), ("ready", "strata", "voice"), ("programs",)])
def test_the_rust_program_takes_the_step(
    tmp_path: Path, program: Path, monkeypatch: pytest.MonkeyPatch, words: tuple[str, ...]
) -> None:
    program.write_text(f'#!/bin/sh\necho "$*" >"{tmp_path}/asked"\nexit 7\n', encoding="utf-8")
    program.chmod(0o755)

    assert _asked(monkeypatch, *words) == 7

    asked = (tmp_path / "asked").read_text(encoding="utf-8")
    assert asked == f"finish {tmp_path}/.venv {' '.join(words)}\n"


def test_a_step_that_is_stopped_does_nothing_more(tmp_path: Path, program: Path) -> None:
    """The older Jarvis ends the process that it started, and goes back at once.

    What still writes units then writes those of the new version over the ones that were put back.
    """
    script = f'#!/bin/sh\necho $$ >"{tmp_path}/at"\nread _\n'
    program.write_text(script, encoding="utf-8")
    program.chmod(0o755)
    with subprocess.Popen(_command(tmp_path, "health"), stdin=subprocess.PIPE) as step:
        until = time.monotonic() + 30
        at = ""
        while not at.endswith("\n") and time.monotonic() < until:
            time.sleep(0.02)
            with contextlib.suppress(FileNotFoundError):
                at = (tmp_path / "at").read_text(encoding="ascii")
        step.terminate()
        step.wait(10)
        with pytest.raises(ProcessLookupError):
            os.kill(int(at), 0)


def test_the_update_goes_back_when_the_program_cannot_be_started(
    tmp_path: Path,
    program: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    program.write_text(f'#!/bin/sh\n: >"{tmp_path}/asked"\n', encoding="utf-8")  # not executable

    assert _asked(monkeypatch, "health") == 1

    assert str(program) in capsys.readouterr().err
    assert not (tmp_path / "asked").exists()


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
    where = f"{tmp_path} pull and then bash {tmp_path}/install.sh --install-dir {tmp_path}"
    assert said.endswith(f"run git -C {where}\n")
    assert not (tmp_path / "asked").exists()


@pytest.mark.parametrize("broken", SERVICES)
def test_the_line_that_loads_the_services_misses_none(
    monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    """`jarvis-ctl finish … health` gives it to Python: a service loads its code when it starts."""
    monkeypatch.setitem(sys.modules, broken, None)
    with pytest.raises(ImportError, match=broken):
        exec(contract.UPDATES["own"]["loads"], {})  # ruff: ignore[exec] - as Python does with it


def test_the_services_that_an_update_loads_are_there() -> None:
    """A name that is wrong in the list would send every update back."""
    loads = contract.UPDATES["own"]["loads"]

    done = subprocess.run(
        [sys.executable, "-P", "-c", loads], capture_output=True, text=True, check=False
    )

    assert done.returncode == 0, done.stderr
