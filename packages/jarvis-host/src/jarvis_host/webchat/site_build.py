"""Collect the static files reachable from a Sites entry page."""

import base64
import hashlib
import html
import posixpath
import re
from html.parser import HTMLParser
from typing import TYPE_CHECKING, override
from urllib.parse import unquote, urlsplit

from jarvis_host.pc.boundary import credential_file
from jarvis_host.webchat.site_store import SiteError
from jarvis_host.webchat.workspaces import WorkspaceTooLargeError, download_file

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

MAX_SITE_BYTES = 20 * 1024 * 1024
MAX_DEPTH = 24
MAX_ASSETS = 1000
MAX_BUILD_BYTES = 64 * 1024 * 1024
_ALLOWED = frozenset(
    [
        "html",
        "htm",
        "css",
        "js",
        "mjs",
        "svg",
        "png",
        "jpg",
        "jpeg",
        "gif",
        "webp",
        "ico",
        "avif",
        "woff",
        "woff2",
        "ttf",
        "otf",
        "mp4",
        "webm",
        "mp3",
        "wav",
        "pdf",
    ]
)
_CSS = re.compile(r"""(?:url\(\s*|@import\s+)['"]?([^'")\s]+)""", re.IGNORECASE)
_IMPORT = re.compile(r"""(?:\bfrom\s*|\bimport\s*\(?\s*)['"]([^'"]+)['"]""")


def _scripts(source: str) -> list[str]:
    if re.search(r"\b(?:fetch|XMLHttpRequest|WebSocket|EventSource)\s*\(", source):
        raise SiteError("Use a static build with embedded data. Live requests need a server.")
    return _IMPORT.findall(source)


class _Page(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[str] = []
        self.section = ""

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        fields = dict(attrs)
        if tag == "base" or (tag == "form" and fields.get("action")):
            raise SiteError("Sites supports static pages with relative assets and no server forms.")
        if tag in {"style", "script"}:
            self.section = tag
        for key in ("src", "poster"):
            if value := fields.get(key):
                self.links.append(value)
        if href := fields.get("href"):
            if tag == "link" and fields.get("rel") in {
                "stylesheet",
                "icon",
                "modulepreload",
                "preload",
            }:
                self.links.append(href)
            if tag == "a" and not urlsplit(href).scheme and not href.startswith(("#", "//", "?")):
                self.links.append(href)
        if style := fields.get("style"):
            self.links.extend(_CSS.findall(style))
        if sources := fields.get("srcset"):
            self.links.extend(x.split()[0] for x in sources.split(",") if x.strip())

    @override
    def handle_endtag(self, tag: str) -> None:
        if self.section == tag:
            self.section = ""

    @override
    def handle_data(self, data: str) -> None:
        if self.section:
            self.links.extend(_CSS.findall(data) if self.section == "style" else _scripts(data))


def _references(name: str, data: bytes) -> list[str]:
    ext = name.rpartition(".")[2].lower()
    if ext in {"css", "js", "mjs"}:
        return _CSS.findall(data.decode()) if ext == "css" else _scripts(data.decode())
    if ext not in {"html", "htm"}:
        return []
    page = _Page()
    page.feed(data.decode())
    page.close()
    return page.links


def collect(root: Path, folder: str) -> dict[str, bytes]:
    """Snapshot a bounded, relative asset graph. Unreferenced files stay private.

    Raises:
        SiteError: a required asset is missing, too large or unsupported.
    """
    files: dict[str, bytes] = {}
    pending = {"index.html"}
    remaining = MAX_BUILD_BYTES
    while pending:
        path = pending.pop()
        if path in files:
            continue
        if len(files) >= MAX_ASSETS or path.rpartition(".")[2].lower() not in _ALLOWED:
            raise SiteError("Use a static build of at most 1,000 supported assets.")
        if credential_file(f"{folder}/{path}".split("/")):
            msg = f"Leave {path} out. Its name marks a credential file or version-control data."
            raise SiteError(msg)
        try:
            _, data = download_file(
                root, f"{folder}/{path}", max_bytes=min(remaining, MAX_SITE_BYTES), single_link=True
            )
            remaining -= len(data)
            files[path] = data
            links = _references(path, data)
        except (ValueError, OSError, WorkspaceTooLargeError) as exc:
            msg = (
                f"Check {path} in the build. Use regular files under 20 MiB each and 64 MiB total."
            )
            raise SiteError(msg) from exc
        pending.update(_resolve(path, links))
    return _bundle(files)


def _resolve(path: str, links: list[str]) -> set[str]:
    pending: set[str] = set()
    for link in links:
        url = urlsplit(link)
        if url.scheme == "data" or link.startswith("#"):
            continue
        raw = unquote(url.path)
        if url.scheme or url.netloc or raw.startswith("/") or "\\" in raw:
            raise SiteError("Use relative local assets under the Sites URL.")
        resolved = posixpath.normpath(posixpath.join(posixpath.dirname(path), raw))
        if resolved == ".":
            resolved = "index.html"
        elif raw.endswith("/"):
            resolved += "/index.html"
        if any(part.startswith(".") for part in resolved.split("/")):
            raise SiteError("An asset points outside the build or into a hidden folder.")
        pending.add(resolved)
    return pending


def fingerprint(files: dict[str, bytes]) -> str:
    """Bind the worker's selected bytes to the server's release."""
    digest = hashlib.sha256()
    for path, data in sorted(files.items()):
        digest.update(path.encode() + b"\0" + hashlib.sha256(data).digest())
    return digest.hexdigest()


# A sandboxed document has an opaque origin. Its subrequests cannot rely on session cookies,
# and modules and fonts require CORS. Embed assets without granting access to the chat origin.
_MIME = {
    "js": "text/javascript",
    "mjs": "text/javascript",
    "css": "text/css",
    "svg": "image/svg+xml",
    "jpg": "image/jpeg",
    "ico": "image/x-icon",
    "mp3": "audio/mpeg",
    "wav": "audio/wav",
    "mp4": "video/mp4",
    "webm": "video/webm",
    **{ext: "font/" + ext for ext in ("woff", "woff2", "ttf", "otf")},
}


class _Embed(HTMLParser):
    def __init__(self, source: str, uri: Callable[[str], str]) -> None:
        super().__init__()
        self.uri = uri
        self.section = ""
        self.parts: list[str] = []
        self.begin = 0
        self.source = source
        self.starts = [0, *(m.end() for m in re.finditer(r"\n", source))]

    def _substitute(self, old: str, new: str) -> None:
        line, column = self.getpos()
        start = self.starts[line - 1] + column
        self.parts.extend((self.source[self.begin : start], new))
        self.begin = start + len(old)

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"style", "script"}:
            self.section = tag
        if tag == "link" and dict(attrs).get("rel") not in {
            "stylesheet",
            "preload",
            "modulepreload",
            "icon",
        }:
            return
        changed = False
        fields = []
        for key, raw in attrs:
            value = raw
            if value is None:
                fields.append(key)
                continue
            if value and (key in {"src", "poster"} or (tag == "link" and key == "href")):
                value = self.uri(value)
                changed = True
            elif key == "style":
                value = _rewrite(value, _CSS, self.uri)
                changed = True
            elif key == "srcset":
                value = ", ".join(
                    self.uri(v.strip().split()[0]) + v.strip()[len(v.strip().split()[0]) :]
                    for v in value.split(",")
                    if v.strip()
                )
                changed = True
            fields.append(f'{key}="{html.escape(value)}"')
        if changed:
            self._substitute(self.get_starttag_text() or "", f"<{tag} {' '.join(fields)}>")

    @override
    def handle_endtag(self, tag: str) -> None:
        if self.section == tag:
            self.section = ""

    @override
    def handle_data(self, data: str) -> None:
        if self.section:
            self._substitute(
                data, _rewrite(data, _CSS if self.section == "style" else _IMPORT, self.uri)
            )

    def page(self) -> bytes:
        self.feed(self.source)
        self.close()
        return "".join([*self.parts, self.source[self.begin :]]).encode()


