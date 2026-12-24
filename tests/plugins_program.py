"""The plugins' downloads as the program does them, for tests with a Git of their own.

`pluginsync` and `main` do what `jarvisctl plugins`, an update and the doctor do. They need the
built programs, and a test that uses them is skipped without: `JARVIS_CTL_PROGRAM=<host-rs
target>/release/jarvis-ctl JARVIS_PLUGINS_PROGRAM=<host-rs target>/release/examples/plugins`. The
`git` that the program starts is a stand-in that asks the test's own launcher.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Protocol
from urllib.parse import urlsplit

import pytest

from jarvis import __version__, config, contract, paths
from jarvis.audit import AuditLog

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping, Sequence

COMMAND = os.environ.get("JARVIS_CTL_PROGRAM", "")
PLUGINS = os.environ.get("JARVIS_PLUGINS_PROGRAM", "")
ROOT = Path(__file__).resolve().parent.parent
LEFT = 7
"""How the stand-in for Python ends."""
RECORD = ".seen.json"
"""Where the program writes down the commits it saw, in the plugins' folder."""
KNOWS: Final[dict[str, Any]] = json.loads(
    (ROOT / "contracts" / "plugins.json").read_text(encoding="utf-8")
)
_LIMITS: Final[dict[str, int]] = KNOWS["limits"]
_GIT_IS: Final[dict[str, Any]] = KNOWS["git"]
_FOLDER: Final[dict[str, int]] = contract.SKILLS["limits"]["plugins"]
SAFE: Final = tuple(word for setting in _GIT_IS["settings"] for word in ("-c", setting))
"""What Git is told on every call."""
INHERITED: Final[tuple[str, ...]] = tuple(_GIT_IS["inherited"])
"""The variables that Git gets of the owner's."""
# The stand-in for Git: its folder has the socket of the test. Git gets no variable that could.
_GIT = """\
#!{python} -IS
import json, os, socket, sys
door = socket.socket(socket.AF_UNIX)
door.connect({door!r})
asked = {{"args": ["git", *sys.argv[1:]], "cwd": os.getcwd(), "env": dict(os.environ)}}
door.sendall(json.dumps(asked).encode() + b"\\n")
said = json.loads(door.makefile("rb").read())
sys.stdout.buffer.write(said["out"].encode("utf-8", "surrogateescape"))
sys.stderr.buffer.write(said["err"].encode("utf-8", "surrogateescape"))
sys.stdout.flush()
sys.exit(said["code"])
"""


class PluginError(Exception):
    """Why a step with the plugins was not done."""


class StoppedError(Exception):
    """A launcher raises it once the program has ended its Git."""


class Finished(Protocol):
    """How a Git ended."""

    @property
    def returncode(self) -> int:
        """Its exit code."""
        ...

    @property
    def stdout(self) -> str:
        """What it said."""
        ...

    @property
    def stderr(self) -> str:
        """What it said of errors."""
        ...


class Launch(Protocol):
    """A test's way to run Git."""

    def __call__(
        self,
        args: tuple[str, ...],
        *,
        cwd: Path,
        env: Mapping[str, str],
        abort_when: Callable[[], bool] | None = None,
    ) -> Finished:
        """Run Git with these words. A clone is given `abort_when`: the program has ended it."""
        ...


@dataclass(frozen=True)
class Change:
    """What became of one repository."""

    name: str
    action: str
    before: str
    after: str
    error: str
    files: tuple[str, ...]
    skill_files: tuple[str, ...]
    new_sources: tuple[str, ...]
    until: float
    repeat: bool
    line: str
    """What a person is told."""


def address(spec: str) -> str:
    """Return the address of a marketplace given as `owner/repo` or as one."""
    return config.marketplace_url(spec).removesuffix("/")


def dir_name(url: str) -> str:
    """Return the folder that has the repository of an address."""
    parts = urlsplit(url)
    full = f"{(parts.hostname or '').lower()}{parts.path}"
    flat = re.sub(r"[^A-Za-z0-9._-]+", "-", full.strip("/")).strip(".-") or "source"
    digest = hashlib.sha256(full.encode()).hexdigest()[: _FOLDER["digest"]]
    return f"{flat[: _FOLDER['folder_name'] - _FOLDER['digest'] - 1]}-{digest}"


