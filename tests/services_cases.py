"""How a case of `contracts/cases/services.json` is put to `services.py`, and is laid out.

A case names what is asked, the settings file, the run config Strata wrote (`run`, one of `runs`
with `change` laid over it) and what files are there. `{home}` stands for the test's own folder.
`host-rs/services/tests/cases.rs` puts every case to the library behind `jarvisctl`. Only what is
asked about the model is Python's, too.
"""

import contextlib
import fcntl
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from jarvis import paths
from jarvis.config import parse
from jarvis_host import modes, services

if TYPE_CHECKING:
    from collections.abc import Generator

    import pytest

    from jarvis.config import Config

HOME = "{home}"  # what a case has for the test's own folder

type Case = dict[str, Any]


def write(home: Path, name: str, holds: object) -> None:
    """Write one file; a name that ends in a slash is a folder, and what is no text is JSON."""
    path = home / name
    path.parent.mkdir(parents=True, exist_ok=True)
    if name.endswith("/"):
        path.mkdir(exist_ok=True)
        return
    text = holds if isinstance(holds, str) else json.dumps(holds)
    path.write_text(text.replace(HOME, str(home)), encoding="utf-8")
    if name.startswith("state/"):
        path.chmod(0o600)  # as Jarvis writes them, and reads no others


def stand_in(home: Path, patch: pytest.MonkeyPatch, case: Case) -> None:
    """Make `home` the folder of the user, of the programs and of this Python.

    A case may give the user's folders for settings, state and data other names (`folders`).
    """
    for name in ("config", "state", "data"):
        folder = case.get("folders", {}).get(name, name)
        patch.setenv(f"XDG_{name.upper()}_HOME", str(home / folder))
    patch.setenv("PATH", str(home / "bin"))
    patch.setattr(sys, "executable", str(home / "jarvis/.venv/bin/python"))
    patch.setattr(paths, "_app", [paths.HOST_APP])


@contextlib.contextmanager
def others_hold(home: Path, case: Case) -> Generator[None]:
    """Hold the locks in `locked` as another process does."""
    with contextlib.ExitStack() as held:
        for name in case.get("locked", ()):
            write(home, name, "")
            file = held.enter_context((home / name).open(encoding="utf-8"))
            fcntl.flock(file, fcntl.LOCK_EX)
        yield


def settings(home: Path, case: Case) -> Config:
    """Return the settings a case has."""
    return parse(case.get("settings", "").replace(HOME, str(home)), Path("config.toml"))


def lay_out(home: Path, case: Case, runs: dict[str, Case]) -> None:
    """Write the run config a case has and its files."""
    if name := case.get("run"):
        run = runs[name]
        data = {**run["data"], **case.get("change", {})}
        write(home, "install/run.json", {k: v for k, v in data.items() if v != "gone"})
        for file in run["files"]:
            if file not in case.get("missing", []):
                write(home, file, "")
    for file, holds in case.get("files", {}).items():
        write(home, file, holds)
    for link, target in case.get("links", {}).items():
        (home / link).parent.mkdir(parents=True, exist_ok=True)
        (home / link).symlink_to(target.replace(HOME, str(home)))


def answer(home: Path, monkeypatch: pytest.MonkeyPatch, case: Case, runs: dict[str, Case]) -> Case:
    """Return what `services.py` says of the model of `case`."""
    stand_in(home, monkeypatch, case)
    lay_out(home, case, runs)
    config = modes.effective(settings(home, case), case.get("mode", "normal"))
    says = {
        "name": services.model_name(config),
        "title": services.model_title(config),
        "pictures": services.reads_pictures(config),
    }
    return json.loads(json.dumps(says).replace(str(home), HOME))
