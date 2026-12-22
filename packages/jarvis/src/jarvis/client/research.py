"""Typed, read-only research requests sent to the signed-in Jarvis gateway."""

from __future__ import annotations

from typing import Any, Final

_SEARCH_ROUTE = "/gateway/v1/web/search"
_READ_ROUTE = "/gateway/v1/web/read"
_REDDIT_SEARCH = "/gateway/v1/reddit/search"
_REDDIT_READ = "/gateway/v1/reddit/read"
ROUTES: Final = {
    _SEARCH_ROUTE: "web_search",
    _READ_ROUTE: "web_read",
    _REDDIT_SEARCH: "reddit_search",
    _REDDIT_READ: "reddit_read",
}
_QUERY_LIMIT = 200
_QUERY: Final = {"type": "string", "minLength": 1, "maxLength": _QUERY_LIMIT}

_LOOKUPS: Final = {
    "reddit_search": {
        "type": "object",
        "properties": {
            "query": _QUERY,
            "subreddit": {
                "type": "string",
                "pattern": r"(?:r/)?[a-zA-Z0-9_]{2,21}",
                "maxLength": 23,
            },
            "count": {"type": "integer", "minimum": 1, "maximum": 8},
        },
        "required": ["query"],
        "additionalProperties": False,
    },
    "reddit_read": {
        "type": "object",
        "properties": {
            "post_id": {"type": "string", "pattern": "[a-zA-Z0-9]{1,12}", "maxLength": 12}
        },
        "required": ["post_id"],
        "additionalProperties": False,
    },
    "web_search": {
        "type": "object",
        "properties": {
            "query": _QUERY,
            "count": {"type": "integer", "minimum": 1, "maximum": 8},
        },
        "required": ["query"],
        "additionalProperties": False,
    },
    "web_read": {
        "type": "object",
        "properties": {
            "url": {"type": "string", "minLength": 1, "maxLength": 2000},
            "find": _QUERY,
        },
        "required": ["url"],
        "additionalProperties": False,
    },
}


def lookup_schema(name: str) -> dict[str, Any]:
    """Limit client calls to fields that work across separate gateway requests."""
    return _LOOKUPS[name]