def seen(data: Path) -> dict[str, list[str]]:
    """Return the commits that were seen of each repository, the newest last."""
    record = json.loads((data / "plugins" / RECORD).read_text(encoding="utf-8"))
    return {url: [commit for commit, _ in row["seen"]] for url, row in record["urls"].items()}


class Git:
    """Answers the stand-in for Git with the launcher of a test."""

    def __init__(self, folder: Path) -> None:
        """Put the stand-in into `folder` and listen there."""
        super().__init__()
        self.launch: Launch | None = None
        self.wrong: list[BaseException] = []
        self.folder = folder
        door = folder / "door"
        self._door = socket.socket(socket.AF_UNIX)
        self._door.bind(str(door))
        self._door.listen()
        program = folder / "git"
        program.write_text(_GIT.format(python=sys.executable, door=str(door)), encoding="utf-8")
        program.chmod(0o700)
        self._serves = threading.Thread(target=self._serve, daemon=True)
        self._serves.start()

    def _serve(self) -> None:
        while True:
            asking, _ = self._door.accept()
            with asking:
                asked = asking.makefile("rb").readline()
                if not asked:
                    return
                try:
                    said = self._answer(json.loads(asked), asking)
                    asking.sendall(json.dumps(said).encode())
                except BrokenPipeError, ConnectionResetError, StoppedError:
                    pass  # the program stopped its Git
                except BaseException as wrong:  # ruff: ignore[catch-exception-or-base-exception] - said by the test
                    self.wrong.append(wrong)

    def _answer(self, asked: dict[str, Any], asking: socket.socket) -> dict[str, object]:
        def ended() -> bool:
            asking.settimeout(1.5)  # the program looks at what Git makes twice a second
            try:
                return not asking.recv(1)
            except TimeoutError:
                return False

        assert self.launch is not None
        env = asked["env"]
        assert env["PATH"].split(os.pathsep)[0] == str(self.folder)
        done = self.launch(
            tuple(asked["args"]),
            cwd=Path(asked["cwd"]),
            env=env | {"PATH": os.environ["PATH"]},  # the real Git, where a test has it
            abort_when=ended if "clone" in asked["args"] else None,
        )
        return {"code": done.returncode, "out": done.stdout, "err": done.stderr}

    def end(self) -> None:
        """Answer no more."""
        with socket.socket(socket.AF_UNIX) as last:
            last.connect(str(self.folder / "door"))
        self._serves.join(5)
        self._door.close()