def _rewrite(source: str, pattern: re.Pattern[str], uri: Callable[[str], str]) -> str:
    def replace(match: re.Match[str]) -> str:
        return (
            match[0][: match.start(1) - match.start()]
            + uri(match[1])
            + match[0][match.end(1) - match.start() :]
        )

    return pattern.sub(replace, source)


def _bundle(files: dict[str, bytes]) -> dict[str, bytes]:
    budget = MAX_BUILD_BYTES

    def render(path: str, stack: tuple[str, ...]) -> bytes:
        nonlocal budget
        if path in stack or len(stack) > MAX_DEPTH:
            raise SiteError("Bundle cyclic or deeply nested dependencies before hosting.")

        def uri(ref: str) -> str:
            nonlocal budget
            targets = _resolve(path, [ref])
            if not targets:
                return ref
            target = targets.pop()
            ext = target.rpartition(".")[2].lower()
            if target not in files or ext in {"html", "htm", "pdf"}:
                raise SiteError("Use static assets and link to other pages with anchors.")
            data = render(target, (*stack, path))
            budget -= 4 * ((len(data) + 2) // 3) + 64
            if budget < 0:
                raise SiteError("The embedded build exceeds 64 MiB. Reduce or bundle its assets.")
            mime = _MIME.get(ext, "image/" + ext)
            return f"data:{mime};base64," + base64.b64encode(data).decode()

        data = files[path]
        ext = path.rpartition(".")[2].lower()
        if ext in {"html", "htm"}:
            return _Embed(data.decode(), uri).page()
        if ext in {"js", "mjs", "css"}:
            return _rewrite(data.decode(), _CSS if ext == "css" else _IMPORT, uri).encode()
        return data

    return _render_pages(files, render)


def _render_pages(
    files: dict[str, bytes], render: Callable[[str, tuple[str, ...]], bytes]
) -> dict[str, bytes]:
    output = files.copy()
    for path in files:
        if path.lower().endswith((".html", ".htm")):
            output[path] = render(path, ())
    if sum(map(len, output.values())) > MAX_BUILD_BYTES:
        raise SiteError("The final build exceeds 64 MiB.")
    return output
