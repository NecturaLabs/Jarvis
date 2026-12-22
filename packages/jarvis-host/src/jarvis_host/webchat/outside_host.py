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
    from collections.abc import Iterable, Iterator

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


_LABEL = re.compile(r"([A-Za-z0-9_$%{}<>()*-]*)\.\Z")
_HOST_LABEL = re.compile(r"[A-Za-z0-9-]+")
_IN_LABEL = re.compile(r"[A-Za-z0-9-]", re.IGNORECASE)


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


def _under_a_host(text: str, start: int) -> bool:
    """Whether the domain at `start` is the end of another host's name, as in `blog.example.org`.

    That names its own domain, but not every other host of it. A place left open does:
    `*.example.org`, `<project>.example.org`, `$DATA.example.org` or `YOUR_ID.example.org`.
    """
    label = _LABEL.search(text, max(0, start - 80), start)
    return label is not None and _HOST_LABEL.fullmatch(label.group(1)) is not None


def _ends_with(text: str, end: int, labels: list[str]) -> Iterator[tuple[int, int]]:
    """Yield where each domain of `labels` begins that ends at `end`, and its first label."""
    for at in range(len(labels) - 1, -1, -1):
        start = end - len(labels[at])
        # The pattern sees case as a search of the whole name does, also in letters beyond ASCII.
        if start < 0 or not re.compile(re.escape(labels[at]), re.IGNORECASE).fullmatch(
            text, start, end
        ):
            return
        yield at, start
        if start == 0 or text[start - 1] != ".":
            return
        end = start - 1


def _named(text: str, spelled: Iterable[str]) -> str:
    """Return how a text names a host, a part of it, or a domain it belongs to; "" if it doesn't.

    The text is searched once for the last label, and read backwards from there: a page may be long,
    and so may a host.
    """
    for host in spelled:
        labels = host.split(".")
        whole = _address(host) is not None
        longest = len(labels)
        last = rf"{re.escape(labels[-1])}(?![A-Za-z0-9-])"
        for match in re.finditer(last, text, re.IGNORECASE):
            for at, start in _ends_with(text, match.end(), labels):
                if at >= longest or (at if whole else at == len(labels) - 1):
                    continue
                if start and _IN_LABEL.match(text, start - 1):
                    continue
                if not at or not _under_a_host(text, start):
                    longest = at
            if not longest:
                break
        if longest < len(labels):
            return ".".join(labels[longest:])
    return ""


def read_outside(request: Request) -> bool:
    """Whether the request read any text that could have named a host for the user."""
    return any(heard.origin not in _WORKSPACE_TEXT for heard in request.heard_text)


def named_outside(host: str, request: Request) -> str:
    """Return how a web page or other outside text named this host, unless the user did too."""
    spelled = _spellings(host)
    if _PUBLIC_CODE.intersection(spelled) or _named(request.words, spelled):
        return ""
    heard = (h.text for h in request.heard_text if h.origin not in _WORKSPACE_TEXT)
    return next((found for text in heard if (found := _named(text, spelled))), "")