@pytest.fixture(scope="session")
def checkout(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The Python folder of a checkout with these sources, whose Python only says it was asked."""
    made = tmp_path_factory.mktemp("checkout")
    for name in ("contracts", "host-rs", "cli-rs"):
        (made / name).symlink_to(ROOT / name)
    packages = made / ".venv" / "lib" / "python3.14" / "site-packages"
    (packages / f"jarvis-{__version__}.dist-info").mkdir(parents=True)
    python = made / ".venv" / "bin" / "python"
    python.parent.mkdir()
    python.write_text(f'#!/bin/sh\necho "left to Python: $*"\nexit {LEFT}\n', encoding="utf-8")
    python.chmod(0o700)
    return made / ".venv"


class Program:
    """What the program does with plugins: `git` answers the Git it starts."""

    MAX_CLONE_BYTES: int = _LIMITS["clone_bytes"]  # a test may say that less is too much
    FETCH_DEPTH: Final = _LIMITS["first_history"]
    DEEPEN_STEP: Final = _LIMITS["more_history"]
    MAX_DEPTH: Final = _LIMITS["most_history"]
    MAX_AUDITED_FILES: Final = _LIMITS["audited_files"]
    MAX_REVIEW_CHARS: Final = _LIMITS["review"]

    def __init__(self) -> None:
        """Know of no Git and no checkout yet."""
        super().__init__()
        self.git: Git | None = None
        self.checkout: Path | None = None
        self.launch: Launch | None = None  # for `main`, which is given none

    def _run(
        self, program: Sequence[str | Path], launch: Launch | None, asked: str = ""
    ) -> tuple[int, str, str]:
        if self.git is None:
            pytest.skip("needs the built programs")
        self.git.launch = launch
        search = f"{self.git.folder}{os.pathsep}{os.environ['PATH']}"
        if getattr(launch, "__name__", "") == "missing":  # a test without Git
            search = "/nonexistent"
        with subprocess.Popen(
            program,
            env=os.environ | {"PATH": search},
            text=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as ran:
            out, err = ran.communicate(asked, timeout=60)
        if self.git.wrong:
            raise self.git.wrong.pop()
        assert "panicked" not in err, err
        return ran.returncode, out, err

    def _ask(self, does: str, cfg: config.Config, launch: Launch, **more: object) -> Any:  # ruff: ignore[any-type] - what it is depends on what is done
        values = {"plugins": cfg.plugins.model_dump(mode="json"), "data_dir": str(cfg.data_dir)}
        asked = {"does": does, "values": values, "most_bytes": self.MAX_CLONE_BYTES, **more}
        code, out, err = self._run([PLUGINS], launch, json.dumps(asked))
        assert code == 0, err
        told: dict[str, Any] = json.loads(out)
        audit = AuditLog(paths.audit_file())
        for event in told["events"]:
            audit.record("plugin", **event)
        sys.stdout.write(told["out"])
        sys.stderr.write(told["err"])
        if "error" in told:
            raise PluginError(told["error"])
        return told["answer"]

    def sync(
        self,
        settings: config.PluginsConfig,
        data_dir: Path,
        launch: Launch,
        *,
        update: bool,
        clock: Callable[[], float] = time.time,
    ) -> list[Change]:
        """Download what is missing and, with `update`, move the rest on."""
        cfg = config.Config(data_dir=data_dir, plugins=settings)
        lists = ("files", "skill_files", "new_sources")
        found: list[Change] = []
        for one in self._ask("sync", cfg, launch, clock=clock(), update=update):
            given: dict[str, Any] = {
                name: tuple(value) if name in lists else value for name, value in one.items()
            }
            found.append(Change(**given))
        return found

    def review(
        self,
        cfg: config.Config,
        launch: Launch,
        *,
        only: str | None = None,
        accept: str = "",
        clock: Callable[[], float] = time.time,
    ) -> list[dict[str, Any]]:
        """Return what waits, and accept a commit."""
        return self._ask("review", cfg, launch, clock=clock(), only=only, accept=accept)

    def update_all(self, cfg: config.Config, launch: Launch) -> None:
        """Do what `jarvisctl update --apply` does with the plugins."""
        self._ask("update_all", cfg, launch)

    def doctor_notes(self, cfg: config.Config, launch: Launch) -> list[str]:
        """Return what the doctor says of the plugins."""
        last: dict[str, dict[str, Any]] = {}
        if paths.audit_file().exists():
            rows = map(json.loads, paths.audit_file().read_text(encoding="utf-8").splitlines())
            last = {row["name"]: row for row in rows if row["event"] == "plugin"}
        return self._ask("notes", cfg, launch, last=last)

    def main(self, *words: str) -> int:
        """Be `jarvisctl plugins WORDS`, with the Git of `launch`; return the exit code."""
        if self.checkout is None:
            pytest.skip("needs the built programs")
        code, out, err = self._run(
            [COMMAND, "command", self.checkout, "plugins", *words], self.launch
        )
        assert code != LEFT, out
        sys.stdout.write(out)
        sys.stderr.write(err)
        return code


pluginsync = Program()


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - every test here asks it
def plugins_there(
    hermetic: list[str], checkout: Path, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[None]:
    """Give the program its Git for one test."""
    del hermetic  # it sets the PATH that the program's Git comes before
    if not (COMMAND and PLUGINS):
        yield
        return
    git = Git(tmp_path_factory.mktemp("git"))
    pluginsync.git, pluginsync.checkout = git, checkout
    yield
    pluginsync.git = pluginsync.checkout = pluginsync.launch = None
    git.end()
