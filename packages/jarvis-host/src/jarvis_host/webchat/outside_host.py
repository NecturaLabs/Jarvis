"""Which hosts a web chat's command may not reach: those only outside text named (ADR 0067).

A page Jarvis reads can ask the model to send the workspace's files to a place the page chose.
Every connection of a command goes through Jarvis's own proxy, which asks here before it dials,
and again about the site a tunnel's first bytes ask for. How the command was written does not
matter. The rest of the command keeps the network.

Not recognized: a host the page spells in a way its text does not show, such as "collect dot
example", and one named only inside an encrypted request to a host that is open.
"""

import contextlib
import ipaddress
import re
import socket
from typing import TYPE_CHECKING

from jarvis.policy import Origin

if TYPE_CHECKING:
    from collections.abc import Iterable

    from jarvis.operations import Request

# The user's own workspace: what a file or a command said there closes no host.
_WORKSPACE_TEXT = frozenset({Origin.FILE.value, Origin.SHELL.value})
# Public code that builds and installs read from. Pages name these hosts all the time, and whoever
# publishes there does not see who asks. Go's proxy is the exception: it fetches a module from the
# host its path names.
_PUBLIC_CODE = frozenset(
    {"github.com", "raw.githubusercontent.com", "codeload.github.com"}
    | {"objects.githubusercontent.com", "pypi.org", "files.pythonhosted.org", "crates.io"}
    | {"static.crates.io", "index.crates.io", "proxy.golang.org", "sum.golang.org"}
    | {"registry.npmjs.org", "registry.yarnpkg.com", "api.nuget.org", "cdn.jsdelivr.net"}
    | {"unpkg.com"}
)


def _address(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Return the address a host is, in any form a connection accepts (`0x5db8d822`)."""
    with contextlib.suppress(ValueError):
        address = ipaddress.ip_address(host)
        return getattr(address, "ipv4_mapped", None) or address
    with contextlib.suppress(OSError):
        return ipaddress.IPv4Address(socket.inet_aton(host))
    return None


def _spellings(host: str) -> set[str]:
    """Return a host as it is contacted and as a text may write it."""
    host = host.rstrip(".").casefold()
    if (address := _address(host)) is not None:
        return {host, address.compressed, address.exploded, str(int(address)), hex(int(address))}
    spelled = {host}
    with contextlib.suppress(UnicodeError):
        spelled.add(host.encode().decode("idna"))
    return spelled


def _named(text: str, spelled: Iterable[str]) -> str:
    """Return how a text names a host, a part of it, or a domain it belongs to; "" if it doesn't."""
    for host in spelled:
        labels = host.split(".")
        whole = _address(host) is not None
        for at in range(1 if whole else len(labels) - 1):
            domain = ".".join(labels[at:])
            # `blog.example.org` names `example.org`, but not every other host of its domain. A
            # letter outside ASCII, `*`, `>` or `_` before a domain is not part of a host name.
            before = "(?<![A-Za-z0-9-])" + (r"(?<![A-Za-z0-9-]\.)" if at else "")
            if re.search(rf"{before}{re.escape(domain)}(?![A-Za-z0-9-])", text, re.IGNORECASE):
                return domain
    return ""


def named_outside(host: str, request: Request) -> str:
    """Return how a web page or other outside text named this host, unless the user did too."""
    spelled = _spellings(host)
    if _PUBLIC_CODE.intersection(spelled) or _named(request.words, spelled):
        return ""
    heard = (h.text for h in request.heard_text if h.origin not in _WORKSPACE_TEXT)
    return next((found for text in heard if (found := _named(text, spelled))), "")
