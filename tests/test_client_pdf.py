"""Redaction of synthetic local PDFs, without external programs or patient data."""

from __future__ import annotations

import io
import subprocess
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest
from PIL import Image
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject

from jarvis.client import document_create, forms, pdf
from jarvis.client.recovery import Journal
from jarvis.operations import request_scope

if TYPE_CHECKING:
    from pathlib import Path


def layout(lines: list[tuple[int, int, str]]) -> bytes:
    rows = ["1\t1\t0\t0\t0\t0\t0\t0\t300\t400\t-1\t###PAGE###"]
    for n, (left, y, text) in enumerate(lines):
        x = left
        rows.append(f"4\t1\t{n}\t0\t0\t0\t{x}\t{y}\t100\t10\t-1\t###LINE###")
        for i, word in enumerate(text.split()):
            width = len(word) * 5
            rows.append(f"5\t1\t{n}\t0\t0\t{i}\t{x}\t{y}\t{width}\t10\t100\t{word}")
            x += width + 3
    return "\n".join(rows).encode()


def test_field_detection_handles_repetitions_and_preserves_unrelated_values() -> None:
    data = layout(
        [
            (10, 10, "DATE OF BIRTH"),
            (160, 10, "Record number"),
            (10, 28, "12 Mar 1986"),
            (160, 28, "AB-72612"),
            (10, 49, "Visit 03 Mar 2026 at 09:40"),
            (10, 80, "(212) 555-0137"),
            (10, 100, "+1 212 555 0119"),
            (10, 120, "Call: 212.555.0137 today."),
            (10, 140, "Write office@example.org for details."),
            (10, 160, "Temperature 36.8 Pulse 72"),
            (10, 180, "DOB: 12 Mar 1986"),
            (10, 200, "MRN: AB-72612"),
        ]
    )
    pages, counts = pdf.plan(data, {"phone", "email", "date_of_birth", "record_number"})
    assert counts == {"phone": 3, "email": 1, "date_of_birth": 2, "record_number": 2}
    assert len(pages) == 1
    assert len(pages[0].masks) == 8
    assert (38, 120, 98, 130) in pages[0].masks
    assert all(y not in {49, 160} for _, y, _, _ in pages[0].masks)
    assert pdf.plan(data, {"email"})[1] == {"email": 1}


@pytest.mark.parametrize("text", [b"", layout([]), layout([(10, 10, "Visit 2026-12-16")])])
def test_unknown_or_unreadable_data_is_never_a_success(text: bytes) -> None:
    with pytest.raises(ValueError, match=r"Missing text|Unsupported document"):
        pdf.plan(text, {"date_of_birth"})


def test_clean_pdf_contains_only_rendered_pages_and_returns_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = b"%PDF-1.4\nprivate value"
    blank = io.BytesIO()
    Image.new("RGB", (900, 1200), "white").save(blank, "PNG")
    runner = Mock(
        side_effect=[
            b"header\n-----\n",
            layout([(10, 28, "212-555-0137")]),
            blank.getvalue(),
            b"\x0c",
        ]
    )
    monkeypatch.setattr(pdf.gate, "pdf_filter", runner)
    data, pages, counts = pdf.redact(source, {"phone"})
    assert pages == 1
    assert counts == {"phone": 1}
    assert data.startswith(b"%PDF-")
    assert b"private value" not in data
    assert b"/Annots" not in data
    assert b"/Subtype /Image" in data


@pytest.mark.parametrize("state", ["cancel", "changed", "untrusted", "denied", "symlink"])
def test_pdf_approval_is_bound_to_a_single_source_and_new_destination(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
) -> None:

    source = tmp_path / "input.pdf"
    source.write_bytes(b"%PDF-source")
    if state == "symlink":
        (tmp_path / "alias.pdf").symlink_to(source)
    access = pdf.gate.CommandGate()
    access.journal = Journal(tmp_path, tmp_path / "state")

    def approve(_: str) -> str:
        if state == "changed":
            source.write_bytes(b"%PDF-different")
        if state == "untrusted":
            access.allowed = lambda: False
        return "n" if state == "cancel" else "y"

    access.confirm_command = approve
    monkeypatch.setattr(pdf, "redact", Mock(return_value=(b"%PDF-output", 1, {"phone": 1})))
    op = pdf.operation(tmp_path, access)
    with request_scope(foreign=False) as req:
        if state == "denied":
            req.blocked.add("write_file")
        result = op.run(
            {
                "path": "alias.pdf" if state == "symlink" else "input.pdf",
                "output": "new.pdf",
                "fields": ["phone"],
            }
        )
        assert not result.ok
    assert not (tmp_path / "new.pdf").exists()


