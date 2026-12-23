"""What Jarvis says of itself, for tests: the program answers, about files where a test puts them.

They need its test build: `JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/relayed`.
A file that a test names lies where the program looks for it, by a link, and what the test refuses
is refused by the boundary.
"""

from __future__ import annotations

import dataclasses
import os
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, override

import pytest
from rust_relay import RELAYED, Nowhere, Relay

from jarvis import profiles
from jarvis.agent import Limits
from jarvis.config import Config
from jarvis_host import about, services, t3push
from jarvis_host.app import files_boundary

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from jarvis_host.toolprogram import ToolProgram

needs_program: Final = pytest.mark.skipif(not RELAYED, reason="needs the program's test build")
LONG = Limits(tool_text_chars=1_000_000)
LIES = {
    "config": "config.toml",
    "strata_profile": "strata-profile.json",
    "voxtype": "voxtype.toml",
    "voice_unit": services.JARVIS_UNIT,
    "strata_unit": services.STRATA_UNIT,
}
_PROGRAM: list[ToolProgram] = []  # the one of the module that runs: it keeps nothing between calls


@pytest.fixture(scope="module", autouse=True)  # ruff: ignore[pytest-fixture-autouse] - every test here asks it
def told_about(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Start the program for the tests of a module."""
    if not RELAYED:
        yield
        return
    relay = Relay(Nowhere(), tmp_path_factory.mktemp("relay"))
    _PROGRAM.append(relay.program)
    yield
    _PROGRAM.clear()
    relay.close()


class Ops(about.AboutOps):
    """What the program says of the files a test names."""

    named: dict[str, Path] | None = None
    folder: Path = Path()

    @override
    def readable(self) -> list[str]:
        if self.named is None or self._web:
            return super().readable()
        return [
            name
            for name, path in self.named.items()
            if path != Path() and not self._refused(Path(os.path.realpath(path)))
        ]

    @override
    def _here(self) -> dict[str, Any]:
        said = super()._here()
        if program := t3push.shutil.which("t3"):  # a test says so, whatever is there
            path = self.folder / Path(program).name
            path.touch(0o755)
            said["t3"]["search"] = str(self.folder)
        return said

    @override
    def _folders(self) -> dict[str, Any]:
        said = super()._folders()
        if self.named is None:
            return said
        for name, path in self.named.items():
            if name in LIES and not (link := self.folder / LIES[name]).is_symlink():
                link.symlink_to(path)
        run_config = self.named.get("strata_run_config", Path())
        folders = {path.parent for path in self.named.values()}
        in_place = all(LIES.get(name) == path.name for name, path in self.named.items())
        folder = str(folders.pop() if in_place and len(folders) == 1 else self.folder)
        return said | {
            "config": folder,
            "live_config": folder,
            "units": folder,
            "run_config": str(run_config),
        }


def ops(
    config: Config,
    channel: str,
    limits: Limits,
    *,
    refused: Callable[[Path], bool] | None = None,
    files: Callable[[], dict[str, Path]] | None = None,
    **more: Any,  # ruff: ignore[any-type] - passed on
) -> Ops:
    """Return the two operations, with `files` for Jarvis's own where a test has some."""
    boundary = files_boundary(config)
    named = files() if files is not None else about.jarvis_files(config)
    shut = [
        os.path.realpath(path)
        for path in named.values()
        if refused is not None and refused(Path(os.path.realpath(path)))
    ]
    folder = Path(tempfile.mkdtemp(dir=Path.home()))
    if files is not None:  # the test's own files, and no other rules than the test's
        boundary = dataclasses.replace(boundary, deny=(), protected=(), opens_every_name=True)
        of_test = {path.parent for path in named.values()} | {folder}
        shut += [str(one / LIES[name]) for name in LIES.keys() - named for one in of_test]
    boundary = dataclasses.replace(boundary, deny_paths=(*boundary.deny_paths, *shut))
    made = Ops(lambda: config, channel, limits, _PROGRAM[0], boundary, **more)
    made.folder = folder
    if files is not None:
        made.named = named
    made.__dict__["_refused"] = refused or profiles.own_files_refused(boundary)
    return made


def facts(
    config: Config,
    channel: str,
    limits: Limits,
    *,
    session_file: Path | None = None,
    reported_model: str | None = None,
) -> str:
    """Return what `about_jarvis` says."""
    asked = ops(
        config,
        channel,
        limits,
        session_file=lambda: session_file,
        reported_model=reported_model,
    )
    return asked.about({}).text


def shown(text: str) -> str:
    """Return a unit file with this text as it is read, with its secrets left out."""
    path = Path(tempfile.mkdtemp(dir=Path.home())) / "unit"
    path.write_bytes(text.encode())
    named = ops(Config(), "chat", LONG, files=lambda: {"voice_unit": path})
    said = named.read({"file": "voice_unit"}).text
    return said.partition(":\n")[2]
