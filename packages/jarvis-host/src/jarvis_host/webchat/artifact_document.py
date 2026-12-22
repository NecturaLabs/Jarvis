"""An HTML artifact as a document of its own: the page shows it in a frame (ADR 0070).

An account's document may hold anything. Its header lets only the scripts of Jarvis's own reports
run, known by their hashes, and nothing is loaded from elsewhere. Opened outside a frame, no script
runs at all.
"""

from typing import TYPE_CHECKING, Final

from jarvis import contract

if TYPE_CHECKING:
    from email.message import Message

HTML: Final = "text/html; charset=utf-8"
_DOCUMENT: Final = contract.PAGES["document"]
RIGHTS: Final = " ".join(_DOCUMENT["rights"])


def is_framed(headers: Message) -> bool:
    """Say whether the browser asked for a frame. One that does not say so gets no scripts."""
    return headers.get("Sec-Fetch-Dest") == "iframe"


def policy(*, framed: bool, page: str = "") -> tuple[str, str]:
    """Give the header of a document that only this site, or its `page` elsewhere, may frame."""
    scripts = " ".join(f"'{known}'" for known in _DOCUMENT["scripts"]) if framed else "'none'"
    rights = [right for right in _DOCUMENT["rights"] if framed or right != "allow-scripts"]
    rules = [
        " ".join(["sandbox", *rights]),
        *_DOCUMENT["policy"],
        f"script-src {scripts}",
        " ".join(["frame-ancestors 'self'", *([page] if page else [])]),
    ]
    return "Content-Security-Policy", "; ".join(rules)
