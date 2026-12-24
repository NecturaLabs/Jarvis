"""`search_transcripts` through the Rust program: whose sessions it reads, and when it gives none.

Runs with the test build of the program: `JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/
relayed`. See ADR 0084.
"""

import logging
from typing import TYPE_CHECKING, Any, cast, override

import log_lines
import pytest
from rust_relay import RELAYED, Nowhere, Relay
from session_search_cases import folders, put

from jarvis import contract, logfiles, paths
from jarvis.operations import OperationError, OperationRefusedError, handling
from jarvis_host import rustsessions
from jarvis_host.rustsessions import SessionSearch

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from jarvis_host.rustsessions import Whose
    from jarvis_host.toolprogram import ToolProgram

needs_program = pytest.mark.skipif(not RELAYED, reason="needs the program's test build")
FACTS = ("owner_asked", "heard", "scheduled")
CALLS: tuple[dict[str, Any], ...] = (
    {"query": "heron"},
    {"query": "roofs trees"},
    {"session": "0a1b2c"},
    {"session": "0a1b2c", "query": "storks"},
    {"session": "ffffff"},
    {},
)
IN_PROGRESS = "20260102-030405-0a1b2c"


@pytest.fixture(name="logs")
def _logs(tmp_path: Path) -> Iterator[Path]:
    logger = logging.getLogger()
    before = logger.level
    logger.setLevel(logging.DEBUG)  # which the program is told
    root = tmp_path / "logs"
    logfiles.install(root, "web", level=logging.DEBUG, max_bytes=1 << 20, keep_days=7)
    yield root
    logfiles.uninstall()
    logger.setLevel(before)


@pytest.fixture(name="program")
def _program(tmp_path: Path, logs: Path) -> Iterator[ToolProgram]:
    assert logs
    relay = Relay(Nowhere(), tmp_path)
    yield relay.program
    relay.close()


class Counted(SessionSearch):
    """The program's search, with how many calls it answered itself."""

    answered = 0

    @override
    def _call(self, args: dict[str, Any], room: int) -> dict[str, Any] | None:
        said = super()._call(args, room)
        self.answered += bool(said)
        return said


class Known:
    """What the search asks of a request, each fact as a test says."""

    def __init__(self, facts: tuple[bool, ...]) -> None:
        """Keep the facts in the order of `FACTS`."""
        self.owner_asked, self.foreign, self.scheduled = facts

    @staticmethod
    def cancelled() -> bool:
        """Go on: nobody ended the request."""
        return False


def _said(finder: SessionSearch, args: dict[str, Any], facts: tuple[bool, ...]) -> object:
    with handling(Known(facts)):  # ty: ignore[invalid-argument-type] - all that a search asks of it
        try:
            return finder.operation().run(dict(args))
        except OperationError as exc:
            return type(exc), str(exc)


def _finder[F: SessionSearch](kind: type[F], program: ToolProgram, whose: Whose) -> F:
    (label, folder), *others = folders(paths.xdg_state_home(), whose)
    return kind(folder, label, others, program=program, whose=whose)


class _Silent:
    """In the program's place: it does not take a call, gives no answer, or hangs."""

    def __init__(self, answer: dict[str, Any] | TimeoutError | None) -> None:
        self._answer = answer

    def call(self, *_args: object, **_more: object) -> dict[str, Any] | None:
        if isinstance(self._answer, TimeoutError):
            raise self._answer
        return self._answer


@pytest.mark.parametrize("answer", [None, {}, {"done": {}}, TimeoutError()], ids=str)
def test_a_search_without_an_answer_says_that_the_sessions_could_not_be_read(
    answer: dict[str, Any] | TimeoutError | None,
) -> None:
    put(paths.xdg_state_home(), "usual")
    finder = _finder(SessionSearch, cast("ToolProgram", _Silent(answer)), "owner")
    said = _said(finder, {"query": "heron"}, (True, False, False))
    assert said == (OperationError, contract.SESSION_SEARCH["said"]["unread"])


@needs_program
def test_an_account_never_gets_the_owners_sessions(program: ToolProgram) -> None:
    """Also when a fault in Python takes the owner's own program for an account's."""
    state = paths.xdg_state_home()
    put(state, "usual")
    put(state, "account")
    finder = _finder(Counted, program, "account")
    for args in CALLS:
        said = _said(finder, args, (True, False, False))
        assert said == (OperationRefusedError, contract.SESSION_SEARCH["refused"]["not_theirs"])
    assert finder.answered == len(CALLS)


@needs_program
def test_no_log_line_holds_a_word_of_it(program: ToolProgram, logs: Path) -> None:
    put(paths.xdg_state_home(), "usual")
    finder = _finder(Counted, program, "owner")
    for args in CALLS:
        _said(finder, args, (True, False, False))
    program.close()

    lines = log_lines.read(logs)
    ended = [line for line in lines if line.get("event") == "tools.call.ended"]
    assert len(ended) == finder.answered == len(CALLS)
    for word in ("heron", "stork", "roof", "trees", "0a1b2c", "20260102"):
        assert not [line for line in map(str, lines) if word in line.casefold()]


def test_the_program_gives_a_search_up_before_it_is_taken_to_hang() -> None:
    assert contract.SESSION_SEARCH["limits"]["seconds"] < rustsessions.WITHIN_S
