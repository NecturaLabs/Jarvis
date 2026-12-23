"""Runs the tests of `about_jarvis` and `read_jarvis_file` with the Rust program (ADR 0072).

`JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/relayed uv run pytest -p rust_about_plugin
tests/test_about.py`. A file that a test names lies where the program looks for it, by a link, and
what the test refuses is refused by the boundary. A call the program has no answer for fails the
test, where Jarvis would go on in Python. How many it answered is said at the end.
"""

import dataclasses
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, override

import pytest
import test_about
from rust_relay import Nowhere, Relay

from jarvis import profiles
from jarvis.agent import Limits
from jarvis_host import about, services, t3push
from jarvis_host.app import files_boundary
from jarvis_host.rustabout import RustAboutOps

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

    from jarvis.config import Config
    from jarvis_host.toolprogram import ToolProgram

    type Files = Callable[[], dict[str, Path]]

ANSWERED: list[str] = []
LONG = Limits(tool_text_chars=1_000_000)
LIES = {
    "config": "config.toml",
    "strata_profile": "strata-profile.json",
    "voxtype": "voxtype.toml",
    "voice_unit": services.JARVIS_UNIT,
    "strata_unit": services.STRATA_UNIT,
}


_IN_PYTHON = {
    "test_one_section_comes_with_its_own_tables": "its file has a key that no setting has",
}


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Skip what the program answers otherwise on purpose."""
    for item in items:
        if item.name in _IN_PYTHON:
            item.add_marker(pytest.mark.skip(reason=_IN_PYTHON[item.name]))


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    """Say how much of it Rust did."""
    terminalreporter.write_line(f"the program answered {len(ANSWERED)} calls")


@pytest.fixture(scope="session")
def about_program(tmp_path_factory: pytest.TempPathFactory) -> Iterator[ToolProgram]:
    """Give the one program of the run: it keeps nothing between two calls."""
    relay = Relay(Nowhere(), tmp_path_factory.mktemp("relay"))
    yield relay.program
    relay.close()


class SureOps(RustAboutOps):
    """What the program says of the files a test names."""

    named: dict[str, Path] | None = None
    folder: Path = Path()

    @override
    def _ask(self, name: str, args: dict[str, Any], setting: dict[str, Any]) -> str:
        said = super()._ask(name, args, setting)
        if said is None:
            pytest.fail(f"the program has no answer to {name}")
        ANSWERED.append(name)
        return said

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


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - every test runs through it
def _rust_about(
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    about_program: ToolProgram,
) -> None:
    def ops(
        config: Config,
        channel: str,
        limits: Limits,
        *,
        refused: Callable[[Path], bool] | None = None,
        files: Files | None = None,
        **more: Any,  # ruff: ignore[any-type] - passed on
    ) -> SureOps:
        boundary = files_boundary(config)
        named = files() if files is not None else about.jarvis_files(config)
        shut = [
            os.path.realpath(path)
            for path in named.values()
            if refused is not None and refused(Path(os.path.realpath(path)))
        ]
        folder = tmp_path_factory.mktemp("named")
        if files is not None:  # the test's own files, and no other rules than the test's
            boundary = dataclasses.replace(boundary, deny=(), protected=(), opens_every_name=True)
            of_test = {path.parent for path in named.values()} | {folder}
            shut += [str(one / LIES[name]) for name in LIES.keys() - named for one in of_test]
        boundary = dataclasses.replace(boundary, deny_paths=(*boundary.deny_paths, *shut))
        made = SureOps(lambda: config, channel, limits, about_program, boundary, **more)
        made.folder = folder
        if files is not None:
            made.named = named
            if not more.get("web"):  # which has none
                # What is offered is Python's: it goes by the same names and refusals.
                made.__dict__["_files"] = files
        made.__dict__["_refused"] = refused or profiles.own_files_refused(boundary)
        return made

    def facts(
        config: Config,
        channel: str,
        limits: Limits,
        *,
        readable: Iterable[str] | None = None,
        **more: Any,  # ruff: ignore[any-type] - passed on
    ) -> str:
        del readable
        session = more.pop("session_file", None)
        return ops(config, channel, limits, session_file=lambda: session, **more).about({}).text

    def hidden(text: str) -> str:
        path = tmp_path_factory.mktemp("text") / "unit"
        path.write_bytes(text.encode())
        named = ops(test_about.Config(), "chat", LONG, files=lambda: {"voice_unit": path})
        said = named.read({"file": "voice_unit"}).text
        return said.partition(":\n")[2]

    monkeypatch.setattr(test_about, "AboutOps", ops)
    monkeypatch.setattr(test_about, "facts", facts)
    monkeypatch.setattr(test_about, "hide_secrets", hidden)
