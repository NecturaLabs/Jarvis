"""Create and edit ordinary text widgets and simple text runs in local PDFs."""

from __future__ import annotations

from io import BytesIO
from typing import Any

# Load filters with configuration so both resolve helpers on the same PATH.
import pypdf.filters
from pypdf import PdfWriter
from pypdf.errors import PyPdfError
from pypdf.generic import (
    ArrayObject,
    DictionaryObject,
    NameObject,
    NumberObject,
    RectangleObject,
    TextStringObject,
)


def font() -> DictionaryObject:
    """Use the standard Helvetica resource for simple Latin forms."""
    return DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
            NameObject("/Encoding"): NameObject("/WinAnsiEncoding"),
        }
    )


def _init(writer: PdfWriter) -> DictionaryObject:
    root = writer.root_object
    if "/AcroForm" not in root:
        fonts = DictionaryObject({NameObject("/Helv"): font()})
        root[NameObject("/AcroForm")] = DictionaryObject(
            {
                NameObject("/Fields"): ArrayObject(),
                NameObject("/DA"): TextStringObject("/Helv 11 Tf 0 g"),
                NameObject("/DR"): DictionaryObject({NameObject("/Font"): fonts}),
            }
        )
    form = root["/AcroForm"]
    if not isinstance(form, DictionaryObject) or "/XFA" in form or "/CO" in form:
        raise ValueError("Unsupported form.")
    return form


def _text(writer: PdfWriter, target: str, value: str, *, optional: bool = False) -> None:
    found = 0
    for page in writer.pages:
        content = page.get_contents()
        if content is None:
            continue
        updated = False
        for operands, operator in content.operations:
            if operator == b"Tj" and isinstance(operands[0], TextStringObject):
                old = str(operands[0])
                if target in old and (not optional or old.strip() == target):
                    found += old.count(target)
                    operands[0] = TextStringObject(old.replace(target, value))
                    updated = True
        if updated:
            content.operations = content.operations
            page.replace_contents(content)
    if found != 1 and not (optional and found == 0):
        raise ValueError("Need one simple text match.")


def _add(writer: PdfWriter, form: DictionaryObject, change: dict[str, Any]) -> None:
    name = change["target"]
    x, y = change["x"], change["y"]
    page = writer.pages[change.get("page", 1) - 1]
    width = change.get("width", 180)
    if x + width > page.mediabox.right or y + 22 > page.mediabox.top:
        raise ValueError("Field outside page.")
    for ref in page.get("/Annots", []):
        a, b, c, d = ref.get_object()["/Rect"]
        if a < x + width and b < y + 22 and c > x and d > y:
            raise ValueError("Field overlaps another control.")
    widget = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject("/Widget"),
            NameObject("/FT"): NameObject("/Tx"),
            NameObject("/T"): TextStringObject(name),
            NameObject("/F"): NumberObject(4),
            NameObject("/DA"): TextStringObject("/Helv 11 Tf 0 g"),
            NameObject("/Rect"): RectangleObject([x, y, x + width, y + 22]),
        }
    )
    added = writer.add_annotation(page, widget)
    fields = form["/Fields"]
    if not isinstance(fields, ArrayObject):
        raise TypeError("Invalid form.")
    fields.append(added.indirect_reference)


def _change(writer: PdfWriter, change: dict[str, Any]) -> None:
    action = change["action"]
    target = change["target"]
    value = change.get("value", "")
    if action in {"replace", "redact"}:
        _text(writer, target, "[REDACTED]" if action == "redact" else value)
        return
    form = _init(writer)
    fields = form["/Fields"]
    if not isinstance(fields, ArrayObject):
        raise TypeError("Invalid form.")
    matches = [ref for ref in fields if ref.get_object().get("/T") == target]
    if action == "add" and not matches:
        _add(writer, form, change)
        matches = [fields[-1]]
    elif len(matches) != 1 or action == "add":
        raise ValueError("Need one form field.")
    field = matches[0].get_object()
    if field.get("/FT") != "/Tx" or "/Kids" in field or "/AA" in field:
        raise ValueError("Only plain text fields are supported.")
    pages = [p for p in writer.pages if matches[0] in p.get("/Annots", [])]
    if len(pages) != 1:
        raise ValueError("Invalid widget.")
    page = pages[0]
    if action == "remove":
        fields.remove(matches[0])
        annotations = page["/Annots"]
        if not isinstance(annotations, ArrayObject):
            raise TypeError("Invalid annotations.")
        annotations.remove(matches[0])
        _text(writer, target, "", optional=True)
        return
    for key in ("/DV", "/RV", "/AP"):
        field.pop(key, None)
    writer.update_page_form_field_values(page, {target: value}, auto_regenerate=False)


def edit(data: bytes, changes: list[dict[str, Any]]) -> bytes:
    """Rewrite a simple PDF, discarding unreachable objects and superseded appearances.

    Raises:
        ValueError: unsupported file, changes or fields.
    """
    try:
        return _rewrite(data, changes)
    except (PyPdfError, TypeError, KeyError, IndexError, AttributeError, RecursionError) as exc:
        raise ValueError("Unsupported PDF.") from exc


def _rewrite(data: bytes, changes: list[dict[str, Any]]) -> bytes:
    writer = PdfWriter(clone_from=BytesIO(data))
    if any(key in writer.root_object for key in ("/OpenAction", "/Names", "/Perms", "/AA")):
        raise ValueError("Active PDF.")
    for change in changes:
        _change(writer, change)
    writer.metadata = None
    writer.root_object.pop("/Metadata", None)
    writer.compress_identical_objects(remove_duplicates=False, remove_unreferenced=True)
    out = BytesIO()
    writer.write(out)
    check = pypdf.PdfReader(out, strict=True)
    values = check.get_form_text_fields() or {}
    for change in changes:
        key = change["target"]
        if change["action"] == "remove" and key in values:
            raise ValueError("Field still present.")
        if change["action"] in {"set", "add", "clear"} and values.get(key) != change.get(
            "value", ""
        ):
            raise ValueError("Field not saved.")
    return out.getvalue()
