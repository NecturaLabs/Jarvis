"""Typed, read-only research requests sent to the signed-in Jarvis gateway."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

from jarvis.client.client import GatewayError, _extract_error, _json_object
from jarvis.operations import Operation, Result
from jarvis.policy import Origin

if TYPE_CHECKING:
    from jarvis.client.client import TokenSession

ROUTES: Final = {"/gateway/v1/web/search": "web_search", "/gateway/v1/web/read": "web_read"}
_QUERY: Final = {"type": "string", "minLength": 1, "maxLength": 200}


def _request(session: TokenSession, path: str, args: dict[str, Any]) -> Result:
    try:
        response = session.request("POST", path, json_body=args)
        if response.is_error:
            _, message = _extract_error(response)
            return Result(message, origin=Origin.WEB, ok=False)
        body = _json_object(response)
    except GatewayError as exc:
        return Result(str(exc), origin=Origin.WEB, ok=False)
    text = body.get("text")
    if not isinstance(text, str) or not text.strip():
        return Result("The search server returned no usable text.", origin=Origin.WEB, ok=False)
    return Result(text, origin=Origin.WEB, ok=body.get("ok") is True)


def operations(session: TokenSession) -> list[Operation]:
    """Offer the two public web tools. The server validates the same bounded schemas."""
    return [
        Operation(
            "web_search",
            "Search the web for current information, news and sources. Use short search terms. "
            "Use the results before searching again. Read a source with web_read by full URL.",
            {
                "type": "object",
                "properties": {
                    "query": _QUERY,
                    "count": {"type": "integer", "minimum": 1, "maximum": 8},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            lambda args: _request(session, "/gateway/v1/web/search", args),
            side_effect=False,
            contained=True,
            sends_out=True,
            slow=True,
            concurrent=True,
            first_note=(
                "For a simple lookup, the search is complete. Answer now or web_read a "
                "relevant URL. Report stale or unrelated results. Search again only for "
                "a different question or deeper research."
            ),
            hashed=frozenset({"query"}),
            audit_text=False,
        ),
        Operation(
            "web_read",
            "Read a public web page by full URL. Optional find selects relevant passages.",
            {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "minLength": 1, "maxLength": 2000},
                    "find": _QUERY,
                },
                "required": ["url"],
                "additionalProperties": False,
            },
            lambda args: _request(session, "/gateway/v1/web/read", args),
            side_effect=False,
            contained=True,
            sends_out=True,
            slow=True,
            concurrent=True,
            hashed=frozenset({"url", "find"}),
            audit_text=False,
        ),
    ]
