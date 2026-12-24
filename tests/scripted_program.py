"""A small script in the place of the Rust program `jarvis-tools`, so a test needs no build."""

import contextlib
import json
import os
import sys
import textwrap
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any, override

from jarvis_host import hostprogram, toolprogram
from jarvis_host.toolprogram import NAME, PROTOCOL, ToolProgram

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    import pytest

_HEAD = f"""#!{sys.executable} -IS
import json, os, socket, sys, threading, time
if sys.argv[1:] == ["--version"]:
    print(VERSION)
    sys.exit()
def last_as_long_as_the_test():
    while os.getppid() == TEST: time.sleep(0.2)
    os._exit(1)
threading.Thread(target=last_as_long_as_the_test, daemon=True).start()
with open(LOG, "a") as log:
    log.write("started\\n")
link = socket.socket(fileno=0)
lines = link.makefile("r")
def say(**said): link.sendall((json.dumps(said) + "\\n").encode())
def hear():
    line = lines.readline()
    if not line: sys.exit()
    with open(LOG, "a") as log: log.write(line)
    return json.loads(line)
hello = hear()
say(type="hello", version={PROTOCOL}, program="test")
def reply(call, result):
    say(type="tool_result", request=call["request"], id=call["id"], result=result)
def answer(call, **result): reply(call, result)
"""
VERSION = f"{NAME} 0 protocol {PROTOCOL}"


class Scripted:
    """A script in the program's place, and what it was told."""

    def __init__(self, folder: Path, body: str, version: str = VERSION) -> None:
        """Write a program that says hello and then does what `body` says."""
        super().__init__()
        self._log = folder / "said"
        self.path = folder / NAME
        head = _HEAD.replace("VERSION", repr(version)).replace("LOG", repr(str(self._log)))
        head = head.replace("TEST", str(os.getpid()))
        self.path.write_text(head + textwrap.dedent(body), encoding="utf-8")
        self.path.chmod(0o700)
        self.link = ToolProgram(self.path)

    @property
    def starts(self) -> int:
        """How often it was started."""
        return self._lines().count("started")

    @property
    def told(self) -> list[dict[str, Any]]:
        """Every line it was sent, over all its starts."""
        return [json.loads(line) for line in self._lines() if line != "started"]

    def _lines(self) -> list[str]:
        return self._log.read_text(encoding="utf-8").splitlines() if self._log.exists() else []


class Canned(ToolProgram):
    """Gives each call the answer that a test has for its name, at once and in this process."""

    def __init__(self, **answers: dict[str, Any]) -> None:
        """Say that these were `done`. A call without one is not taken."""
        super().__init__(Path("/nonexistent"))
        self.answers = answers
        self.told: list[tuple[str, dict[str, Any]]] = []

    @override
    def call(self, name: str, args: dict[str, Any], **_given: Any) -> dict[str, Any] | None:
        self.told.append((name, args))
        return {"done": self.answers[name]} if name in self.answers else None


type Make = Callable[..., Scripted]


@contextlib.contextmanager
def scripts(folder: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[Make]:
    """Give what makes a program from a script's text, and end every one afterwards."""
    # Some of the scripts end only when they are killed.
    monkeypatch.setattr(hostprogram, "END_S", 1.0)
    monkeypatch.setattr(toolprogram, "LAST_S", 1.0)
    made: list[Scripted] = []
    others = set(threading.enumerate())

    def make(body: str, version: str = VERSION) -> Scripted:
        own = folder / str(len(made))
        own.mkdir()
        made.append(Scripted(own, body, version))
        return made[-1]

    try:
        yield make
    finally:
        for one in made:
            one.link.close()
        # Who listens to a program logs how it ended, which is not to come in the next test.
        for thread in set(threading.enumerate()) - others:
            if thread.name == NAME:
                thread.join(5.0)
