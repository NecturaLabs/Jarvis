"""Which web addresses the config may name: this PC, the owner's own machines, or neither.

A request to one of them carries what the owner says, so each is checked as text when the config is
read, and a name again where it leads when it is used (`private_endpoint`).
"""

import re
import socket
from ipaddress import ip_address, ip_network
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from collections.abc import Callable

CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_PRIVATE_NETWORKS = tuple(
    ip_network(network)
    for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "fc00::/7")
)
TAILSCALE = ip_network("100.64.0.0/10")
DNS_HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)
URL_PATH = re.compile(r"(?:/[a-zA-Z0-9_.~-]+)*/?")


def no_control(text: str) -> str:
    """Return `text` when it holds no control character.

    Raises:
        ValueError: it holds one.
    """
    if CONTROL.search(text):
        msg = "must not contain control characters (newlines included)"
        raise ValueError(msg)
    return text


def local_url(url: str) -> str:
    """Return `url` when it is an `http` or `https` URL on this machine; empty means unset.

    Jarvis runs locally (docs/plan.md): the model server is on this machine, so a request and the
    key it carries never leave it.

    Raises:
        ValueError: the URL has control characters, a password, another scheme or another host.
    """
    if not url:
        return url
    no_control(url)
    parts = urlsplit(url)
    if parts.username is not None or parts.password is not None:
        msg = "must not hold a user name or password (keys never live in the config)"
        raise ValueError(msg)
    if parts.scheme not in {"http", "https"} or parts.hostname not in _LOOPBACK_HOSTS:
        msg = "must be an http or https URL on this machine (127.0.0.1, localhost or ::1)"
        raise ValueError(msg)
    return url


def private_address(host: str) -> bool:
    """Whether `host` is an address, not a name, on this machine or a private network."""
    try:
        address = ip_address(host)
    except ValueError:
        return False
    return "%" not in host and (
        address.is_loopback or any(address in network for network in _PRIVATE_NETWORKS)
    )


def resolve_addresses(host: str) -> list[str]:
    """Return every address a host name resolves to (none when it does not resolve)."""
    try:
        found = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:
        return []
    return sorted({str(info[4][0]) for info in found})


def private_endpoint(host: str, resolve: Callable[[str], list[str]] | None = None) -> bool:
    """Return whether every address of `host` is on this machine or a private network.

    An IP literal is judged as written; a name by everything it resolves to (`resolve`, else the
    system's resolver), and a name that does not resolve fails.
    """
    try:
        ip_address(host)
    except ValueError:
        addresses = (resolve or resolve_addresses)(host)
        return bool(addresses) and all(private_address(address) for address in addresses)
    return private_address(host)


def loopback(host: str) -> bool:
    """Whether `host` is this machine."""
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def remote_url(url: str, *, allow_plain_http: bool) -> None:
    """Check a model server's address (`strata.url`) as written.

    Raises:
        ValueError: it may not be used, and why.
    """
    no_control(url)
    try:
        parts = urlsplit(url)
        port = parts.port
        host = parts.hostname or ""
    except ValueError:
        msg = "strata.url must have a valid host and port"
        raise ValueError(msg) from None
    authority = f"[{host}]" if ":" in host else host
    if (
        not url.startswith(("http://", "https://"))
        or not host
        or port == 0
        or (parts.netloc.casefold() != (f"{authority}:{port}" if port is not None else authority))
    ):
        msg = "strata.url needs an HTTP(S) host and optional port, without credentials"
        raise ValueError(msg)
    if (
        {"?", "#"}.intersection(url)
        or not URL_PATH.fullmatch(parts.path)
        or ({"..", "."}.intersection(parts.path.split("/")))
    ):
        msg = "strata.url needs a valid path without a query or fragment"
        raise ValueError(msg)
    try:
        ip_address(host)
    except ValueError:
        labels = host.removesuffix(".").split(".")
        dns_name = all(DNS_HOST.fullmatch(label) for label in labels) and not labels[-1].isdigit()
        if not dns_name or (parts.scheme == "http" and host != "localhost"):
            msg = "strata.url needs HTTPS for host names other than localhost"
            raise ValueError(msg) from None
    else:
        if not private_address(host):
            msg = "strata.url must point at an address on your own machine or private network"
            raise ValueError(msg)
    if parts.scheme == "http" and not loopback(host) and not allow_plain_http:
        msg = "strata.url needs HTTPS for LAN access unless strata.allow_plain_http is true"
        raise ValueError(msg)


def speech_server_url(url: str) -> str:
    """Return `url` when it may be sent the owner's voice: "" or `http://address:port`.

    An address, not a name, on this PC or in Tailscale's range, whose link is encrypted. HTTPS is
    not offered: no certificate authority signs a private address.

    Raises:
        ValueError: it is anything else.
    """
    if not url:
        return url
    try:
        parts = urlsplit(url)
        port, host = parts.port, parts.hostname or ""
        address = ip_address(host)
    except ValueError:
        port, host, address = None, "", None
    authority = f"[{host}]" if ":" in host else host
    if (
        address is None
        or not port
        or url.removesuffix("/") != f"http://{authority}:{port}"
        or not (address.is_loopback or address in TAILSCALE)
    ):
        msg = (
            "audio.speech_server must be an address and port on this PC or in Tailscale's range, "
            "like http://127.0.0.1:8178"
        )
        raise ValueError(msg)
    return url.removesuffix("/")
