"""Previews of the owner's own builds: one project folder, served read-only to its own browser.

A page Jarvis built is opened neither as `file://` (its scripts could then read other files) nor in
the web session. `FolderServer` serves one folder on a free port of 127.0.0.1: only regular files
inside it with no second name on disk, opened one folder at a time from the folder held open since
the start and never through a link (so a file or folder swapped for one meanwhile is not followed),
never a hidden or private one, and only GET and HEAD. It answers only its preview proxy: a request
must carry the token the proxy adds and name the server itself as its host, so neither another
program on this PC nor a page in the owner's own browser renamed to 127.0.0.1 (DNS rebinding)
reads the project. `preview_browser` gives it a browser session of its own whose proxy reaches
that one port and nothing else, not the internet either (ADR 0016). The folder must be one Jarvis
may write (`Boundary.writable`), the same rule as `write_file`.
"""

import hashlib
import hmac
import http.server
import mimetypes
import os
import secrets
import stat
import threading
from contextlib import ExitStack
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, cast, override
from urllib.parse import quote, unquote, urlsplit

from jarvis.operations import OperationError
from jarvis_host.pc.files import FileRefusalError
from jarvis_host.web.browser import Browser
from jarvis_host.web.proxy import LOOPBACK, EgressProxy, QuietErrors

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis_host.pc.files import Boundary
    from jarvis_host.web.browser import Runner

MAX_DEPTH = 32
MAX_ENTRIES = 10000
MAX_FILE_BYTES = 20_000_000
# A request must arrive within this long, and no more than this many are served at once (as the
# proxy in front limits its own): a program on this PC needs no token to open a connection and
# send half a line, and each connection takes a thread.
READ_TIMEOUT_S = 10.0
MAX_CONNECTIONS = 48
INDEX = "index.html"
HEADER = "X-Jarvis-Preview"  # carries the server's token, added by its proxy alone
_UNKNOWN_TYPE = "application/octet-stream"  # never sniffed into a page
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK | os.O_NOCTTY


class _Server(QuietErrors, http.server.ThreadingHTTPServer):
    """The preview's listener."""


