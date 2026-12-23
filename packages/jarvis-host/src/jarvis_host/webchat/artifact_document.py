"""An HTML artifact as a document of its own: the page shows it in a frame (ADR 0070).

An account's document may hold anything. Its header lets only the scripts of Jarvis's own reports
run, known by their hashes, and nothing is loaded from elsewhere. Opened outside a frame, no script
runs at all. Elements that a browser asks others for whatever the header says are taken out.
"""

import re
from typing import TYPE_CHECKING, Final

from jarvis import contract

if TYPE_CHECKING:
    from email.message import Message

HTML: Final = "text/html; charset=utf-8"
_DOCUMENT: Final = contract.PAGES["document"]
RIGHTS: Final = " ".join(_DOCUMENT["rights"])
_CLOSED: Final = re.compile(
    f"(?a)<(?!{'|'.join(_DOCUMENT['open'])})(?=(?i:{'|'.join(_DOCUMENT['closed'])}))"
)


def is_framed(headers: Message) -> bool:
    """Say whether the browser asked for a frame. One that does not say so gets no scripts."""
    return headers.get("Sec-Fetch-Dest") == "iframe"


def closed(document: str) -> bytes:
    """Give `document` as it is sent: nothing in it makes a browser turn to others at once.

    No policy stops `<link rel=preconnect>`, and a frame inside could hold one written in entities.
    A refresh is stopped only after its host was looked up. Such a tag is sent as a comment.
    """
    return _CLOSED.sub("<!", document).encode()


def headers(*, framed: bool, page: str = "") -> tuple[tuple[str, str], ...]:
    """Give the headers of a document that only this site, or its `page` elsewhere, may frame.

    They hold two policies, and a script has to pass both: a hash alone also lets a script from
    anywhere run that names it in `integrity`, and its address is asked for before it is checked.
    """
    scripts = " ".join(f"'{known}'" for known in _DOCUMENT["scripts"]) if framed else "'none'"
    rights = [right for right in _DOCUMENT["rights"] if framed or right != "allow-scripts"]
    rules = [
        " ".join(["sandbox", *rights]),
        *_DOCUMENT["policy"],
        f"script-src {scripts}",
        " ".join(["frame-ancestors 'self'", *([page] if page else [])]),
    ]
    policies = ", ".join(["; ".join(rules), *_DOCUMENT["inline"]])
    return ("Content-Security-Policy", policies), ("X-DNS-Prefetch-Control", "off")
