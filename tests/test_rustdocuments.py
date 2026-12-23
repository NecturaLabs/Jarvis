"""The document tools of a web request: what the Rust program is asked, and what comes of it.

What it does to a file is in `test_document_cases.py`, `test_client_office.py`,
`test_client_pdf.py` and `cli-rs/documents/tests`.
"""

from __future__ import annotations

import contextlib
import shutil
import time
from typing import TYPE_CHECKING, Any, Final, override

import pytest
from rust_relay import RELAYED, Nowhere, Relay

from jarvis import contract
from jarvis.operations import OperationRefusedError, UncertainOutcomeError, request_scope
from jarvis_host import rustdocuments, toolprogram
from jarvis_host.pc.files import Boundary
from jarvis_host.toolprogram import ToolProgram
from jarvis_host.webchat import edits as edits_module
from jarvis_host.webchat.edits import DOCUMENTS, Edits

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from jarvis.operations import Operation, Result

    type Answer = dict[str, Any] | TimeoutError | None

FORM: Final[dict[str, Any]] = {
    "title": "Visit",
    "output": "forms/visit.docx",
    "fields": [{"name": "Mail", "value": "mira@example.org"}],
}


class _Program(ToolProgram):
    """A program that gives one answer to every call, or hangs, and may leave a file."""

    def __init__(self, answer: Answer, leaves: Path | None = None) -> None:
        super().__init__(toolprogram.BUILT)
        self.answer, self.leaves = answer, leaves
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    @override
    def call(self, name: str, args: dict[str, Any], **given: Any) -> dict[str, Any] | None:
        self.calls.append((name, args, given))
        if self.leaves is not None:
            self.leaves.parent.mkdir()
            self.leaves.write_bytes(b"half")
        if isinstance(self.answer, TimeoutError):
            raise self.answer
        return self.answer


def _tools(
    root: Path, monkeypatch: pytest.MonkeyPatch, program: ToolProgram
) -> tuple[Edits, dict[str, Operation]]:
    monkeypatch.setattr(toolprogram, "shared", lambda _path: program)
    edits = Edits(root, Boundary(root, (root,), (root,)))
    return edits, {op.name: op for op in edits.document_operations({})}


def _run(made: tuple[Edits, dict[str, Operation]], name: str, args: dict[str, Any]) -> Result:
    edits, ops = made
    with request_scope(foreign=False):
        return edits.write(ops[name], args)


@pytest.mark.parametrize("answer", [None, {}, TimeoutError()], ids=["none", "ended", "hung"])
def test_nothing_is_made_without_the_program(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: Answer
) -> None:
    program = _Program(answer)
    result = _run(_tools(tmp_path, monkeypatch, program), "create_document", FORM)
    assert (result.ok, result.text) == (False, contract.TEXTS["document"]["unverified"])
    assert len(program.calls) == 1
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("answer", [{}, TimeoutError()], ids=["ended", "hung"])
def test_a_file_that_is_there_without_an_answer_is_not_vouched_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: Answer
) -> None:
    made = _tools(tmp_path, monkeypatch, _Program(answer, tmp_path / FORM["output"]))
    with pytest.raises(UncertainOutcomeError):
        _run(made, "create_document", FORM)


