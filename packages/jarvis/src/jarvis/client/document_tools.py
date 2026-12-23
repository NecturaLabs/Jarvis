"""Typed, local, create-only document outputs."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from jarvis.client import document_create, documents, forms, office

if TYPE_CHECKING:
    from pathlib import Path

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


def operations(root: Path, gate: documents.Workspace) -> list[Operation]:
    """Expose creation and editing independently of automatic field detection."""
    return [
        documents.local_tool(root, gate, "create_document", convert=_create),
        documents.local_tool(root, gate, "edit_document", convert=_edit),
    ]
