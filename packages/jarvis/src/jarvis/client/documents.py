"""Shared field selectors and permission checks for local document copies."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from jarvis.client import gate, project
from jarvis.client.recovery import digest
from jarvis.grounding import taken_from
from jarvis.operations import Operation, Result, current_request

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

type Converter = Callable[[bytes, str, dict[str, Any]], tuple[bytes, str]]


@dataclass(frozen=True, slots=True)
class Workspace:
    """Web workers supply their own request-bound reader and create-only writer."""

    allowed: Callable[[], bool]
    save: Callable[[Path | None, Path, Callable[[bytes], tuple[bytes, str]]], str]


type Access = gate.CommandGate | Workspace
type Conversion = tuple[bytes, int, dict[str, int]]

PATTERNS = {
    "phone": re.compile(
        r"(?<!\d)(?:(?:\+?1[ .-]?)?\(?\d{3}\)?[ .-]?\d{3}[ .-]?\d{4}|"
        r"\+\d(?:[ .()-]?\d){7,14})(?:\s*(?:ext\.?|x)\s*\d+)?(?!\d)",
        re.IGNORECASE,
    ),
    "email": re.compile(r"[\w.+%-]+@[\w.-]+\.\w+"),
    "date_of_birth": re.compile(
        r"(?:\d{1,4}[-/. ](?:\d{1,2}|[a-z]{3,9})[-/. ]\d{2,4}|[a-z]{3,9} \d{1,2},? \d{4})\b",
        re.IGNORECASE,
    ),
    "record_number": re.compile(r"(?=[\w-]*\d)[\w-]+", re.IGNORECASE),
}
LABELS = {
    "date_of_birth": re.compile(r"\b(?:date of birth|birth date|dob)\b[: #]*", re.IGNORECASE),
    "record_number": re.compile(
        r"\b(?:(?:medical )?record (?:number|id)|mrn)\b[: #]*", re.IGNORECASE
    ),
}


def matches(text: str, field: str, *, labeled: bool = False) -> list[tuple[int, int]]:
    """Match free text contacts, with a label required for ambiguous dates and IDs."""
    pattern = PATTERNS[field]
    if field not in LABELS or labeled:
        return [m.span() for m in pattern.finditer(text)]
    return [
        (
            label.start()
            if field == "record_number" and value.group().startswith("-")
            else value.start(),
            value.end(),
        )
        for label in LABELS[field].finditer(text)
        if (value := pattern.match(text, label.end()))
    ]


def _read(root: Path, rel: Path) -> project.Image:
    with project.parent(root, rel) as fd:
        return project.image(root / rel, fd, binary=True)


PATH = {"type": "string", "minLength": 1, "maxLength": 512}


def _allowed(name: str, access: Access) -> bool:
    request = current_request()
    return access.allowed() and not (
        request
        and (
            request.cancelled()
            or request.blocked.intersection({name, "read_file", "write_file", "run_command"})
        )
    )


def _authorize_inputs(args: dict[str, Any]) -> None:
    request = current_request()
    if not request or not request.heard_text:
        return
    heard = [(h.origin, h.text) for h in request.heard_text]
    for item in args.get("changes", []) + args.get("fields", []):
        if isinstance(item, dict) and any(
            taken_from(str(item[key]), request.words, heard)
            for key in ("name", "target", "value")
            if key in item
        ):
            raise ValueError("Untrusted document instruction.")


def _refuse(name: str) -> Result:
    if request := current_request():
        request.blocked.update({"write_file", "run_command", name})
    return Result("Document change refused. Stop.", ok=False, category="denied")


def _register(name: str, settings: dict[str, Any]) -> Operation:
    match name:
        case "create_document":
            return Operation("create_document", **settings)
        case "edit_document":
            return Operation("edit_document", **settings)
        case "redact_pdf":
            return Operation("redact_pdf", **settings)
        case "redact_xlsx":
            return Operation("redact_xlsx", **settings)
        case "redact_docx":
            return Operation("redact_docx", **settings)
        case _:
            raise ValueError("Unknown document operation.")


def _validate_format(ext: str) -> None:
    if ext not in {"docx", "xlsx", "pdf"}:
        raise ValueError("Unsupported format.")


def local_tool(  # ruff: ignore[too-many-parameters] - typed operation factory with shared access checks
    root: Path,
    access: Access,
    name: str,
    description: str,
    props: dict[str, Any],
    *,
    convert: Converter,
) -> Operation:
    """Bind one document change to the source revision and a new destination."""

    def run(args: dict[str, Any]) -> Result:
        if not _allowed(name, access):
            return Result("Document access blocked. Stop and report.", ok=False, category="blocked")
        _authorize_inputs(args)
        source = (
            gate.project_path(root, args["path"]).relative_to(root) if "path" in props else None
        )
        dest = gate.project_path(root, args["output"]).relative_to(root)
        ext = dest.suffix.lower().removeprefix(".")
        _validate_format(ext)
        if (
            (root / dest).exists()
            or (source and source.suffix.lower() != dest.suffix.lower())
            or (name.startswith("redact_") and name != "redact_" + ext)
        ):
            return Result("Choose a new output with the same supported extension.", ok=False)
        if isinstance(access, Workspace):
            report = access.save(source, dest, lambda data: convert(data, ext, args))
            return Result("Created in Files. " + report, acted=True, dispatched=True)
        before = _read(root, source) if source else None
        output = project.document_edit(root, dest, access)
        summary = f"{name} {source or ''} into new {dest}. "
        summary += str(args.get("changes", args.get("fields", "")))
        if not access.approve(summary, private=True):
            return _refuse(name)
        if not _allowed(name, access) or (source and before != _read(root, source)):
            raise ValueError(project.STALE)
        data, report = convert(before.data if before else b"", ext, args)
        if not _allowed(name, access) or (source and before != _read(root, source)):
            raise ValueError(project.STALE)
        output.data = data
        output.commit({"path": dest.as_posix(), "sha256": digest(data)})
        return Result("New local copy verified. " + report, acted=True, dispatched=True)

    def dispatch(args: dict[str, Any]) -> Result:
        try:
            return run(args)
        except OSError, ValueError, OverflowError, KeyError, RecursionError:
            return Result(
                "No verified copy. Check format, field matches, limits and source. "
                "Stop without shell fallback or sharing contents.",
                ok=False,
            )

    return _register(
        name,
        {
            "description": description,
            "run": dispatch,
            "parameters": {
                "type": "object",
                "properties": props,
                "required": list(props),
                "additionalProperties": False,
            },
            "hashed": frozenset(props),
            "targets": tuple(k for k in props if k in {"path", "output", "title"}),
            "offered": access.allowed,
            "audit_text": False,
        },
    )


def operation(  # ruff: ignore[too-many-parameters] - one converter and report per format
    root: Path,
    access: Access,
    kind: str,
    description: str,
    *,
    convert: Callable[[bytes, set[str]], Conversion],
    report: str,
) -> Operation:
    """Register field detection with value-free reporting."""

    def redact(data: bytes, _ext: str, args: dict[str, Any]) -> tuple[bytes, str]:
        fields = set(args["fields"])
        if not fields or not fields <= PATTERNS.keys():
            raise ValueError("Unsupported field.")
        result, units, counts = convert(data, fields)
        changes = ", ".join(f"{k} {counts[k]}" for k in sorted(fields))
        return result, (
            f"{units} {report} Matches removed: {changes}. "
            "Original unchanged. Review for missed formats before sharing."
        )

    return local_tool(
        root,
        access,
        "redact_" + kind,
        description,
        {
            "path": PATH,
            "output": PATH,
            "fields": {
                "type": "array",
                "items": {"type": "string", "enum": list(PATTERNS)},
                "minItems": 1,
                "maxItems": len(PATTERNS),
            },
        },
        convert=redact,
    )
