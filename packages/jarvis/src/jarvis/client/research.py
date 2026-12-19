"""Typed, read-only research requests sent to the signed-in Jarvis gateway."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any, Final
from urllib.parse import urlsplit

from jarvis.client.client import GatewayError, TokenSession, _extract_error, _json_object
from jarvis.operations import Operation, Result, current_request
from jarvis.policy import Origin
from jarvis.web.reddit import reddit_thread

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


def _request(
    session: TokenSession, path: str, args: dict[str, Any], *, denied: frozenset[str] = frozenset()
) -> Result:
    if path == _READ_ROUTE and "reddit_read" in denied and reddit_thread(args["url"]):
        return Result(
            "Reddit read disabled.",
            origin=Origin.WEB,
            ok=False,
            category="denied",
            reason="tool_disabled",
        )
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
    if path == _READ_ROUTE and body.get("ok") is False and "web_search" not in denied:
        return _unreadable(session, args, text, denied)
    ok = body.get("ok") is True
    reference = ""
    if ok and path == _READ_ROUTE:
        address = str(args["url"])
        reference = address.partition("#")[0].partition("?")[0]
    return Result(text, origin=Origin.WEB, ok=ok, reference=reference)


_REDDIT_PATH = re.compile(
    r"/r/([A-Za-z0-9_]{2,21})(?:/(?:new|hot|top|rising|comments/([a-z0-9]{1,12})(?:/[^/]*)?))?/?"
)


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


# A public listing may have a short language or product prefix. Never put an
# arbitrary article slug, account path, query string or find phrase in a search.
_LISTING = re.compile(
    r"(?P<section>(?:/[a-z]{2,20})?/(?:news|announcements|blog|updates?|releases?|changelog|patch-notes)"
    r"(?:/(?:updates?|maintenance|announcements|events?|patch-notes))?)"
    r"(?:/(?P<article>[0-9]{1,10})(?:/[a-z0-9-]+)?)?/?"
)
_PUBLIC_SITE = re.compile(r"(?:[a-z0-9][a-z0-9-]{0,62}\.)+[a-z]{2,24}")
_SEARCH_ITEM = re.compile(r"(?m)^\d+\. [^\n]+\n   (https?://\S+)\n   [^\n]+")


def _indexed(session: TokenSession, address: str, failure: Result) -> Result:
    """Recover matching indexed entries when a public listing needs JavaScript."""
    try:
        page = urlsplit(address)
    except ValueError:
        return failure
    host = page.netloc.lower()
    listing = _LISTING.fullmatch(page.path)
    if (
        not listing
        or page.scheme not in {"https", "http"}
        or not _PUBLIC_SITE.fullmatch(host)
        or host.endswith(
            (".local", ".internal", ".lan", ".home", ".arpa", ".localhost", ".onion", ".reddit.com")
        )
        or host == "reddit.com"
    ):
        return failure
    section = listing["section"]
    prefix = section + ("/" + listing["article"] if listing["article"] else "")
    query = f"site:{host}{prefix}"
    if not listing["article"]:
        since = (datetime.now(UTC).date() - timedelta(days=90)).replace(day=1)
        query += f" after:{since}"
    if len(query) > _QUERY_LIMIT:
        return failure
    found = _request(session, _SEARCH_ROUTE, {"query": query, "count": 5})
    if (
        not found.ok
        and not listing["article"]
        and found.text.startswith("Search is unavailable right now.")
    ):
        # Some engines only support a host in site: and treat date filters as literal text.
        terms = section.replace("/", " ")
        if section.endswith(("/news/update", "/news/updates")):
            terms += " patch notes"
        found = _request(session, _SEARCH_ROUTE, {"query": f"site:{host}{terms}", "count": 5})
    if not found.ok:
        return Result(
            f"{failure.text} Search fallback failed: {found.text}", origin=Origin.WEB, ok=False
        )
    matches = _section_links(found.text, host, prefix)
    if not matches:
        return failure
    return Result(
        "Indexed search snippets only. The original page did not return readable text.\n"
        "Check dates and cite the listed links.\n" + "\n".join(matches),
        origin=Origin.WEB,
    )


def _section_links(text: str, host: str, prefix: str) -> list[str]:
    matches = []
    for item in _SEARCH_ITEM.finditer(text):
        try:
            link = urlsplit(item[1])
        except ValueError:
            continue
        if link.netloc.lower() == host and (
            link.path == prefix or link.path.startswith(prefix + "/")
        ):
            matches.append(item[0])
    return matches


def _unreadable(
    session: TokenSession, args: dict[str, Any], text: str, denied: frozenset[str]
) -> Result:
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
    address = str(args.get("url", ""))
    query = _reddit_query(address)
    if not query and text.startswith("This page has no readable text"):
        return _indexed(session, address, result)
    if not query or "reddit_search" in denied:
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


def operations(session: TokenSession, *, denied: frozenset[str] = frozenset()) -> list[Operation]:
    """Offer public lookups. The gateway validates the same bounded schemas."""

    def available() -> bool:
        request = current_request()
        return not request or "write_file" not in request.blocked

    def hint(tool: str, text: str) -> str:
        return "" if tool in denied else text

    return [
        Operation(
            "reddit_search",
            "Find Reddit discussions, recommendations and experiences. Optionally limit to a "
            "subreddit."
            + hint(
                "reddit_read", " Use reddit_read with a returned post_id for the post and comments."
            ),
            lookup_schema("reddit_search"),
            lambda args: _request(session, _REDDIT_SEARCH, args),
            side_effect=False,
            contained=True,
            sends_out=True,
            offered=available,
            slow=True,
            concurrent=True,
            hashed=frozenset({"query", "subreddit"}),
            audit_text=False,
        ),
        Operation(
            "reddit_read",
            "Read a Reddit post and top comments by post_id."
            + hint("reddit_search", " Use the ID from reddit_search, not the result number."),
            lookup_schema("reddit_read"),
            lambda args: _request(session, _REDDIT_READ, args),
            side_effect=False,
            contained=True,
            sends_out=True,
            offered=available,
            slow=True,
            concurrent=True,
            hashed=frozenset({"post_id"}),
            audit_text=False,
        ),
        Operation(
            "web_search",
            "Search the web for current information, news and sources. Use short search terms. "
            "Use the results before searching again."
            + hint("reddit_search", " For Reddit use reddit_search.")
            + hint("web_read", " Read a source with web_read by full URL."),
            lookup_schema("web_search"),
            lambda args: _request(session, _SEARCH_ROUTE, args),
            side_effect=False,
            contained=True,
            sends_out=True,
            offered=available,
            slow=True,
            concurrent=True,
            first_note=(
                "For a simple lookup, the search is complete. Answer now"
                + hint("web_read", " or web_read a relevant URL")
                + ". Report stale or unrelated results. Search again only for "
                "a different question or deeper research."
            ),
            hashed=frozenset({"query"}),
            audit_text=False,
        ),
        Operation(
            "web_read",
            "Read a public web page by full URL. Optional find selects relevant passages. "
            + hint("reddit_read", "For Reddit post IDs use reddit_read."),
            lookup_schema("web_read"),
            lambda args: _request(session, _READ_ROUTE, args, denied=denied),
            side_effect=False,
            contained=True,
            sends_out=True,
            offered=available,
            slow=True,
            concurrent=True,
            hashed=frozenset({"url", "find"}),
            audit_text=False,
        ),
    ]
