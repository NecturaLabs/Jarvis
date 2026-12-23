"""`search_transcripts` in Python and in the Rust program: one answer for every kind of request.

Runs with the test build of the program: `JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/
relayed`. The tool's own tests run with the program through `rust_sessions_plugin`. See ADR 0084.
"""

import copy
import itertools
import logging
from typing import TYPE_CHECKING, Any, cast, override

import pytest
from rust_relay import RELAYED, Nowhere, Relay
from session_search_cases import folders, put

from jarvis import contract, logfiles, logread, paths
from jarvis.config import ToolsConfig
from jarvis.operations import OperationError, OperationRefusedError, handling, request_scope
from jarvis.transcript import TranscriptSearch
from jarvis_host import rustsessions, toolprogram
from jarvis_host.rustsessions import RustTranscriptSearch, transcript_search
from jarvis_host.toolprogram import ToolProgram

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from jarvis_host.rustsessions import Whose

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


class Counted(RustTranscriptSearch):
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


def _said(finder: TranscriptSearch, args: dict[str, Any], facts: tuple[bool, ...]) -> object:
    with handling(Known(facts)):  # ty: ignore[invalid-argument-type] - all that a search asks of it
        try:
            return finder.operation().run(dict(args))
        except OperationError as exc:
            return type(exc), str(exc)


def _finder[F: RustTranscriptSearch](kind: type[F], program: ToolProgram, whose: Whose) -> F:
    (label, folder), *others = folders(paths.xdg_state_home(), whose)
    return kind(folder, label, others, program=program, whose=whose)


def _differ(
    program: ToolProgram,
    mixes: list[tuple[bool, ...]],
    kind: type[Counted] = Counted,
) -> tuple[list[str], int, int]:
    """Return where the two differ, how many calls were made and how many Rust answered."""
    differ: list[str] = []
    made = answered = 0
    for whose, current in itertools.product(("owner", "sandbox"), ("", IN_PROGRESS)):
        (label, folder), *others = folders(paths.xdg_state_home(), whose)
        python, rust = TranscriptSearch(folder, label, others), _finder(kind, program, whose)
        for finder in (python, rust):
            finder.attach(lambda current=current: current)
        for facts, args in itertools.product(mixes, CALLS):
            made += 1
            one, other = (_said(finder, args, facts) for finder in (python, rust))
            if one != other:
                differ.append(f"{whose} {current} {facts} {args}: {one} | {other}")
        answered += rust.answered
    return differ, made, answered


@needs_program
def test_both_answer_every_kind_of_request_alike(program: ToolProgram) -> None:
    put(paths.xdg_state_home(), "usual")
    mixes = list(itertools.product((False, True), repeat=len(FACTS)))
    differ, made, answered = _differ(program, mixes)
    assert not differ, f"{len(differ)} of {made}: {differ[:3]}"
    assert made == answered == len(mixes) * len(CALLS) * 4


@needs_program
@pytest.mark.parametrize("wrong", [*FACTS, "current", "whose"])
def test_one_wrong_fact_is_seen(program: ToolProgram, wrong: str) -> None:
    """The comparison above notices each fact the program gets wrong."""

    class Wrong(Counted):
        @override
        def _call(self, args: dict[str, Any], room: int) -> dict[str, Any] | None:
            line = toolprogram._line

            def lie(**said: object) -> bytes:
                if said["type"] != "tool_call":
                    return line(**said)
                asked = copy.deepcopy(cast("dict[str, Any]", said["args"]))
                if wrong in FACTS:
                    asked["request"][wrong] = not asked["request"][wrong]
                elif wrong == "current":
                    asked["current"] = "none"
                else:
                    asked["whose"] = {"owner": "sandbox", "sandbox": "owner"}[asked["whose"]]
                return line(**{**said, "args": asked})

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(toolprogram, "_line", lie)
                return super()._call(args, room)

    put(paths.xdg_state_home(), "usual")
    # The user's own request, and for what is heard one that is refused with that reason.
    differ, _made, answered = _differ(program, [(wrong != "heard", False, False)], Wrong)
    assert differ
    assert answered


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

    lines = logread.read(logs)
    ended = [line for line in lines if line.get("event") == "tools.call.ended"]
    assert len(ended) == finder.answered == len(CALLS)
    for word in ("heron", "stork", "roof", "trees", "0a1b2c", "20260102"):
        assert not [line for line in map(str, lines) if word in line.casefold()]


def test_without_the_program_python_searches(tmp_path: Path) -> None:
    put(paths.xdg_state_home(), "usual")
    finder = _finder(Counted, ToolProgram(tmp_path / "none"), "owner")
    with request_scope(foreign=False):
        assert "storks" in finder.operation().run({"query": "storks"}).text
    assert _said(finder, {"query": "storks"}, (False, True, False)) == (
        OperationRefusedError,
        contract.SESSION_SEARCH["refused"]["search_heard"],
    )
    assert not finder.answered


def test_a_program_that_hangs_leaves_the_search_to_python(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def hangs(*_args: object, **_how: object) -> None:
        raise TimeoutError

    put(paths.xdg_state_home(), "usual")
    program = ToolProgram(tmp_path / "none")
    monkeypatch.setattr(program, "call", hangs)
    with request_scope(foreign=False):
        said = _finder(Counted, program, "owner").operation().run({"query": "storks"})
    assert "storks" in said.text


def test_the_program_gives_a_search_up_before_it_is_taken_to_hang() -> None:
    assert contract.SESSION_SEARCH["limits"]["seconds"] < rustsessions.WITHIN_S


def test_the_setting_chooses_who_searches() -> None:
    paths.select_app(paths.HOST_APP)
    assert type(transcript_search(ToolsConfig())) is TranscriptSearch
    tools = ToolsConfig(memory="rust")
    chosen = [transcript_search(tools), transcript_search(tools, web=True)]
    paths.select_profile(paths.SANDBOX)
    chosen.append(transcript_search(tools))
    whose = [one.whose for one in chosen if isinstance(one, RustTranscriptSearch)]
    assert whose == ["owner", "account", "sandbox"]
