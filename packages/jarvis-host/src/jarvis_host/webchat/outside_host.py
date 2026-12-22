"""Which hosts a web chat's command may not reach: those only outside text named (ADR 0067).

A page Jarvis reads can ask the model to send the workspace's files to a place the page chose.
Every connection of a command goes through Jarvis's own proxy, which asks here before it dials. It
is asked about the host really contacted, so how the command was written does not matter. The
rest of the command keeps the network.

A page that spells its host in a way the text does not show, such as "collect dot example", is not
recognized.
"""

import contextlib
import ipaddress
import re
from typing import TYPE_CHECKING

from jarvis.policy import Origin

if TYPE_CHECKING:
    from collections.abc import Iterable

    from jarvis.operations import Request

# The user's own workspace: what a file or a command said there closes no host.
_WORKSPACE_TEXT = frozenset({Origin.FILE.value, Origin.SHELL.value})
# Public code that builds and installs read from. Pages name these hosts all the time, and whoever
# publishes there does not see who asks.
_PUBLIC_CODE = frozenset(
    {"github.com", "raw.githubusercontent.com", "codeload.github.com"}
    | {"objects.githubusercontent.com", "pypi.org", "files.pythonhosted.org", "crates.io"}
    | {"static.crates.io", "index.crates.io", "proxy.golang.org", "cdn.jsdelivr.net"}
    | {"unpkg.com", "registry.npmjs.org", "registry.yarnpkg.com"}
)


def _spellings(host: str) -> set[str]:
    """Return a host as it is contacted and as a text may write it."""
    host = host.rstrip(".").casefold()
    with contextlib.suppress(ValueError):
        address = ipaddress.ip_address(host)
        return {address.compressed, address.exploded}
    spelled = {host}
    with contextlib.suppress(UnicodeError):
        spelled.add(host.encode().decode("idna"))
    return spelled


def _names(text: str, spelled: Iterable[str]) -> bool:
    """Whether a text names a host, a part of it, or a domain it belongs to."""
    for host in spelled:
        labels = host.split(".")
        whole = ":" in host or labels[-1].isdigit()
        for at in range(1 if whole else len(labels) - 1):
            # `blog.example.org` names `example.org`, but not every other host of its domain.
            before = r"(?<![\w-])" if at == 0 else r"(?<![\w.-])"
            domain = re.escape(".".join(labels[at:]))
            if re.search(rf"{before}{domain}(?![\w-])", text, re.IGNORECASE):
                return True
    return False


def only_outside_text_names(host: str, request: Request) -> bool:
    """Whether a web page or other outside text named this host and the user did not."""
    spelled = _spellings(host)
    if _PUBLIC_CODE.intersection(spelled) or _names(request.words, spelled):
        return False
    return any(
        _names(heard.text, spelled)
        for heard in request.heard_text
        if heard.origin not in _WORKSPACE_TEXT
    )