class FolderServer:
    """Serves the regular files of one folder on 127.0.0.1, read-only, until stopped."""

    def __init__(
        self, folder: Path, boundary: Boundary, *, allow_workspace_root: bool = False
    ) -> None:
        """Serve `folder`, which `boundary` must let Jarvis write; a refusal raises its error.

        With `allow_workspace_root`, serving `boundary.workspace` itself is also permitted (for
        isolated webchat profiles where `/workspace` is the sole writable root).

        Raises:
            NotADirectoryError: it is not a folder.
        """
        super().__init__()
        self.frozen = allow_workspace_root
        self.folder = self._check_folder(folder, boundary)
        if not self.folder.is_dir():
            msg = f"{boundary.show(self.folder)} is not a folder"
            raise NotADirectoryError(msg)
        self._boundary = boundary
        self._server: http.server.ThreadingHTTPServer | None = None
        self._root: int | None = None  # the folder, held open while it is served
        self._lock = threading.Lock()
        self._assets: dict[tuple[str, ...], bytes] = {}
        self._manifest = ""
        self.missing = False
        self.header = HEADER
        self.token = secrets.token_urlsafe(24)

    def _freeze(self, root: int) -> None:
        # Walk relative to the already verified descriptor. Never open a link or device.
        total = 0
        entries = 0
        assets: dict[tuple[str, ...], bytes] = {}
        for folder, dirs, names, fd in os.fwalk(".", dir_fd=root, follow_symlinks=False):
            entries += len(dirs) + len(names)
            if entries > MAX_ENTRIES or len(Path(folder).parts) > MAX_DEPTH:
                msg = "Preview a smaller build folder."
                raise OperationError(msg)
            dirs[:] = [
                d for d in dirs if not d.startswith(".") and d not in {"node_modules", "lost+found"}
            ]
            for name in names:
                parts = (*Path(folder).parts, name)
                if name.startswith(".") or self._boundary.unserved(self.folder.joinpath(*parts)):
                    continue
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    continue
                total += info.st_size
                if total > 128 * 1024 * 1024:
                    msg = "Preview a build folder under 128 MiB."
                    raise OperationError(msg)
                file = os.open(name, _FILE, dir_fd=fd)
                try:
                    data = _bounded(file)
                finally:
                    os.close(file)
                if data is not None:
                    assets[parts] = hashlib.sha256(data).digest()
        digest = hashlib.sha256()
        for parts, content in sorted(assets.items()):
            digest.update(os.fsencode("/".join(parts)) + b"\0" + content)
        self._manifest = digest.hexdigest()
        self._assets = assets
        self.missing = False

    def build(self) -> str:
        """Return this build's identifier unless an asset was unavailable."""
        return self._manifest if self._root is not None and not self.missing else ""

    def _check_folder(self, folder: Path, boundary: Boundary) -> Path:
        if (
            self.frozen
            and boundary.workspace is not None
            and not folder.is_symlink()
            and folder.resolve() == boundary.workspace
        ):
            return boundary.workspace
        return boundary.writable(str(folder))

    @property
    def origin(self) -> str:
        """Where the folder is served: `http://127.0.0.1:<port>`.

        Raises:
            RuntimeError: it is not started.
        """
        if self._server is None:
            msg = "the preview server is not started"
            raise RuntimeError(msg)
        return f"http://{LOOPBACK}:{self.port}"

    @property
    def port(self) -> int:
        """The port it serves on (0 before it starts)."""
        made = self._server
        if made is None:
            return 0
        return int(cast("tuple[str, int]", made.server_address)[1])

    def _relative(self, target: str) -> tuple[str, ...] | None:
        """Return the parts of the path a request names, or None when it may not be served."""
        path = unquote(urlsplit(target).path)
        if "\0" in path:
            return None
        parts = Path(path.lstrip("/")).parts
        if any(part in {"..", ""} or part.startswith(".") for part in parts):
            return None
        if self._boundary.unserved(self.folder.joinpath(*parts)):
            return None
        return parts

    def read(self, target: str) -> bytes | None:
        """Return the bytes of the file a request names, or None when it may not be served.

        It is opened one folder at a time from the served folder without following a link, and
        must be a regular file with one name, no bigger than `MAX_FILE_BYTES`; a folder serves
        its `index.html`.
        """
        found = self.read_file(target)
        return found[0] if found is not None else None

    def read_file(self, target: str) -> tuple[bytes, bool] | None:
        """Return the file contents and whether they are a directory index."""
        parts = self._relative(target)
        if parts is None:
            return None
        with self._lock:
            if self._root is None:
                return None
            try:
                root = os.dup(self._root)
            except OSError:
                return None
        opened = [root]
        try:
            fd, directory = _open_inside(root, parts, opened)
            data = _bounded(fd)
        except OSError:
            return None
        else:
            key = (*parts, INDEX) if directory else parts
            if self.frozen and (
                data is None or hashlib.sha256(data).digest() != self._assets.get(key)
            ):
                return None
            return (data, directory) if data is not None else None
        finally:
            for fd in opened:
                os.close(fd)

    def allowed(self, host: str | None, token: str | None) -> bool:
        """Return whether a request came through the preview's proxy, for this server."""
        own_host = host == f"{LOOPBACK}:{self.port}"
        own_token = hmac.compare_digest((token or "").encode(), self.token.encode())
        return own_host and own_token

    def start(self) -> str:
        """Listen on a free port of 127.0.0.1 or raise if the folder is no longer allowed."""
        server = self

        class Handler(_PreviewHandler):
            folder = server
            slots = threading.BoundedSemaphore(MAX_CONNECTIONS)

        with self._lock:
            if self._server is None:
                self._listen(Handler)
            return self.origin

    def _listen(self, handler: type[http.server.BaseHTTPRequestHandler]) -> None:
        """Open the verified folder and start the listener, releasing both on failure.

        Raises:
            FileRefusalError: the opened folder is no longer the allowed one.
        """
        with ExitStack() as startup:
            root = os.open(self.folder, _DIRECTORY)
            startup.callback(os.close, root)
            opened = Path(f"/proc/self/fd/{root}").readlink()
            if opened != self.folder or self._check_folder(opened, self._boundary) != opened:
                msg = "the preview folder changed before it could be opened"
                raise FileRefusalError(msg)
            if self.frozen:
                self._freeze(root)
            made = _Server((LOOPBACK, 0), handler)
            startup.callback(made.server_close)
            made.daemon_threads = True
            self._server = made
            self._root = root
            try:
                threading.Thread(
                    target=made.serve_forever, args=(0.1,), name="jarvis-preview", daemon=True
                ).start()
            except BaseException:
                self._server = None
                self._root = None
                raise
            startup.pop_all()

    def stop(self) -> None:
        """Stop serving."""
        with self._lock:
            made, self._server = self._server, None
            root, self._root = self._root, None
            if made is not None:
                made.shutdown()
                made.server_close()
            if root is not None:
                os.close(root)


