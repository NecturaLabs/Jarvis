"""Typed, local, create-only document outputs."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from jarvis.client import document_create, documents, forms, office

if TYPE_CHECKING:
    from pathlib import Path

    from jarvis.client.gate import CommandGate
    from jarvis.operations import Operation


def _create(_data: bytes, ext: str, args: dict[str, Any]) -> tuple[bytes, str]:
    data = document_create.create(ext, args)
    return data, f"Created {ext} with {len(args['fields'])} editable fields."


def _edit(data: bytes, ext: str, args: dict[str, Any]) -> tuple[bytes, str]:
    for item in args["changes"]:
        action = item["action"]
        if action in {"clear", "remove", "redact"} and item.get("value"):
            raise ValueError("Unexpected value.")
        if action in {"set", "replace"} and "value" not in item:
            raise ValueError("Missing value.")
    result = {"pdf": forms.edit, "xlsx": office.edit_excel, "docx": office.edit_word}[ext](
        data, args["changes"]
    )
    return (
        result,
        f"Applied {len(args['changes'])} changes. Source unchanged. Check layout before sharing.",
    )


def operations(root: Path, gate: CommandGate) -> list[Operation]:
    """Expose creation and editing independently of automatic field detection."""
    value = {"type": "string", "maxLength": 512}
    number = {"type": "integer", "minimum": 0, "maximum": 14400}
    fields = {
        "type": "object",
        "properties": {"name": {"type": "string", "minLength": 1, "maxLength": 64}, "value": value},
        "required": ["name"],
        "additionalProperties": False,
    }
    change = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["set", "clear", "add", "remove", "replace", "redact"],
            },
            "target": documents.PATH,
            "value": value,
            "page": {**number, "minimum": 1},
            "x": number,
            "y": number,
            "width": {**number, "minimum": 1},
        },
        "required": ["action", "target"],
        "additionalProperties": False,
    }
    return [
        documents.local_tool(
            root,
            gate,
            "create_document",
            "Create a local form from a title and name/value pairs. PDF with text "
            "widgets, DOCX table or XLSX Sheet1 with title then fields in columns A and "
            "B.",
            {
                "output": documents.PATH,
                "title": {"type": "string", "minLength": 1, "maxLength": 80},
                "fields": {"type": "array", "items": fields, "minItems": 1, "maxItems": 16},
            },
            convert=_create,
        ),
        documents.local_tool(
            root,
            gate,
            "edit_document",
            "Save a new local copy. Set, clear (blank), add or remove a PDF text field by"
            " name, DOCX table row by label or XLSX cell by Sheet!A1. PDF add needs x,y "
            "from bottom left in points. Replace exact unique text in Word or simple PDF."
            " Redact replaces a phrase or Excel cell with [REDACTED].",
            {
                "path": documents.PATH,
                "output": documents.PATH,
                "changes": {"type": "array", "items": change, "minItems": 1, "maxItems": 32},
            },
            convert=_edit,
        ),
    ]
