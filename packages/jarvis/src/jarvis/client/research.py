"""Typed, read-only research requests sent to the signed-in Jarvis gateway."""

from __future__ import annotations

import re
from typing import Any, Final
from urllib.parse import urlsplit

from jarvis.client.client import GatewayError, TokenSession, _extract_error, _json_object
from jarvis.operations import Operation, Result
from jarvis.policy import Origin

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
    if path == _READ_ROUTE and body.get("ok") is False:
        return _unreadable(session, args, text)
    return Result(text, origin=Origin.WEB, ok=body.get("ok") is True)


_REDDIT_PATH = re.compile(
    r"/r/([A-Za-z0-9_]{2,21})(?:/(?:new|hot|top|rising|comments/([a-z0-9]{1,12})(?:/[^/]*)?))?/?"
)
_SEARCH_ROUTE = "/gateway/v1/web/search"
_READ_ROUTE = "/gateway/v1/web/read"


def _reddit_query(address: str) -> str:
    try:
        page = urlsplit(address)
    except ValueError:
        return ""
    if page.scheme not in {"http", "https"} or page.netloc.lower() not in {
        "reddit.com",
        "old.reddit.com",
        "www.reddit.com",
        "m.reddit.com",
    }:
        return ""
    match = _REDDIT_PATH.fullmatch(page.path)
    if not match:
        return ""
    sub, post = match.groups()
    return f"site:reddit.com/r/{sub}" + (f"/comments/{post}" if post else "")


def _unreadable(session: TokenSession, args: dict[str, Any], text: str) -> Result:
    """Use only public path identifiers for an indexed fallback. Never forward query strings."""
    result = Result(text, origin=Origin.WEB, ok=False)
    if not text.startswith(
        (
            "Could not complete the web lookup.",
            "Reddit thread is not archived",
            "Reddit archive is unavailable",
            "The site refused this page",
            "This page has no readable text",
        )
    ):
        return result
    query = _reddit_query(str(args.get("url", "")))
    if not query:
        return result
    found = _request(session, _SEARCH_ROUTE, {"query": query, "count": 5})
    if not found.ok:
        return Result(
            f"{result.text} Search fallback failed: {found.text}", origin=Origin.WEB, ok=False
        )
    return Result(
        "Reddit page unavailable. Search snippets only. The feed and comments are unverified. "
        "Check dates before describing recent activity.\n" + found.text,
        origin=Origin.WEB,
        ok=False,
    )


def operations(session: TokenSession) -> list[Operation]:
    """Offer the two public web tools. The server validates the same bounded schemas."""
    return [
        Operation(
            "web_search",
            "Search the web for current information, news and sources. Use short search terms. "
            "Use site:reddit.com/r/NAME for a subreddit. Use the results before searching "
            "again. Read a source with web_read by full URL.",
            {
                "type": "object",
                "properties": {
                    "query": _QUERY,
                    "count": {"type": "integer", "minimum": 1, "maximum": 8},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            lambda args: _request(session, _SEARCH_ROUTE, args),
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
            "Read a public web page by full URL. Optional find selects relevant passages. "
            "For Reddit use post links. If unavailable, the gateway may supply indexed snippets.",
            {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "minLength": 1, "maxLength": 2000},
                    "find": _QUERY,
                },
                "required": ["url"],
                "additionalProperties": False,
            },
            lambda args: _request(session, _READ_ROUTE, args),
            side_effect=False,
            contained=True,
            sends_out=True,
            slow=True,
            concurrent=True,
            hashed=frozenset({"url", "find"}),
            audit_text=False,
        ),
    ]
