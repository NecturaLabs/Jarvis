"""Helper: the program of a web request's tools, in a sandbox, with the server's end of its line.

The sandbox has no network: whatever a test asks for, nothing leaves this computer.
"""

import contextlib
import json
import os
import queue
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, Self

import pytest

if TYPE_CHECKING:
    from collections.abc import Sequence

PROGRAM = Path(os.environ.get("JARVIS_WEB_PROGRAM", "/nonexistent"))
TOOLS = os.environ.get("JARVIS_TOOLS_PROGRAM", "/nonexistent")
RUST = (str(PROGRAM), "tools")
PYTHON = (sys.executable, "-P", "-s", "-m", "jarvis_host.webchat.toolhost")
LEFT_OUT = frozenset({"proc", "dev", "run", "sys", "lost+found", "workspace", "jarvis"})


def require_programs() -> None:
    """Skip the test without the programs."""
    if not PROGRAM.is_file() or not Path(TOOLS).is_file():
        pytest.skip("needs the built programs (JARVIS_WEB_PROGRAM, JARVIS_TOOLS_PROGRAM)")


@dataclass
class Profile:
    """The folders of an account, and its files."""

    root: Path

    def __post_init__(self) -> None:
        """Make the folders."""
        for name in ("home", "data", "config/jarvis", "state/jarvis", "workspace"):
            (self.root / name).mkdir(parents=True, mode=0o700)

    @property
    def workspace(self) -> Path:
        """The folder of the user's files."""
        return self.root / "workspace"

    def write(self, name: str, text: str) -> None:
        """Write one of Jarvis's own files, such as `state/jarvis/notes.json`."""
        path = self.root / name
        path.write_text(text, encoding="utf-8")
        path.chmod(0o600)

    def command(self, program: Sequence[str | Path]) -> list[str]:
        """Return the command that runs `program` as the server's sandbox would."""
        line = [
            "/usr/bin/bwrap",
            "--die-with-parent",
            "--unshare-net",
            "--unshare-pid",
            "--clearenv",
        ]
        for place in sorted(Path("/").iterdir()):
            if place.name in LEFT_OUT:
                continue
            if place.is_symlink():
                line += ["--symlink", str(place.readlink()), str(place)]
            else:
                line += ["--ro-bind-try", str(place), str(place)]
        line += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/run", "--tmpfs", "/tmp"]  # ruff: ignore[hardcoded-temp-file] - the sandbox's own
        # The test's own folder may be below `/tmp`.
        line += ["--bind", str(self.root), "/jarvis/profile"]
        line += ["--bind", str(self.workspace), "/workspace", "--chdir", "/workspace"]
        for path in (PROGRAM, Path(TOOLS)):
            line += ["--ro-bind-try", str(path), str(path)]
        line += ["--ro-bind-try", TOOLS, "/jarvis/bin/jarvis-tools"]
        paths = [entry for entry in sys.path if entry and Path(entry).is_dir()]
        for name, value in {
            "HOME": "/jarvis/profile/home",
            "XDG_CONFIG_HOME": "/jarvis/profile/config",
            "XDG_STATE_HOME": "/jarvis/profile/state",
            "XDG_DATA_HOME": "/jarvis/profile/data",
            "XDG_RUNTIME_DIR": "/run/profile",
            "PATH": "/usr/bin",
            "LANG": "C.UTF-8",
            "PYTHONPATH": ":".join(paths),
            "PULSE_SERVER": "unix:/nonexistent",
            "PIPEWIRE_REMOTE": "/nonexistent",
        }.items():
            line += ["--setenv", name, value]
        return [*line, *map(str, program)]


def _open(end: IO[str] | None) -> IO[str]:
    if end is None:
        pytest.fail("the program was started without its lines")
    return end


@dataclass
class Tools:
    """The program while it runs."""

    process: subprocess.Popen[str]
    said: queue.SimpleQueue[dict[str, Any] | None] = field(default_factory=queue.SimpleQueue)
    log: list[str] = field(default_factory=list)
    readers: list[threading.Thread] = field(default_factory=list)

    def __post_init__(self) -> None:
        """Take what it says."""
        self.readers = [threading.Thread(target=one) for one in (self._answers, self._logs)]
        for reader in self.readers:
            reader.start()

    @classmethod
    def start(
        cls, profile: Profile, program: Sequence[str | Path], first: dict[str, object]
    ) -> Self:
        """Start it and send the set-up."""
        process = subprocess.Popen(
            profile.command(program),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        tools = cls(process)
        tools.send(**first)
        return tools

    def _answers(self) -> None:
        for line in _open(self.process.stdout):
            self.said.put(json.loads(line))
        self.said.put(None)

    def _logs(self) -> None:
        self.log.extend(_open(self.process.stderr))

    def send(self, **message: object) -> None:
        """Send one message."""
        _open(self.process.stdin).write(json.dumps(message) + "\n")
        _open(self.process.stdin).flush()

    def next(self, seconds: float = 60) -> dict[str, Any]:
        """Return the next message that is no sign of life."""
        while (message := self.said.get(timeout=seconds)) is not None:
            if "alive" not in message:
                return message
        pytest.fail("it ended: " + "".join(self.log)[-2000:])

    def __enter__(self) -> Self:
        """Leave it running for the block."""
        return self

    def __exit__(self, *_exc: object) -> None:
        """End its input, and it with it.

        Raises:
            TimeoutExpired: it goes on without a server.
        """
        with self.process:  # closes what is left of its lines
            with contextlib.suppress(BrokenPipeError):
                _open(self.process.stdin).close()
            try:
                self.process.wait(20)
            except subprocess.TimeoutExpired:
                self.process.kill()
                raise
            finally:
                for reader in self.readers:
                    reader.join(20)
