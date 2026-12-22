"""Whether a web chat's command contacts an address that only outside text gave (ADR 0067).

Such a command runs without the network, so a page cannot have the workspace's files sent to a
place it chose. The address is looked for in the raw command, so it counts behind a wrapper, in
quotes or in a script passed on the command line. An address hidden from that, spelled in pieces or
encoded, is not found.

A package or a command that a page named keeps the network: "find a library for this and add it"
is what a user asks for, and it reads just like a page that asks for it.
"""

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator
    from pathlib import Path

# A name with a dot in it, or an IPv4 address, and the `user@` before it. A file's name looks the
# same, so what follows and the endings below tell them apart.
_NAME = re.compile(
    r"(?P<scheme>https?://)?(?:[^\s/?#@\"']+(?P<user>@))?"
    r"(?P<host>(?:[\w-]+\.)+[\w-]+)(?P<port>:\d+)?(?P<path>[/?])?",
    re.IGNORECASE,
)
_OWN_MACHINE = frozenset({"127.0.0.1", "0.0.0.0"})  # ruff: ignore[hardcoded-bind-all-interfaces] - compared, never bound
# Endings of files that are also top-level domains, or none at all. Such a name is an address only
# with a scheme, a port, a path or a user, or as an argument of curl.
_FILE_ENDINGS = frozenset(
    {"bat", "c", "cc", "cfg", "conf", "cpp", "cs", "css", "csv", "go", "h", "htm", "html", "ini"}
    | {"ipynb", "java", "js", "json", "jsx", "lock", "log", "md", "mjs", "pdf", "php", "pl", "png"}
    | {"ps", "py", "rb", "rs", "sh", "sql", "svg", "toml", "ts", "tsx", "txt", "vue", "xml"}
    | {"yaml", "yml", "zip"}
)
# Public code that a build or an install reads from. Nobody who publishes there sees a request.
# With a `user@` it can be a push into somebody's repository, which is no longer that.
_PUBLIC_CODE = frozenset(
    {"github.com", "raw.githubusercontent.com", "codeload.github.com"}
    | {"objects.githubusercontent.com", "pypi.org", "files.pythonhosted.org", "crates.io"}
    | {"static.crates.io", "proxy.golang.org", "cdn.jsdelivr.net", "unpkg.com"}
    | {"registry.npmjs.org", "registry.yarnpkg.com"}
)
_QUOTING = re.compile(r"[\"'\\]")
_CURL = re.compile(r"(?<![\w-])curl(?![\w-])")
# What stands before a bare name that curl takes as an address: a space, not a path or its -o.
_CURL_ADDRESS = re.compile(r"(?:^|(?<!-o)(?<!--output)[\s=])$")


def _domains(host: str) -> Iterator[str]:
    """Yield a host and each domain above it: `a.b.example`, `b.example`."""
    labels = host.split(".")
    yield from (".".join(labels[at:]) for at in range(len(labels) - 1))


def _named(texts: Iterable[str]) -> set[str]:
    return {found["host"].casefold() for text in texts for found in _NAME.finditer(text)}


def address_from_outside(command: str, said: str, heard: Iterable[str], root: Path) -> str:
    """Return the address in `command` that outside text gave and the user did not, or "".

    `said` is the user's words, `heard` the outside texts of the request and `root` the workspace.
    """
    outside = _named(heard)
    if not outside:
        return ""
    own = _named([said])
    line = _QUOTING.sub("", command)
    curl = bool(_CURL.search(line))
    for found in _NAME.finditer(line):
        host = found["host"].casefold()
        address = found["scheme"] or found["port"] or found["path"] or found["user"]
        if not address:
            names_file = host.rpartition(".")[2] in _FILE_ENDINGS
            if names_file and not (curl and _CURL_ADDRESS.search(line[: found.start()])):
                continue
        if not found["scheme"] and (root / found["host"]).exists():
            continue
        domains = list(_domains(host))
        if host in _OWN_MACHINE or (host in _PUBLIC_CODE and not found["user"]):
            continue
        if not own.intersection(domains) and outside.intersection(domains):
            return found["host"]
    return ""
