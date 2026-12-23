"""Runs the document tools' own tests with the Rust program at work (ADR 0072).

`JARVIS_TOOLS_RELAYED=<host-rs target>/release/examples/relayed uv run pytest
-p rust_documents_plugin tests/test_client_office.py tests/test_client_pdf.py
tests/test_document_cases.py`. What turns one file into another is the program's. It gives one
reason for whatever it refuses, so which one is not compared. The number of calls that the program
answered is said at the end.
"""

from __future__ import annotations

import itertools
import re
from typing import TYPE_CHECKING, Any

import pytest
from rust_relay import Nowhere, Relay

from jarvis.client import document_create, forms, office, pdf
from jarvis_host import rustdocuments

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from jarvis.client.documents import Conversion

ANSWERED: list[str] = []
_RAISES = pytest.raises

# Tests of how Python reads a page or starts a program. The crate has its own of each
# (`raster.rs`), and nothing of it can be put in place of here.
_IN_PYTHON = (
    "test_field_detection",
    "test_unknown_or_unreadable",
    "test_clean_pdf",
    "test_reject_bad_pdf",
    "test_pdf_disallows_images",
    "test_pdf_filter_uses",
    "test_a_pdf_copy_needs",
    "test_values_are_found",
    "test_a_page_that_no_search_reads",
    "test_a_pdf_value_over_two_lines",
    "test_excel_rejects_formula_literals",  # it goes by how Python writes the XML
)


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Skip what only Python can be tested with."""
    for item in items:
        if item.name.startswith(_IN_PYTHON):
            item.add_marker(pytest.mark.skip(reason="a part of Python's own"))


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    """Say how much of it Rust did."""
    terminalreporter.write_line(f"the program answered {len(ANSWERED)} calls")


def _raises(*kinds: type[Exception], match: str = "") -> object:
    """Expect a refusal, whatever its reason (`match`) is."""
    del match
    return _RAISES(*kinds)


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - every test runs through it
def _rust_documents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    folder, files = tmp_path / "rust", tmp_path / "files"
    folder.mkdir()
    files.mkdir()
    relay = Relay(Nowhere(), folder)
    numbers = itertools.count()

    def make(name: str, ext: str, data: bytes | None, args: dict[str, Any]) -> tuple[bytes, str]:
        n = next(numbers)
        given = {**args, "output": f"out{n}.{ext}"}
        if data is not None:
            given["path"] = f"in{n}.{ext}"
            (files / given["path"]).write_bytes(data)
        said = rustdocuments.made(relay.program, files, lambda: True, name, given)
        if said is None:
            pytest.fail(f"the program has no answer to {name}")
        ANSWERED.append(name)
        return (files / given["output"]).read_bytes(), said

    def edit(ext: str) -> Callable[[bytes, list[dict[str, Any]]], bytes]:
        return lambda data, changes: make("edit_document", ext, data, {"changes": changes})[0]

    def redact(ext: str) -> Callable[[bytes, set[str]], Conversion]:
        def run(data: bytes, fields: set[str]) -> Conversion:
            made, said = make("redact_" + ext, ext, data, {"fields": sorted(fields)})
            counts = {name: int(n) for name, n in re.findall(r"(\w+) (\d+)(?=[,.])", said)}
            return made, int(said.split(" ", 1)[0]), counts

        return run

    def create(ext: str, args: dict[str, Any]) -> bytes:
        given = {key: args[key] for key in ("title", "fields")}
        return make("create_document", ext, None, given)[0]

    monkeypatch.setattr(document_create, "create", create)
    monkeypatch.setattr(office, "edit_word", edit("docx"))
    monkeypatch.setattr(office, "edit_excel", edit("xlsx"))
    monkeypatch.setattr(forms, "edit", edit("pdf"))
    monkeypatch.setattr(office, "word", redact("docx"))
    monkeypatch.setattr(office, "excel", redact("xlsx"))
    monkeypatch.setattr(pdf, "redact", redact("pdf"))
    monkeypatch.setattr(pytest, "raises", _raises)
    yield
    relay.close()
