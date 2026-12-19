"""ACP error categories and ordered, validated prompt content."""

from __future__ import annotations

from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from jarvis.client import project, trust
from jarvis.client.gate import project_path
from jarvis.operations import inert

if TYPE_CHECKING:
    from jarvis.client.client import GatewayError
    from jarvis.client.runtime import TesterRuntime

_MAX_BLOCKS = 128
_MAX_PROMPT = 128 * 1024
_MAX_URI = 4096

AUTH = (-32000, "Run jarvis login in a terminal, then start a new editor thread.")
BUSY = (-32003, "This session is busy.")
FAILED = (-32005, "The gateway could not finish the reply. Check any completed actions.")


def gateway_error(exc: GatewayError) -> tuple[int, str]:
    """Keep server messages, request contents and credentials off the protocol."""
    if exc.status == HTTPStatus.UNAUTHORIZED or exc.code in {
        "invalid_token",
        "invalid_grant",
        "expired_token",
    }:
        return AUTH
    if exc.status == HTTPStatus.TOO_MANY_REQUESTS:
        return -32004, "The gateway usage or rate limit was reached."
    if exc.code == "busy":
        return -32006, "The gateway is busy."
    return FAILED


@dataclass(frozen=True, slots=True)
class Prompt:
    """Keep file references separate from the user's authority while preserving block order."""

    text: str
    typed: str
    references: str


def _reference(runtime: TesterRuntime, block: dict[str, Any]) -> str:
    uri, name = block.get("uri"), block.get("name")
    if not isinstance(uri, str) or len(uri) > _MAX_URI or not isinstance(name, str) or not name:
        raise ValueError
    parsed = urlsplit(uri)
    read = runtime.registry.get("read_file")
    if not read or not runtime.gate.allowed():
        raise ValueError
    if (
        parsed.scheme != "file"
        or parsed.netloc
        or parsed.query
        or parsed.fragment
        or not uri.isprintable()
    ):
        raise ValueError
    file = Path.from_uri(uri)
    rel = file.relative_to(runtime.folder)
    value = rel.as_posix()
    if (
        len(value) > read.parameters["properties"]["path"]["maxLength"]
        or not value.isprintable()
        or trust.display_folder(value) != value
        or project_path(runtime.folder, value) != file
    ):
        raise ValueError
    with project.parent(runtime.folder, rel) as fd:
        project.image(file, fd)
    return value


def extract(runtime: TesterRuntime, raw: object) -> Prompt:
    """Validate all blocks before making a model request. Never fetch or inline file contents.

    Raises:
        ValueError: empty, unsupported or oversized input, or an unavailable reference.
        TypeError: a prompt block is not an object.
    """
    if isinstance(raw, str):
        raw = [{"type": "text", "text": raw}]
    if not isinstance(raw, list) or len(raw) > _MAX_BLOCKS:
        raise ValueError
    parts: list[str] = []
    typed: list[str] = []
    links: list[str] = []
    for item in raw:
        if not isinstance(item, dict):
            raise TypeError
        if item.get("type") == "text" and isinstance(item.get("text"), str):
            typed.append(item["text"])
            parts.append(item["text"])
        elif item.get("type") == "resource_link":
            ref = _reference(runtime, item)
            links.append(ref)
            parts.append(f'<data origin="file">Project reference: {inert(ref)}</data>')
        else:
            raise ValueError
    text = "\n".join(parts).strip()
    if not text or len(text) > _MAX_PROMPT or "\0" in text:
        raise ValueError
    return Prompt(text, "\n".join(typed), "\n".join(links))