def test_pdf_editing_creates_real_fields_and_clears_default_and_appearance() -> None:

    writer = PdfWriter()
    writer.add_blank_page(width=400, height=500)
    buf = io.BytesIO()
    writer.write(buf)
    source = forms.edit(
        buf.getvalue(),
        [
            {"action": "add", "target": name, "value": value, "page": 1, "x": 120, "y": n * 50 + 40}
            for n, (name, value) in enumerate(
                [("Code", "Discard"), ("Phone", "Prior"), ("Visit", "Monday")]
            )
        ],
    )
    data = forms.edit(
        source,
        [
            {"action": "clear", "target": "Phone"},
            {"action": "set", "target": "Visit", "value": "Friday"},
            {"action": "remove", "target": "Code"},
        ],
    )
    reader = PdfReader(io.BytesIO(data))
    assert reader.get_form_text_fields() == {"Visit": "Friday", "Phone": ""}
    annotations = reader.pages[0]["/Annots"]
    assert isinstance(annotations, ArrayObject)
    assert len(annotations) == 2
    assert all(item not in data for item in (b"Discard", b"Prior", b"Monday"))
    for item in annotations:
        widget = item.get_object()
        assert "/DV" not in widget
        assert b"Prior" not in widget["/AP"]["/N"].get_data()


def test_fillable_pdf_roundtrip_deletes_label_and_replaces_static_text() -> None:
    data = document_create.create(
        "pdf",
        {
            "title": "Patient intake",
            "fields": [
                {"name": "Contact", "value": "Example"},
                {"name": "Private", "value": "Old"},
            ],
        },
    )
    out = forms.edit(
        data,
        [
            {"action": "remove", "target": "Private"},
            {"action": "redact", "target": "Patient"},
            {"action": "replace", "target": "intake", "value": "form"},
        ],
    )
    reader = PdfReader(io.BytesIO(out))
    assert reader.get_form_text_fields() == {"Contact": "Example"}
    text = reader.pages[0].extract_text()
    assert "Private" not in text
    assert "Patient" not in text
    assert "[REDACTED] form" in text


@pytest.mark.parametrize(
    ("action", "target", "x", "y", "reason"),
    [
        ("add", "Next", 233, 656, "overlaps"),
        ("add", "Next", 590, 60, "outside"),
        ("add", "Existing", 50, 40, "one form field"),
        ("remove", "Missing", 50, 40, "one form field"),
        ("replace", "Missing", 50, 40, "Need one simple text match"),
        ("redact", "Repeated", 50, 40, "Need one simple text match"),
    ],
)
def test_reject_ambiguous_or_unsafe_pdf_placement(
    action: str, target: str, x: int, y: int, reason: str
) -> None:
    source = document_create.create(
        "pdf", {"title": "Repeated Repeated", "fields": [{"name": "Existing", "value": "OK"}]}
    )
    with pytest.raises(ValueError, match=reason):
        forms.edit(source, [{"action": action, "target": target, "x": x, "y": y}])


@pytest.mark.parametrize(
    "tsv",
    [
        b"1\t1",
        layout([(10, 10, "212-555-0181")]).replace(b"300", b"9000"),
        layout([(-3, 10, "212-555-0181")]),
    ],
)
def test_reject_bad_pdf_coordinates(tsv: bytes) -> None:
    with pytest.raises(ValueError, match=r"layout|page size|coordinates"):
        pdf.plan(tsv, {"phone"})


@pytest.mark.parametrize("issue", ["image", "size", "retained"])
def test_pdf_disallows_images_misaligned_renders_and_residual_text(
    monkeypatch: pytest.MonkeyPatch, issue: str
) -> None:
    blank = io.BytesIO()
    Image.new("RGB", (898 if issue == "size" else 900, 1200), "white").save(blank, "PNG")
    images = b"header\n---\n" + (b"scan\n" if issue == "image" else b"")
    runner = Mock(
        side_effect=[images, layout([(10, 30, "212-555-0199")]), blank.getvalue(), b"retained"]
    )
    monkeypatch.setattr(pdf.gate, "pdf_filter", runner)
    with pytest.raises(ValueError, match=r"embedded images|coordinates|Unexpected text"):
        pdf.redact(b"%PDF-test", {"phone"})


def test_pdf_filter_uses_private_bounded_stdin_and_no_shell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = Mock()
    monkeypatch.setattr("jarvis.client.gate.subprocess.run", run)
    assert pdf.gate.pdf_filter(b"private input", "render", 3) == b""
    argv = run.call_args.args[0]
    assert argv[0] == "/usr/bin/bwrap"
    assert "--unshare-all" in argv
    assert "--tmpfs" in argv
    assert argv[argv.index("-f") + 1] == "3"
    assert argv[argv.index("-l") + 1] == "3"
    assert all("private" not in w for w in argv)
    assert run.call_args.kwargs["input"] == b"private input"
    assert not run.call_args.kwargs.get("shell")
    run.side_effect = subprocess.TimeoutExpired("reader", 18)
    with pytest.raises(ValueError, match="PDF processing failed"):
        pdf.gate.pdf_filter(b"data", "text")
