"""What the tests of the Rust program behind `jarvisctl` share: how it is asked beside Python.

They run with the program built: `JARVIS_CTL_PROGRAM=<host-rs target>/release/jarvis-ctl`.
"""

import contextlib
import io
import json
import logging
import os
import re
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from jarvis import __version__, config_migrate, contract, paths
from jarvis_host import services
from jarvis_host.cli import data, parser, start, status

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from recorded_answers import Recorded

    type Units = Callable[[str, str], None]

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
# A library that only Python loads says this of some virtual computers.
OF_A_LIBRARY = r"\S* ?\S+ \[W:onnxruntime:"
# In place of Python: says how it was started, then ends as a command that failed.
PYTHON = '#!/bin/sh\nprintf "%s\\n" "$$ $(pwd) $*"\nexit 7\n'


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


@pytest.fixture
def state(host_namespace: None) -> Path:
    """The host's own state folder, empty."""
    del host_namespace
    paths.state_dir().mkdir(parents=True, exist_ok=True)
    return paths.state_dir()


def without_a_library(errors: str) -> str:
    """Return what was said on the error stream, without what a library of Python's said there."""
    lines = errors.splitlines(keepends=True)
    return "".join(line for line in lines if not re.match(OF_A_LIBRARY, line))


def ask_program(
    environment: Path, *words: str | bytes, **env: str
) -> subprocess.CompletedProcess[str]:
    """Ask the program, always in this test's own folders and never in those of the user."""
    done = subprocess.run(
        [NAMED, "command", environment, *words],
        capture_output=True,
        text=True,
        errors="surrogateescape",
        env=dict(os.environ) | env,
        check=False,
        timeout=20,
    )
    assert "panicked" not in done.stderr  # Python takes over then too, and hides it
    return done


def by_python(*words: str, **env: str) -> tuple[int, str, str]:
    """Return how Python ends on these words, and what it says on its two streams."""
    out, err = io.StringIO(), io.StringIO()
    with pytest.MonkeyPatch.context() as patch:
        for name, value in env.items():
            patch.setenv(name, value)
        # As in a process of its own: it said nothing before, and no one but it has the log.
        patch.setattr(config_migrate, "_WARNED", set[str]())
        patch.setattr(logging.getLogger(), "handlers", list[logging.Handler]())
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = start.main(words)
            except SystemExit as ended:
                code = ended.code if isinstance(ended.code, int) else 1
    return code, out.getvalue(), err.getvalue()


def python_forgets(
    typed: str, states: dict[str, str] | None = None, *, shown: bool = True
) -> tuple[int, str, str]:
    """Return how Python ends on `forget --everything`, with this typed at its question."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(data, "unit_state", lambda unit: (states or {}).get(unit, "inactive"))
        patch.setattr("sys.stdin", io.StringIO(typed))
        if not shown:
            patch.setattr("sys.stdout", None)
            with contextlib.redirect_stderr(io.StringIO()) as err:
                return start.main(["forget", "--everything"]), "", err.getvalue()
        return by_python("forget", "--everything")


def same_answer(
    environment: Path, recorded: Recorded, *words: str, **env: str
) -> subprocess.CompletedProcess[str]:
    """Ask the program, and return its answer, which is the one that is kept of Python.

    The stand-in for Python would end with 7.
    """
    got = ask_program(environment, *words, **env)
    recorded.same((got.returncode, got.stdout), lambda: by_python(*words, **env)[:2])
    return got


def _refusal(code: int, out: str, err: str) -> dict[str, object]:
    """Why a line is refused. The usage above that is not the same in both."""
    told: dict[str, object] = {"code": code, "out": out}
    if out.startswith("{"):  # for an agent
        told["out"] = answer = json.loads(out)
        errors: list[str] = answer.pop("errors")
    else:
        errors = err.splitlines()
    why = errors[-1].rpartition(": error: ")[2]
    # Whether what there is to choose from has quotes is the version's of Python.
    return told | {"why": re.sub(r"\(choose from .*\)$", lambda of: of[0].replace("'", ""), why)}


def same_refusal(
    environment: Path, recorded: Recorded, *words: str
) -> subprocess.CompletedProcess[str]:
    """Ask the program for what it does not take, and return its answer. Python's had its reason."""
    got = ask_program(environment, *words)
    told = _refusal(got.returncode, got.stdout, got.stderr)
    recorded.same(told, lambda: _refusal(*by_python(*words)))
    assert got.returncode, words
    return got


STATUS: dict[str, object] = {
    "ok": True,
    "state": "idle",
    "paused": False,
    "model": "ready",
    "profile": "live",
    "note": "\u05e9 \u2028",
    "level": 0.5,
}


@contextlib.contextmanager
def voice_service(reply: bytes, pause: float = 0) -> Generator[None]:
    """The voice service, as far as its control socket: it answers every request with `reply`.

    With `pause` it answers a byte at a time and waits as long before each.
    """
    paths.runtime_dir().mkdir(parents=True, exist_ok=True)
    with socket.socket(socket.AF_UNIX) as door:
        door.bind(str(paths.runtime_dir() / "control.sock"))
        door.listen()

        def serve() -> None:
            with contextlib.suppress(OSError):
                while True:
                    asking, _ = door.accept()
                    with asking, contextlib.suppress(BrokenPipeError):
                        asked = asking.recv(4096)
                        assert asked == b'{"command": "status"}\n'
                        for part in [bytes([one]) for one in reply] if pause else [reply]:
                            time.sleep(pause)
                            asking.sendall(part)

        served = threading.Thread(target=serve, daemon=True)
        served.start()
        try:
            yield
        finally:
            door.shutdown(socket.SHUT_RDWR)
            served.join(5)


@pytest.fixture
def units(monkeypatch: pytest.MonkeyPatch, stub_program: Callable[..., Path]) -> Units:
    """Say to both programs how the voice service and the model server are."""

    def told(voice: str, server: str) -> None:
        states = {services.JARVIS_UNIT: voice, services.STRATA_UNIT: server}
        monkeypatch.setattr(status, "unit_state", states.__getitem__)
        cases = "".join(f'"--user is-active {unit}") echo {of};;\n' for unit, of in states.items())
        stub_program("systemctl", script=f'case "$*" in\n{cases}*) exit 9;;\nesac\n')

    return told


# Of a release that asked before it acted, with two settings that nothing reads any more.
OLD_SETTINGS = "schema_version = 1\n[model]\nmax_tokens = 5\n[chat]\nresume = 5\n"


def keep_file(path: Path, content: bytes | str) -> Path:
    """Write a private file, with the folders it needs."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content if isinstance(content, bytes) else content.encode())
    path.chmod(0o600)
    return path


def tree_of(state: Path) -> dict[str, str]:
    """What is in a folder, by its path in it: links are not followed."""
    return {
        str(path.relative_to(state)): (
            f"link to {path.readlink()}"
            if path.is_symlink()
            else path.read_text(encoding="utf-8")
            if path.is_file()
            else "folder"
            if path.is_dir()
            else "other"
        )
        for path in sorted(state.rglob("*"))
    }


def forget_typing(
    environment: Path, typed: str, *words: str, to: int = subprocess.PIPE
) -> subprocess.CompletedProcess[str]:
    """Run `forget` with something typed at its question."""
    return subprocess.run(
        [NAMED, "command", environment, "forget", *words],
        input=typed,
        stdout=to,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
        timeout=20,
    )
