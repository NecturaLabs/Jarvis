"""The sandbox that `jarvis-web` runs a request's tools in, on this computer."""

import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from turn_line import tools_command
from turn_program import PROGRAM, WEB, require_turn

from jarvis_host.webchat import sandbox, turn_front

if TYPE_CHECKING:
    from collections.abc import Sequence


def _runs(tmp_path: Path, program: Sequence[str]) -> str:
    """Return what `program` says in the place of the tools."""
    require_turn()
    if not Path("/usr/bin/bwrap").is_file() or not WEB.is_file():
        pytest.skip("needs bwrap and the built jarvis-web")
    profile, workspace = tmp_path / "profile", tmp_path / "workspace"
    for folder in (profile, workspace):
        folder.mkdir()
    command = tools_command(turn_front.toolbox(None, WEB), profile, workspace, PROGRAM)
    assert command[-2:] == ["/jarvis/bin/jarvis-web", "tools"]
    done = subprocess.run(
        [*command[:-2], *program], capture_output=True, text=True, timeout=60, check=False
    )
    assert done.returncode == 0, done.stderr[-2000:]
    return done.stdout


def test_find_agent_browser_resolves_mise_shim_and_explicit_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mise_bin = tmp_path / "usr" / "bin" / "mise"
    mise_bin.parent.mkdir(parents=True)
    mise_bin.write_text("mise")
    real_ab = tmp_path / "mise" / "installs" / "agent-browser" / "latest" / "agent-browser"
    real_ab.parent.mkdir(parents=True)
    real_ab.write_text("binary")
    shim = tmp_path / "mise" / "shims" / "agent-browser"
    shim.parent.mkdir(parents=True)
    shim.symlink_to(mise_bin)

    monkeypatch.setattr(sandbox.shutil, "which", lambda _name: str(shim))
    assert sandbox.find_agent_browser() == real_ab.resolve()
    assert sandbox.find_agent_browser(real_ab) == real_ab.resolve()
    assert sandbox.find_agent_browser(tmp_path / "missing") is None


@pytest.mark.local
def test_chromium_starts_in_the_sandbox(tmp_path: Path) -> None:
    if not Path("/usr/bin/chromium").is_file():
        pytest.skip("chromium not installed")
    page = "data:text/html,<title>shown-in-the-sandbox</title>"
    chromium = ["/usr/bin/chromium", "--headless=new", "--dump-dom", page]
    assert "shown-in-the-sandbox" in _runs(tmp_path, chromium)


def test_the_tools_cannot_replace_a_folder_the_server_works_in(tmp_path: Path) -> None:
    script = """
import pathlib
profile = pathlib.Path("/profile")
print(sorted(item.name for item in profile.iterdir()))
for part in ("state", "state/jarvis", "state/jarvis/transcripts", "config/jarvis"):
    try:
        (profile / part).rename((profile / part).with_name("moved"))
    except OSError as error:
        print(part, error.strerror)
(profile / "state/jarvis/transcripts/new.txt").write_text("kept")
(profile / "state/jarvis/transcripts/new.txt").rename(profile / "state/jarvis/transcripts/n")
"""
    lines = _runs(tmp_path, ["/jarvis/venv/bin/python", "-P", "-s", "-c", script]).splitlines()
    assert lines[0] == "['config', 'data', 'home', 'state']"
    assert [line.rpartition(" ")[2] for line in lines[1:]] == ["busy"] * 4
    kept = tmp_path / "profile/state/jarvis/transcripts/n"
    assert kept.read_text(encoding="utf-8") == "kept"


def test_the_reader_of_pages_is_there_with_all_that_it_needs(tmp_path: Path) -> None:
    """Its package's links into the shared contracts hold, and no code of the user is loaded."""
    script = "import jarvis_host.reader.__main__ as it; from jarvis import contract; print(it.NAME)"
    given = "PYTHONPATH=/jarvis/src:/jarvis/packages/jarvis/src"
    python = ["/usr/bin/env", given, "/jarvis/venv/bin/python", "-P", "-s", "-c", script]
    assert _runs(tmp_path, python) == "jarvis-reader\n"
