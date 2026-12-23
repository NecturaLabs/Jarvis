"""What is said of a change whose answer from `jarvis-tools` has a form this version does not know.

A front end that runs for days can meet a program that was built after it. The change may be made
then, so it is never said to have failed and never made a second time. What only reads fails.
"""

from operator import itemgetter
from pathlib import Path
from typing import TYPE_CHECKING, Any, override

import pytest
from test_pc_processes import NOW, OWNER, PAGE, SELF, TICKS, FakeProc, FakeStopper

from jarvis import paths
from jarvis.config import FilesConfig
from jarvis.failures import failure
from jarvis.jsonutil import answered
from jarvis.longterm.store import UnknownError
from jarvis.operations import OperationError, Result, UncertainOutcomeError, request_scope
from jarvis_host.memoryprogram import ProgramStore
from jarvis_host.notes import NotesStore
from jarvis_host.owner import OwnerDetails
from jarvis_host.pc.boundary import Boundary
from jarvis_host.pc.rustfiles import RustFiles
from jarvis_host.pc.rustprocesses import RustProcesses
from jarvis_host.persona import PersonaStore
from jarvis_host.rustartifacts import ArtifactOps
from jarvis_host.rustmemory import MemoryOps
from jarvis_host.rustsessions import SessionSearch
from jarvis_host.toolprogram import ToolProgram

if TYPE_CHECKING:
    from collections.abc import Iterable

    from jarvis.operations import Operation

ODD: list[dict[str, Any]] = [
    {"odd": 1},
    {"done": None},
    {"done": {"odd": 1}},
    {"done": "text"},
    {"failed": {"odd": 1}},
    {"failed": "text"},
]
FORMS = pytest.mark.parametrize("odd", ODD, ids=str)
# Once the program gave no answer it can read to one of these, nobody asks for it again.
KEPT = {"memory_save", "remember"}
STEPS = {"bind_file", "check_process", "artifact_made", "artifact_changed"}


class _Odd(ToolProgram):
    """A program that takes the steps before a change as none did, and answers a change so."""

    def __init__(self, answer: dict[str, Any]) -> None:
        super().__init__(Path("/nonexistent"))
        self._answer = answer
        self.changes: list[str] = []

    @override
    def call(self, name: str, args: dict[str, Any], **_given: Any) -> dict[str, Any] | None:
        if name in STEPS or args.get("step") == "prepare":
            # No page to build, and nothing that the change takes away.
            told = name == "artifact_made" or name in KEPT
            return {"done": {"bound": True} if name in KEPT else {}} if told else None
        self.changes.append(name)
        return self._answer


def _files(root: Path, program: ToolProgram) -> RustFiles:
    config = FilesConfig(read_roots=[str(root)], write_roots=[str(root)])
    boundary = Boundary.of(config, root, workspace=False)
    return RustFiles(boundary, program, max_chars=4000, part_chars=1000)


def _memory(root: Path, program: ToolProgram) -> MemoryOps:
    return MemoryOps(program, root / "memory.sqlite")


def _artifacts(root: Path, program: ToolProgram) -> ArtifactOps:
    return ArtifactOps(root, program)


def _said(operations: Iterable[Operation], name: str, args: dict[str, Any]) -> Result:
    """Return what the model is told of a call, as the agent words it."""
    op = next(one for one in operations if one.name == name)
    with request_scope(foreign=False):
        try:
            return op.run(op.prepare(args) if op.prepare else args)
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - as the agent does
            return failure(exc, op, args, web=False).result


@FORMS
@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("write_file", {"path": "~/b.md", "content": "x", "mode": "create"}),
        ("memory_save", {"text": "The bike is red."}),
        ("remember", {"note": "Answer in short sentences."}),
        ("set_persona", {"style": "Talk like a sailor."}),
        ("set_owner_details", {"about": "Grows tomatoes."}),
        (
            "artifact_create",
            {"title": "Tides", "category": "notes", "kind": "markdown", "content": "High."},
        ),
    ],
)
def test_a_change_with_such_an_answer_is_uncertain_and_made_once(
    tmp_path: Path, odd: dict[str, Any], name: str, args: dict[str, Any]
) -> None:
    program = _Odd(odd)
    operations = [
        *_files(tmp_path, program).operations(),
        *_memory(tmp_path, program).operations(),
        *_artifacts(tmp_path, program).operations(),
        NotesStore(tmp_path / "notes.json", program).operation(),
        PersonaStore(tmp_path / "persona.json", program).operation(),
        OwnerDetails(tmp_path / "config.toml", program=program).operation(),
    ]

    said = _said(operations, name, args)

    assert said.uncertain, said.text
    assert not said.ok
    assert program.changes == [name]
    assert not [file for file in tmp_path.rglob("*") if file.is_file() and file.stat().st_size]


@FORMS
def test_a_stop_with_such_an_answer_is_uncertain_and_made_once(
    tmp_path: Path, odd: dict[str, Any]
) -> None:
    program, stopper, proc = _Odd(odd), FakeStopper(), FakeProc(tmp_path / "proc")
    proc.add(4242, "orbit")
    ops = RustProcesses(
        program,
        proc=proc.root,
        uid=OWNER,
        self_pid=SELF,
        windows=list,
        stopper=stopper,
        clock=lambda: NOW,
        ticks_per_s=TICKS,
        page_size=PAGE,
        cpus=4,
    )

    with pytest.raises(UncertainOutcomeError):
        ops.end(4242, "orbit", 500_000, force=False, foreign=False)

    assert program.changes == ["stop_process"]
    assert not stopper.sent


@FORMS
def test_a_read_with_such_an_answer_fails_or_is_done_in_python(
    tmp_path: Path, odd: dict[str, Any]
) -> None:
    program = _Odd(odd)
    (tmp_path / "a.md").write_text("mine\n", encoding="utf-8")
    files, artifacts = _files(tmp_path, program), _artifacts(tmp_path, program)
    sessions = SessionSearch(paths.state_dir() / "transcripts", program=program, whose="owner")

    assert "mine" in files.read_file({"path": "~/a.md"}).text
    with pytest.raises(OperationError, match="could not be opened"):
        artifacts.listed({})
    found = _said([sessions.operation(room=4000)], "search_transcripts", {"query": "boats"})
    assert not found.ok
    assert "could not be read" in found.text


@pytest.mark.parametrize("odd", [{"odd": 1}, {"memory": "text"}, {"status": "saved"}], ids=str)
def test_the_memories_page_does_not_know_of_a_change_with_such_an_answer(
    tmp_path: Path, odd: dict[str, Any]
) -> None:
    store = ProgramStore(tmp_path / "memory.sqlite", _Odd(odd))

    with pytest.raises(UnknownError):
        store.forget(1)


def test_an_answer_that_says_what_was_done_is_taken_and_a_refusal_raised() -> None:
    assert answered({"done": {"n": 1}}, itemgetter("n"), KeyError) == 1
    assert answered({}, itemgetter("n"), KeyError) is None
    with pytest.raises(OSError, match="no"):
        answered({"failed": {"text": "no"}}, dict, lambda failed: OSError(failed["text"]))
