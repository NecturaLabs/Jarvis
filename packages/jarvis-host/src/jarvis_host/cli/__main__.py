"""What `jarvisctl` has Python do: `python -P -m jarvis_host.cli <command> …`.

`jarvis-ctl` reads the command line and starts this (`host-rs/ctl/src/door.rs`), in one of these
forms:

- `run` or `speech`, for a service;
- `say` or `speech-test`, with its arguments by name, as JSON;
- `-p`, with the request, if there is any;
- `webchat serve`, with the options of `jarvis_host.webchat`.

A command loads what it needs once it runs, so that none waits for the voice's libraries.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import sys
import traceback
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from jarvis import cliout, profiles
from jarvis_host import paths as host_paths

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

REFUSED = 2
_UNKNOWN = (
    "its part in Python does not know this line. Run jarvisctl itself, "
    "and if that says this, run install.sh --programs in the checkout"
)


def _take_the_commands_name() -> None:
    """Be `jarvisctl` in a list of programs, not one more `python` that someone may stop."""
    with contextlib.suppress(OSError):
        Path("/proc/self/comm").write_text("jarvisctl", encoding="ascii")


def main(words: Sequence[str]) -> int:
    """Do what `jarvis-ctl` asks for and return the exit code."""
    host_paths.activate()
    if left := profiles.start_process():
        print(f"jarvisctl: {left}", file=sys.stderr)
    try:
        return _command(words)
    except TimeoutError as exc:
        print(f"jarvisctl: {exc}; try again in a moment", file=sys.stderr)
        return 1


def _command(words: Sequence[str]) -> int:
    # ruff: disable[import-outside-top-level] - each loads what only it needs
    match words:
        case ["run"]:
            from jarvis_host.cli.run import cmd_run

            return cmd_run(argparse.Namespace())
        case ["speech"]:
            from jarvis_host.cli.speechproc import cmd_speech

            return cmd_speech(argparse.Namespace())
        case ["say" | "speech-test" as name, given] if given.startswith("{"):
            return _spoken(name, given)
        case ["-p"] | ["-p", _]:
            from jarvis_host.cli.frontends import cmd_print

            return cmd_print("".join(words[1:]))
        case ["webchat", "serve", *options]:
            return _serve(options)
        case _:
            print(f"jarvisctl: {_UNKNOWN}", file=sys.stderr)
            return REFUSED
    # ruff: enable[import-outside-top-level]


def _spoken(name: str, given: str) -> int:
    """Do `say` or `speech-test` with the arguments `given` as JSON."""
    # ruff: disable[import-outside-top-level] - as in `_command`
    if name == "say":
        from jarvis_host.cli.say import cmd_say as command
    else:
        from jarvis_host.cli.speech import cmd_speech_test as command
    # ruff: enable[import-outside-top-level]
    values: dict[str, Any] = json.loads(given)
    is_for_agent = bool(values.pop("agent"))
    args = argparse.Namespace(**values)
    if is_for_agent:
        return _answer_agent(name, lambda: command(args), args)
    return command(args)


def _answer_agent(name: str, command: Callable[[], int], args: argparse.Namespace) -> int:
    """Run a command and write its answer as one line of JSON (`jarvis.cliout`)."""
    out, err = io.StringIO(), io.StringIO()
    with cliout.captured(out, err):
        try:
            code = command()
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
            if isinstance(exc.code, str):
                print(exc.code, file=sys.stderr)
        except Exception:  # ruff: ignore[catch-exception-or-base-exception] - structured JSON error
            code = 1
            traceback.print_exc()
    answer: dict[str, object] = {"command": name}
    if code == 0:
        answer |= cast("dict[str, object]", args.answer)
    answer |= {"ok": code == 0, "exit": code}
    if errors := [cliout.strip(line) for line in err.getvalue().splitlines() if line.strip()]:
        answer["errors"] = errors
    cliout.emit(answer)
    return code


def _serve(options: Sequence[str]) -> int:
    """Be Jarvis Web, whose own parser reads the options."""
    from jarvis_host.webchat import __main__ as webchat  # ruff: ignore[import-outside-top-level] - as in `_command`

    before = sys.argv
    sys.argv = ["jarvisctl webchat", *options]
    try:
        webchat.main()
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 1
    finally:
        sys.argv = before
    return 0


if __name__ == "__main__":
    _take_the_commands_name()
    sys.exit(main(sys.argv[1:]))
