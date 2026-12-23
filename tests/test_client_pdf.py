"""PDF forms that the program makes and changes, read by another library."""

from __future__ import annotations

import io

import pytest
from made_documents import Documents, made_documents, needs_program
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject

pytestmark = needs_program
__all__ = ["made_documents"]


def test_pdf_editing_creates_real_fields_and_clears_default_and_appearance(made: Documents) -> None:

    writer = PdfWriter()
    writer.add_blank_page(width=400, height=500)
    buf = io.BytesIO()
    writer.write(buf)
    source = made.edit(
        "pdf",
        buf.getvalue(),
        [
            {"action": "add", "target": name, "value": value, "page": 1, "x": 120, "y": n * 50 + 40}
            for n, (name, value) in enumerate(
                [("Code", "Discard"), ("Phone", "Prior"), ("Visit", "Monday")]
            )
        ],
    )
    data = made.edit(
        "pdf",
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


def test_fillable_pdf_roundtrip_deletes_label_and_replaces_static_text(made: Documents) -> None:
    data = made.create(
        "pdf",
        {
            "title": "Patient intake",
            "fields": [
                {"name": "Contact", "value": "Example"},
                {"name": "Private", "value": "Old"},
            ],
        },
    )
    out = made.edit(
        "pdf",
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
    ("action", "target", "x", "y"),
    [
        ("add", "Next", 233, 656),
        ("add", "Next", 590, 60),
        ("add", "Existing", 50, 40),
        ("remove", "Missing", 50, 40),
        ("replace", "Missing", 50, 40),
        ("redact", "Repeated", 50, 40),
    ],
)
def test_reject_ambiguous_or_unsafe_pdf_placement(
    made: Documents, action: str, target: str, x: int, y: int
) -> None:
    source = made.create(
        "pdf", {"title": "Repeated Repeated", "fields": [{"name": "Existing", "value": "OK"}]}
    )
    with pytest.raises(ValueError, match="No verified copy"):
        made.edit("pdf", source, [{"action": action, "target": target, "x": x, "y": y}])