def test_what_the_program_refuses_is_said(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    made = _tools(tmp_path, monkeypatch, _Program({"failed": "invalid"}))
    result = _run(made, "create_document", FORM)
    assert (result.ok, result.text) == (False, contract.TEXTS["document"]["unverified"])
    made = _tools(tmp_path, monkeypatch, _Program({"failed": "cancelled"}))
    with pytest.raises(OperationRefusedError, match="stale_revision"):
        _run(made, "create_document", FORM)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("output", ["../visit.docx", ".tmp/visit.docx", "artifacts", "link/a.docx"])
def test_the_program_is_not_asked_for_a_path_outside_or_in_the_way(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, output: str
) -> None:
    (tmp_path / "link").symlink_to(tmp_path.parent)
    program = _Program({"done": "x"})
    made = _tools(tmp_path, monkeypatch, program)
    with contextlib.suppress(OperationRefusedError):
        assert not _run(made, "create_document", {**FORM, "output": output}).ok
    assert not program.calls


def test_the_program_is_told_the_name_a_file_is_kept_under(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    program = _Program({"done": "x"})
    made = _tools(tmp_path, monkeypatch, program)
    assert _run(made, "create_document", {**FORM, "output": "forms/./visit.docx"}).ok
    assert program.calls[0][1]["output"] == "forms/visit.docx"


def test_the_program_is_not_asked_for_a_target_that_outside_text_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    program = _Program({"done": "x"})
    made = _tools(tmp_path, monkeypatch, program)
    monkeypatch.setattr(edits_module, "workspace_source", lambda *_of: "a page")
    with pytest.raises(OperationRefusedError, match="Outside text"):
        _run(made, "create_document", FORM)
    assert not program.calls


def test_the_program_hears_when_the_request_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    program = _Program({"done": "x"})
    edits, ops = _tools(tmp_path, monkeypatch, program)
    over: list[bool] = []
    with request_scope(foreign=False, cancelled=lambda: bool(over)):
        edits.write(ops["create_document"], FORM)
        # The question belongs to the call: after it, nothing is wanted any more.
        assert program.calls[0][2]["stopped"]()
    assert program.calls[0][2]["setting"]["workspace"] == str(tmp_path)
    # Nothing is made any more long before Jarvis stops waiting and says how it went.
    left = program.calls[0][2]["setting"]["until"] - time.clock_gettime(time.CLOCK_BOOTTIME)
    assert 0 < left <= program.calls[0][2]["within"] / 2


@pytest.fixture
def relay(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Relay[Any]]:
    if not RELAYED:
        pytest.skip("JARVIS_TOOLS_RELAYED names no program")
    one = Relay(Nowhere(), tmp_path_factory.mktemp("relay"))
    yield one
    one.close()


def test_the_program_makes_changes_and_redacts_each_kind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relay: Relay[Any]
) -> None:
    """Every tool and kind: what each says, and no file but the ones asked for."""
    made = _tools(tmp_path, monkeypatch, relay.program)
    assert made[1].keys() >= DOCUMENTS - {"redact_pdf"}
    unverified = contract.TEXTS["document"]["unverified"]
    for ext, target in (("docx", "Mail"), ("xlsx", "Sheet1!B2"), ("pdf", "Mail")):
        first = f"forms/a.{ext}"
        said = _run(made, "create_document", {**FORM, "output": first})
        assert said.text == f"Created in Files. Created {ext} with 1 editable fields."
        said = _run(made, "create_document", {**FORM, "output": first})
        assert said.text == "Choose a new output with the same supported extension."
        change = {"action": "set", "target": target, "value": "ola@example.org"}
        asked = {"path": first, "output": f"b.{ext}", "changes": [change]}
        said = _run(made, "edit_document", asked)
        assert said.text == (
            "Created in Files. Applied 1 changes. Source unchanged. Check layout before sharing."
        )
        tool = f"redact_{ext}"
        if tool in made[1] and (ext != "pdf" or shutil.which("bwrap")):
            asked = {"path": f"b.{ext}", "output": f"new/c.{ext}", "fields": ["email"]}
            assert "Matches removed: email 1." in _run(made, tool, asked).text
            asked = {**asked, "output": f"new/d.{ext}", "fields": ["phone"]}
            assert _run(made, tool, asked).text == unverified
            assert b"example.org" not in (tmp_path / f"new/c.{ext}").read_bytes()
    assert not list(tmp_path.rglob("d.*"))
    assert not list(tmp_path.rglob(".*"))
    assert (tmp_path / "forms").stat().st_mode & 0o777 == 0o700
    assert (tmp_path / "b.docx").stat().st_mode & 0o777 == 0o600


def test_the_program_writes_nothing_once_it_is_too_late(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relay: Relay[Any]
) -> None:
    monkeypatch.setattr(rustdocuments, "WITHIN_S", 0.0)
    asked = (relay.program, tmp_path, lambda: True, "create_document", FORM)
    assert relay.program.call("time_now", {}, session="", within=9.0) != {}
    monkeypatch.setattr(
        relay.program,
        "call",
        lambda *given, within, **more: ToolProgram.call(
            relay.program, *given, within=within + 9, **more
        ),
    )
    with pytest.raises(OperationRefusedError):
        rustdocuments.made(*asked)
    assert not list(tmp_path.iterdir())
