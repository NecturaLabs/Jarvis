"""Runs the tests of `search_transcripts` with the Rust program at work (ADR 0084).

`JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/relayed uv run pytest -p
rust_sessions_plugin tests/test_transcript.py`. The program finds the transcripts by itself, so what
a test keeps in its own folder is put where they are before each call. A call the program has no
answer for fails the test, where Jarvis would go on in Python. The number of calls that the program
answered is said at the end.
"""

import shutil
from typing import TYPE_CHECKING, Any, override

import pytest
import test_agent_transcript
import test_session_search
import test_transcript
from rust_relay import Nowhere, Relay

from jarvis import paths
from jarvis_host.rustsessions import RustTranscriptSearch

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence
    from pathlib import Path

    from jarvis_host.rustsessions import Whose

ANSWERED: list[str] = []


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    """Say how much of it Rust did."""
    terminalreporter.write_line(f"the program answered {len(ANSWERED)} calls")


def _place(sources: Sequence[tuple[str, Path]], whose: Whose) -> None:
    """Put what a test keeps in `sources` where the program looks for `whose` sessions."""
    state = paths.xdg_state_home()
    for app in paths.APPS:
        shutil.rmtree(state / app, ignore_errors=True)
    own = state / paths.HOST_APP
    places = {
        "owner": [own, own / paths.SANDBOX],
        "sandbox": [own / paths.SANDBOX],
        "account": [state / paths.USER_APP],
    }
    for (_, folder), place in zip(sources, places[whose], strict=True):
        place.mkdir(parents=True, exist_ok=True)
        if folder.is_dir() and not folder.is_symlink():
            shutil.copytree(folder, place / "transcripts", symlinks=True)
        elif folder.exists():
            shutil.copy(folder, place / "transcripts", follow_symlinks=False)


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - every test runs through it
def _rust_sessions(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    relay = Relay(Nowhere(), tmp_path_factory.mktemp("rust"))

    class Sure(RustTranscriptSearch):
        """The program's search, which never goes on in Python."""

        def __init__(
            self, folder: Path, label: str = "", others: Sequence[tuple[str, Path]] = ()
        ) -> None:
            whose: Whose = "sandbox"  # one folder, unmarked
            if others:
                whose = "owner"
            elif folder.parent.name == paths.USER_APP:
                whose = "account"
            super().__init__(folder, label, others, program=relay.program, whose=whose)

        @override
        def _call(self, args: dict[str, Any], room: int) -> dict[str, Any] | None:
            _place(self._sources, self.whose)
            said = super()._call(args, room)
            if not said:
                pytest.fail("the program has no answer")
            ANSWERED.append(self.whose)
            return said

    for module in (test_transcript, test_agent_transcript, test_session_search):
        monkeypatch.setattr(module, "TranscriptSearch", Sure)
    yield
    relay.close()
