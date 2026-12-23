"""What `jarvisctl` tells an agent from Rust where people get a page, a question or a live log."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from ctl_cases import (
    OLD_SETTINGS,
    PAGES,
    STATUS,
    ask_program,
    environment,
    keep_file,
    pytestmark,
    same_answer,
    same_refusal,
    state,
    voice_service,
)

from jarvis import paths
from jarvis_host.cli import start

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["environment", "pytestmark", "state"]


@pytest.mark.usefixtures("state")
@pytest.mark.parametrize("width", ["33", "80", "200"])
def test_every_page_is_told_as_python_tells_it(
    environment: Path, capsys: pytest.CaptureFixture[str], width: str
) -> None:
    for page in PAGES:
        for words in (
            ["--agent", *page, "--help"],
            [*page, "--agent", "-h"],
            [*page, "--help", "--agent-format"],
        ):
            if page[1:] and "-h" in words:  # Python takes no such option for an action
                told = json.loads(ask_program(environment, *words, COLUMNS=width).stdout)
                assert (told["command"], told["ok"]) == (page[0], True)
                continue
            told = json.loads(same_answer(environment, capsys, *words, COLUMNS=width).stdout)
            assert (told["command"], told["ok"]) == (page[0] if page else None, True)


@pytest.mark.usefixtures("state")
@pytest.mark.parametrize("words", [["--version"], ["help"], ["--help"], ["status", "-h"]])
@pytest.mark.parametrize("asked", ["1", " TRUE ", "0", "", "no", "\u0131"])
def test_the_variable_asks_for_it_as_the_option_does(
    environment: Path, capsys: pytest.CaptureFixture[str], words: list[str], asked: str
) -> None:
    told = same_answer(environment, capsys, *words, "--agent").stdout
    said = ask_program(environment, *words, JARVIS_AGENT_FORMAT=asked)

    if asked.strip() in {"1", "TRUE"}:
        assert (said.stdout, said.returncode) == (told, 0)
    else:
        assert (said.stdout, said.returncode) == (ask_program(environment, *words).stdout, 0)


@pytest.mark.usefixtures("state")
def test_without_a_command_an_agent_gets_the_status(
    environment: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with voice_service(json.dumps(STATUS).encode() + b"\n"):
        told = same_answer(environment, capsys, "--agent").stdout
        assert same_answer(environment, capsys, JARVIS_AGENT_FORMAT="yes").stdout == told
        assert same_answer(environment, capsys, "status", "--agent").stdout == told
        keep_file(paths.config_dir() / "config.toml", OLD_SETTINGS)
        noted = json.loads(ask_program(environment, "--agent").stdout)

    assert json.loads(told)["command"] == "status"
    assert len(noted["errors"]) == 2


@pytest.mark.usefixtures("state")
@pytest.mark.parametrize(
    "words",
    [
        ["forget", "--everything"],
        ["logs"],
        ["logs", "--follow"],
        ["logs", "--files", "--follow"],
        ["run"],
        ["speech"],
        ["spotify-login"],
        ["spotify-login", "--no-browser"],
    ],
)
def test_what_waits_or_has_no_end_is_refused(
    environment: Path, capsys: pytest.CaptureFixture[str], words: list[str]
) -> None:
    for line in (["--agent", *words], [*words, "--agent"]):
        got = ask_program(environment, *line)
        code = start.main(line)

        said = capsys.readouterr()
        assert (got.stdout, got.stderr, got.returncode) == (said.out, said.err, code)
        assert "is interactive" in json.loads(got.stdout)["errors"][0]


@pytest.mark.usefixtures("state")
@pytest.mark.parametrize(
    "words",
    [
        ["forget"],
        ["webchat"],
        ["speech-test"],
        ["speech-test", "no such"],
        ["logs", "--follow", "--since", "soon"],
        ["run", "now"],
    ],
)
def test_what_is_wrong_with_a_line_is_told(
    environment: Path, capsys: pytest.CaptureFixture[str], words: list[str]
) -> None:
    assert same_refusal(environment, capsys, *words, "--agent").returncode == 2


@pytest.mark.usefixtures("state")
def test_a_missing_option_is_named_before_the_agent_format(environment: Path) -> None:
    done = ask_program(environment, "webchat", "serve", "--agent")
    assert done.returncode == 2
    assert "the following arguments are required: --state-dir" in done.stdout