class _PreviewHandler(http.server.BaseHTTPRequestHandler):
    folder: ClassVar[FolderServer]
    slots: ClassVar[threading.BoundedSemaphore]
    timeout = READ_TIMEOUT_S  # applied to every read of the request

    @override
    def handle(self) -> None:
        if not self.slots.acquire(blocking=False):
            return  # all are taken: the connection is closed unanswered
        try:
            super().handle()
        finally:
            self.slots.release()

    @override
    def log_message(self, format: str, *args: object) -> None:
        return

    def do_GET(self) -> None:
        self._send(body=True)

    def do_HEAD(self) -> None:
        self._send(body=False)

    def _send(self, *, body: bool) -> None:
        if not self.folder.allowed(self.headers.get("Host"), self.headers.get(HEADER)):
            self.send_error(403)
            return
        found = self.folder.read_file(self.path)
        if found is None:
            if urlsplit(self.path).path != "/favicon.ico":
                self.folder.missing = True
            self.send_error(404)
            return
        data, directory = found
        parts = urlsplit(self.path)
        if directory and not parts.path.endswith("/"):
            self._redirect(parts.path, parts.query)
            return
        kind = "text/html" if directory else mimetypes.guess_type(parts.path)[0] or _UNKNOWN_TYPE
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        if self.folder.frozen:
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self' data: blob: 'unsafe-inline'; connect-src 'self'; "
                "worker-src 'none'; object-src 'none'; base-uri 'none'; form-action 'self'",
            )
        self.end_headers()
        if body:
            self.wfile.write(data)

    def _redirect(self, path: str, query: str) -> None:
        # Percent-encoded again from the decoded request, so no byte of it reaches the header as is.
        target = f"/{quote(unquote(path).lstrip('/'), safe='/')}/"
        if query:
            target += f"?{quote(query, safe='=&%+/')}"
        self.send_response(HTTPStatus.PERMANENT_REDIRECT)
        self.send_header("Location", target)
        self.send_header("Content-Length", "0")
        self.end_headers()


def preview_browser(  # ruff: ignore[too-many-parameters] - the server, what is started, and seams
    server: FolderServer,
    program: str,
    root: Path,
    *,
    idle_close_s: float,
    run: Runner | None = None,
    make: Callable[..., Browser] = Browser,
) -> Browser:
    """Return a browser session that opens only `server`'s origin, reaching nothing else.

    `server` must be started; closing the session stops it. `make` makes the browser.
    """
    return make(
        program,
        root,
        idle_close_s=idle_close_s,
        **({} if run is None else {"run": run}),
        proxy=lambda: EgressProxy(
            local_port=server.port, local_header=(server.header, server.token)
        ),
        origin=server.origin,
        on_close=server.stop,
        preview_build=server.build if server.build() else None,
    )


