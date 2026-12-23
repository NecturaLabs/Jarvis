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
    ByteStringObject,
    ContentStream,
    DictionaryObject,
    IndirectObject,
    NameObject,
    NumberObject,
    PdfObject,
    RectangleObject,
    StreamObject,
    TextStringObject,
)

MARKER = "[REDACTED]"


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


def _drawn(content: ContentStream) -> str:
    """Return all the text that a page or a part of one draws, without its spaces."""
    shown = []
    for operands, operator in content.operations:
        if operator in {b"Tj", b"TJ", b"'", b'"'}:
            parts = operands[-1] if isinstance(operands[-1], ArrayObject) else operands
            shown.extend(str(part) for part in parts if isinstance(part, TextStringObject))
    return "".join("".join(shown).split())


def _scrub(value: Any, target: str) -> bool:  # ruff: ignore[any-type] - any object of a PDF
    """Take a phrase out of the strings below an object that lie in the object itself."""
    found = False
    items = value.items() if isinstance(value, dict) else enumerate(value)
    for key, raw in list(items):
        if isinstance(raw, TextStringObject | ByteStringObject):
            text = raw if isinstance(raw, str) else raw.decode("cp1252", "replace")
            if target in text:
                value[key] = TextStringObject(text.replace(target, MARKER))
                found = True
        elif isinstance(raw, DictionaryObject | ArrayObject):
            found |= _scrub(raw, target)
    return found


def _objects(root: DictionaryObject) -> list[PdfObject]:
    """Return every array and dictionary that the file reaches from its root."""
    found: dict[int, PdfObject] = {}
    waiting: list[Any] = [root]
    while waiting:
        one = waiting.pop()
        one = one.get_object() if isinstance(one, IndirectObject) else one
        if id(one) in found or not isinstance(one, DictionaryObject | ArrayObject):
            continue
        found[id(one)] = one
        waiting.extend(one.values() if isinstance(one, DictionaryObject) else one)
    return list(found.values())


def _hide(writer: PdfWriter, target: str) -> None:
    """Take a phrase also out of outlines, notes, field values and what is said for a screen reader.

    Raises:
        ValueError: it may still be shown, or be in a file inside this one.
    """
    bare = "".join(target.split())
    contents = set()
    for page in writer.pages:
        raw = page.get("/Contents")
        whole = raw.get_object() if raw is not None else None
        contents.update(
            id(one.get_object()) for one in whole or [] if isinstance(whole, ArrayObject)
        )
        contents.add(id(whole))
        content = page.get_contents()
        if content is None:
            continue
        if bare in _drawn(content):
            raise ValueError("The phrase is still shown.")
        operations = content.operations
        said = [o for o, operator in operations if operator in {b"BDC", b"DP"}]
        if sum(_scrub(operands, target) for operands in said):
            content.operations = operations
            page.replace_contents(content)
    for one in _objects(writer.root_object):
        _scrub(one, target)
        if not isinstance(one, StreamObject) or id(one) in contents:
            continue
        if one.get("/Type") == "/EmbeddedFile":
            raise ValueError("A file inside the PDF.")
        if one.get("/Subtype") == "/Form" and bare in _drawn(ContentStream(one, writer)):
            raise ValueError("The phrase is still shown.")


def _strip(root: DictionaryObject) -> None:
    """Drop what programs keep of the file beside what it shows."""
    for one in _objects(root):
        if isinstance(one, DictionaryObject):
            for key in ("/Metadata", "/PieceInfo", "/Thumb"):
                one.pop(key, None)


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
        _text(writer, target, MARKER if action == "redact" else value)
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
    _strip(writer.root_object)
    for change in changes:
        if change["action"] == "redact":
            _hide(writer, change["target"])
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
        if change["action"] == "redact":
            text = "".join("".join(page.extract_text().split()) for page in check.pages)
            if "".join(key.split()) in text:
                raise ValueError("The phrase is still shown.")
    return out.getvalue()
