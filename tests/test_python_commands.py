"""What the Python part of `jarvisctl` does with what `jarvis-ctl` starts it with."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from typing import TYPE_CHECKING

import pytest
from python_commands import by_name, main, spoken

from jarvis import profiles
from jarvis_host.cli import frontends, run, say, speech, speechproc
from jarvis_host.webchat import __main__ as webchat

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize(
    ("words", "module", "command", "given"),
    [
        (["run"], run, "cmd_run", argparse.Namespace()),
        (["speech"], speechproc, "cmd_speech", argparse.Namespace()),
        (["-p", "two words"], frontends, "cmd_print", "two words"),
        (["-p", "{"], frontends, "cmd_print", "{"),
        (["-p"], frontends, "cmd_print", ""),
    ],
)
def test_each_form_reaches_its_command(
    monkeypatch: pytest.MonkeyPatch, words: list[str], module: object, command: str, given: object
) -> None:
    asked: list[object] = []

    def answer(what: object) -> int:
        asked.append(what)
        return 5

    monkeypatch.setattr(module, command, answer)

    assert (main(words), asked) == (5, [given])


@pytest.mark.parametrize("name", ["say", "speech-test"])
def test_a_spoken_command_gets_its_arguments_by_name(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    asked: list[dict[str, object]] = []

    def answer(args: argparse.Namespace) -> int:
        asked.append(vars(args))
        return 0

    monkeypatch.setattr(say, "cmd_say", answer)
    monkeypatch.setattr(speech, "cmd_speech_test", answer)

    assert (spoken(name), asked) == (0, [by_name(name, {})])


@pytest.mark.parametrize(
    "words",
    [
        [],
        ["status"],
        ["run", "now"],
        ["-p", "two", "words"],
        ["speech-test", "record"],
        # As a program from before this form hands it on.
        ["say", "Hello.", "--wav", "a"],
        ["webchat", "allow", "1"],
    ],
)
def test_any_other_line_is_refused_and_told_what_to_run(
    words: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(words) == 2

    said = capsys.readouterr()
    assert said.out == ""
    assert "Run jarvisctl itself" in said.err


@pytest.mark.parametrize(("ends", "code"), [(None, 0), (0, 0), (3, 3), ("a reason", 1)])
def test_the_web_gets_its_options_and_its_exit_code_is_kept(
    monkeypatch: pytest.MonkeyPatch, ends: int | str | None, code: int
) -> None:
    asked: list[list[str]] = []
    before = sys.argv

    def serve() -> None:
        asked.append(sys.argv)
        if ends is not None:
            raise SystemExit(ends)

    monkeypatch.setattr(webchat, "main", serve)

    assert main(["webchat", "serve", "--state-dir=x y", "--local"]) == code
    assert asked == [["jarvisctl webchat", "--state-dir=x y", "--local"]]
    assert sys.argv is before


def test_what_takes_too_long_is_said_in_a_sentence(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def busy(_args: argparse.Namespace) -> int:
        msg = "the file is in use"
        raise TimeoutError(msg)

    monkeypatch.setattr(run, "cmd_run", busy)

    assert main(["run"]) == 1
    assert capsys.readouterr().err == "jarvisctl: the file is in use; try again in a moment\n"


def test_a_sandbox_that_leads_elsewhere_is_left_and_that_is_said(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(profiles, "start_process", lambda: "the sandbox was left")
    monkeypatch.setattr(run, "cmd_run", lambda _args: 0)

    assert main(["run"]) == 0
    assert capsys.readouterr().err == "jarvisctl: the sandbox was left\n"


@pytest.mark.parametrize(
    ("fault", "code", "errors"),
    [
        (SystemExit(4), 4, None),
        (SystemExit("no voice"), 1, "no voice"),
        (OSError("no space"), 1, "OSError: no space"),
        (None, 0, None),
    ],
)
def test_an_agent_gets_one_line_whatever_happens(
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    fault: BaseException | None,
    code: int,
    errors: str | None,
) -> None:
    def answer(args: argparse.Namespace) -> int:
        subprocess.run(["echo", "of a program"], check=True)
        print("said 1 word")
        if fault is not None:
            raise fault
        args.answer = {"words": 1}
        return 0

    monkeypatch.setattr(say, "cmd_say", answer)

    assert spoken("say", agent=True, text="Hi.", wav="a") == code

    said = capfd.readouterr()
    (line,) = said.out.splitlines()
    answered = json.loads(line)
    assert said.err == ""
    assert answered.pop("errors", [None])[-1] == errors
    words = {"words": 1} if fault is None else {}
    assert answered == {"command": "say", **words, "ok": code == 0, "exit": code}


def test_it_goes_by_the_name_of_the_command(tmp_path: Path) -> None:
    """A list of programs shows `jarvisctl`, and not one more `python`."""
    code = (
        "import runpy, sys\n"
        "from jarvis_host.cli import run\n"
        "run.cmd_run = lambda _args: print(open('/proc/self/comm').read(), end='') or 0\n"
        "sys.argv = ['jarvisctl', 'run']\n"
        "runpy.run_module('jarvis_host.cli', run_name='__main__')\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        cwd=tmp_path,
    )
    assert (done.stdout, done.returncode) == ("jarvisctl\n", 0), done.stderr