def _open_inside(root: int, parts: tuple[str, ...], opened: list[int]) -> tuple[int, bool]:
    """Open `parts` below the folder `root`, one at a time and following no link.

    Every descriptor opened is put in `opened`, for the caller to close. A folder opens its
    `index.html` and is marked as a directory. An `OSError` says a part is missing, a link,
    or not a folder where one must be.
    """
    folder = root
    for part in parts[:-1]:
        folder = os.open(part, _DIRECTORY, dir_fd=folder)
        opened.append(folder)
    fd = root
    if parts:
        fd = os.open(parts[-1], _FILE, dir_fd=folder)
        opened.append(fd)
    directory = stat.S_ISDIR(os.fstat(fd).st_mode)
    if directory:
        fd = os.open(INDEX, _FILE, dir_fd=fd)
        opened.append(fd)
    return fd, directory


def _bounded(fd: int) -> bytes | None:
    """Return an open file's bytes: a regular file with one name, of `MAX_FILE_BYTES` at most."""
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_FILE_BYTES:
        return None
    chunks: list[bytes] = []
    size = 0
    while chunk := os.read(fd, 1 << 20):
        size += len(chunk)
        if size > MAX_FILE_BYTES:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def preview_page(path: str, exists: Callable[[str], bool]) -> tuple[str, str]:
    """Split what to preview into its path and the `?query` or `#hash` that goes to the page.

    A path that exists as given is the path, even with `?` or `#` in a folder's name; otherwise
    it is cut at the first of them. Only the path is checked against the folders Jarvis may
    write; the rest is passed to the page, quoted so it stays one part of the address.
    """
    cut = min((i for i in (path.find("?"), path.find("#")) if i >= 0), default=-1)
    if cut < 0 or exists(path):
        return path, ""
    return path[:cut], quote(path[cut:], safe="?#=&/:+-._~%")


def _preview_target(boundary: Boundary, raw: str, *, allow_workspace_root: bool) -> Path:
    stripped = raw.strip()
    if allow_workspace_root and boundary.workspace is not None:
        normalized = stripped.rstrip("/") or "/"
        if stripped in {".", "./"} or normalized == str(boundary.workspace):
            return boundary.workspace
    return boundary.writable(raw)


def _exists(boundary: Boundary, raw: str, *, allow_workspace_root: bool) -> bool:
    try:
        return _preview_target(boundary, raw, allow_workspace_root=allow_workspace_root).exists()
    except OperationError:
        return False


def open_preview(  # ruff: ignore[too-many-parameters] - preview server options are keyword-only
    path: str,
    boundary: Boundary,
    program: str,
    runtime_dir: Path,
    *,
    idle_close_s: float,
    allow_workspace_root: bool = False,
    make: Callable[..., Browser] = Browser,
) -> tuple[Browser, str]:
    """Start a read-only preview server and browser session for `path` within `boundary`.

    `make` makes the browser.

    Raises:
        OperationError: the path is outside `boundary`, missing, or the server could not start.
    """
    path, after = preview_page(
        path, lambda raw: _exists(boundary, raw, allow_workspace_root=allow_workspace_root)
    )
    target = _preview_target(boundary, path, allow_workspace_root=allow_workspace_root)
    folder, page = (target, "") if target.is_dir() else (target.parent, target.name)
    try:
        server = FolderServer(folder, boundary, allow_workspace_root=allow_workspace_root)
        server.start()
    except (NotADirectoryError, FileNotFoundError) as exc:
        msg = f"There is no folder to preview at {boundary.show(folder)}."
        raise OperationError(msg) from exc
    except OSError as exc:
        msg = f"The preview could not start: {exc.strerror or exc}."
        raise OperationError(msg) from exc
    session = preview_browser(server, program, runtime_dir, idle_close_s=idle_close_s, make=make)
    return session, f"{server.origin}/{quote(page)}{after}"
