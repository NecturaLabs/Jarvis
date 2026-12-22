"""The Rust program behind `jarvisctl`: what it answers is what Python would, and Python does the
rest in the same process.

Runs with the program built: `JARVIS_CTL_PROGRAM=<host-rs target>/release/jarvis-ctl`.
"""

import os
import subprocess
from pathlib import Path

import pytest

from jarvis import __version__, contract
from jarvis_host.cli import parser

NAMED = os.environ.get("JARVIS_CTL_PROGRAM", "")
pytestmark = pytest.mark.skipif(not NAMED, reason="needs the built program")

ROOT = Path(__file__).resolve().parent.parent
PAGES: list[list[str]] = [
    [],
    *([name] for name in sorted(parser.COMMAND_NAMES)),
    *(
        [name, action]
        for group in contract.jarvisctl()["groups"]
        for name, command in group["commands"].items()
        for action in command.get("actions", {}).get("of", {})
    ),
]
# In place of Python: says how it was started, then ends as a command that failed.
PYTHON = '#!/bin/sh\necho "$$ $(pwd) $*"\nexit 7\n'


@pytest.fixture
def environment(tmp_path: Path) -> Path:
    """The Python folder of a checkout with the sources of this one."""
    checkout = tmp_path / "a check out"
    (checkout / ".venv" / "bin").mkdir(parents=True)
    for name in ("contracts", "host-rs", "cli-rs"):
        (checkout / name).symlink_to(ROOT / name)
    packages = checkout / ".venv" / "lib" / "python3.14" / "site-packages"
    (packages / f"jarvis-{__version__}.dist-info").mkdir(parents=True)
    (packages / "jarvis_host-9.9.9.dist-info").mkdir()
    python = checkout / ".venv" / "bin" / "python"
    python.write_text(PYTHON, encoding="utf-8")
    python.chmod(0o700)
    return checkout / ".venv"


def _ask(environment: Path, *words: str | bytes, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [NAMED, "command", environment, *words],
        capture_output=True,
        text=True,
        errors="surrogateescape",
        env=env,
        check=False,
        timeout=20,
    )


@pytest.mark.parametrize("width", [20, 33, 47, 64, 80, 200])
def test_every_help_page_is_the_one_python_writes(
    environment: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    width: int,
) -> None:
    (environment / "bin" / "python").unlink()  # so that it cannot be asked
    monkeypatch.setenv("COLUMNS", str(width))
    made = parser.build_parser()
    for page in PAGES:
        with pytest.raises(SystemExit):
            made.parse_args([*page, "--help"])

        got = _ask(environment, *page, "--help", COLUMNS=str(width))

        assert (got.stdout, got.returncode) == (capsys.readouterr().out, 0), page


def test_help_and_the_version_need_no_python(environment: Path) -> None:
    (environment / "bin" / "python").unlink()

    assert _ask(environment, "--version").stdout == f"jarvisctl {__version__}\n"
    listed = _ask(environment, "help").stdout
    assert listed == _ask(environment, "-h").stdout
    assert "Everyday" in listed


@pytest.mark.parametrize(
    "words",
    [
        [],
        ["status", "--json"],
        ["statu"],
        ["statu", "--help"],
        ["webchat", "nothing", "--help"],
        ["--agent", "--help"],
        ["help", "me"],
        ["--version", "--version"],
        ["say", "two words", "--wav", "a b"],
    ],
)
def test_python_takes_over_what_the_program_does_not_answer(
    environment: Path, tmp_path: Path, words: list[str]
) -> None:
    with subprocess.Popen(
        [NAMED, "command", environment, *words], stdout=subprocess.PIPE, text=True, cwd=tmp_path
    ) as started:
        said, _ = started.communicate(timeout=20)

    line = f"{started.pid} {tmp_path} {' '.join(['-P -m jarvis_host.cli', *words])}\n"
    assert (said, started.returncode) == (line, 7)  # the same process, and Python's exit code


def test_python_answers_an_agent_and_words_that_are_no_text(environment: Path) -> None:
    assert _ask(environment, "--help", JARVIS_AGENT_FORMAT="1").returncode == 7
    assert _ask(environment, b"\xff", "--help").returncode == 7


def test_python_answers_where_the_version_is_not_certain(environment: Path) -> None:
    lib = environment / "lib" / "python3.14" / "site-packages"
    (lib / "jarvis-0.0.1.dist-info").mkdir()

    assert _ask(environment, "--version").returncode == 7


def test_a_program_of_other_sources_leaves_all_to_python(environment: Path) -> None:
    host = environment.parent / "host-rs"
    host.unlink()
    host.mkdir()

    assert _ask(environment, "--help").returncode == 7
    assert _ask(environment, "--version").returncode == 7


def test_without_any_python_the_reason_is_said(environment: Path) -> None:
    (environment / "bin" / "python").unlink()

    done = _ask(environment, "status")

    assert done.returncode == 127
    assert "cannot be started" in done.stderr
