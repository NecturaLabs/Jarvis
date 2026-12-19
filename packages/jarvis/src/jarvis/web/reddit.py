"""Identify Reddit thread URLs consistently in the client and on the host."""

import re
from urllib.parse import urlsplit

_REDDIT_POST = re.compile(r"^/r/(?P<sub>[A-Za-z0-9_]{2,21})/comments/(?P<id>[a-z0-9]{1,12})(?:/|$)")


def reddit_thread(url: str) -> tuple[str, str] | None:
    """Return the post id and subreddit of a Reddit thread's address, or None for anything else."""
    try:
        parts = urlsplit(url.strip())
        host = parts.hostname or ""
    except ValueError:
        return None
    if host != "reddit.com" and not host.endswith(".reddit.com"):
        return None
    match = _REDDIT_POST.match(parts.path)
    return None if match is None else (match["id"], match["sub"])
