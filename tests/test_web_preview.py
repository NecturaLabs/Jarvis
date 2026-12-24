"""Previews of the owner's own builds: one folder, read-only, reached by its own browser alone."""

from __future__ import annotations

import os
import socket
from errno import EBADF
from typing import TYPE_CHECKING, cast

import pytest
from test_web_browser import FakeAgentBrowser, Page
from test_web_browser import browser_exit as browser_exit  # ruff: ignore[useless-import-alias] - share the autouse fixture
from waiting import wait_until

from jarvis.config import Config, FilesConfig
from jarvis.operations import OperationError
from jarvis_host.app import files_boundary, preview_starter
from jarvis_host.pc.files import Boundary, FileRefusalError
from jarvis_host.web import preview
from jarvis_host.web.browser import Browser, BrowserError
from jarvis_host.web.preview import FolderServer, preview_browser
from jarvis_host.web.proxy import EgressProxy

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path


@pytest.fixture
def home(tmp_path: Path) -> Path:
    made = tmp_path / "me"
    (made / "Documents" / "site" / "css").mkdir(parents=True)
    site = made / "Documents" / "site"
    (site / "index.html").write_text("<h1>Built</h1>", encoding="utf-8")
    (site / "css" / "a.css").write_text("h1{}", encoding="utf-8")
    (site / ".env").write_text("TOKEN=x", encoding="utf-8")
    (site / "id_rsa").write_text("key", encoding="utf-8")
    (made / "secret.txt").write_text("outside", encoding="utf-8")
    (site / "out.txt").symlink_to(made / "secret.txt")
    return made


def _boundary(home: Path) -> Boundary:
    return Boundary.of(FilesConfig(write_roots=["~/Documents"]), home)


@pytest.fixture
def served(home: Path) -> Iterator[FolderServer]:
    server = FolderServer(home / "Documents" / "site", _boundary(home))
    server.start()
    yield server
    server.stop()


@pytest.mark.parametrize("where", ["secret.txt", ".", "Documents"], ids=["file", "home", "root"])
def test_only_a_folder_jarvis_may_write_is_served(home: Path, where: str) -> None:
    with pytest.raises((FileRefusalError, NotADirectoryError)):
        FolderServer(home / where, _boundary(home))


def test_its_files_are_served(served: FolderServer) -> None:
    assert served.read("/") == b"<h1>Built</h1>"
    assert served.read("/css/a.css") == b"h1{}"
    assert served.read("/css/a.css?v=2") == b"h1{}"


@pytest.mark.parametrize(
    "target",
    [
        "/../secret.txt",
        "/%2e%2e/secret.txt",
        "/out.txt",
        "/.env",
        "/id_rsa",
        "/missing.html",
        "/css",
        "/%00",
        "/a%00b.html",
    ],
)
def test_nothing_outside_hidden_private_or_missing_is_served(
    served: FolderServer, target: str
) -> None:
    assert served.read(target) is None


def _get(port: int, request: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
        client.sendall(request)
        data = b""
        while chunk := client.recv(4096):
            data += chunk
        return data


def _from_proxy(served: FolderServer, request: bytes, host: str = "") -> bytes:
    """Return the request as the preview's proxy sends it on: its token, the origin's Host."""
    line, _, rest = request.partition(b"\r\n")
    host = host or f"127.0.0.1:{served.port}"
    extra = f"Host: {host}\r\n{served.header}: {served.token}\r\n".encode()
    return line + b"\r\n" + extra + rest


def test_it_listens_on_loopback_and_answers_only_reads(served: FolderServer) -> None:
    assert served.origin.startswith("http://127.0.0.1:")
    page = _get(served.port, _from_proxy(served, b"GET / HTTP/1.0\r\n\r\n"))
    posted = _get(
        served.port, _from_proxy(served, b"POST / HTTP/1.0\r\nContent-Length: 1\r\n\r\nx")
    )

    assert page.endswith(b"<h1>Built</h1>")
    assert b"Cache-Control: no-store" in page
    assert b"X-Content-Type-Options: nosniff" in page
    assert posted.startswith(b"HTTP/1.0 501")


@pytest.mark.parametrize(
    "request_",
    [
        b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n",  # another program: no token
        b"GET / HTTP/1.1\r\nHost: rebound.example:1\r\nX-Jarvis-Preview: x\r\n\r\n",
        b"GET /%00 HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n",
    ],
    ids=["no-token", "wrong-token", "nul"],
)
def test_a_request_that_did_not_come_through_the_preview_proxy_is_refused(
    served: FolderServer, request_: bytes
) -> None:
    # Another program on this PC, or a page in the owner's own browser that renamed itself
    # to 127.0.0.1 (DNS rebinding), reads nothing of the project.
    answer = _get(served.port, request_)

    assert answer.startswith(b"HTTP/1.0 403")
    assert b"Built" not in answer


def test_a_request_for_another_host_is_refused_even_with_the_token(served: FolderServer) -> None:
    answer = _get(served.port, _from_proxy(served, b"GET / HTTP/1.1\r\n\r\n", "evil.example"))

    assert answer.startswith(b"HTTP/1.0 403")


def test_a_file_of_an_unknown_type_is_never_sent_as_a_page(
    home: Path, served: FolderServer
) -> None:
    (home / "Documents" / "site" / "notes.unknownext").write_text("<script>x</script>")

    answer = _get(served.port, _from_proxy(served, b"GET /notes.unknownext HTTP/1.0\r\n\r\n"))

    assert b"Content-Type: application/octet-stream" in answer
    assert b"text/html" not in answer


@pytest.mark.parametrize("swapped", ["file", "folder"])
def test_a_file_or_folder_swapped_for_a_link_after_the_check_is_not_followed(
    home: Path, served: FolderServer, monkeypatch: pytest.MonkeyPatch, swapped: str
) -> None:
    # A build may replace a file or a folder while it is served: nothing is followed out.
    site = home / "Documents" / "site"
    (site / "css" / "notes.txt").write_text("project", encoding="utf-8")
    (home / "notes.txt").write_text("outside", encoding="utf-8")
    real = Boundary.secret

    def swap_then_check(boundary: Boundary, path: Path) -> bool:
        secret = real(boundary, path)
        if path.name == "notes.txt" and not (site / "css").is_symlink():
            if swapped == "file":
                (site / "css" / "notes.txt").unlink()
                (site / "css" / "notes.txt").symlink_to(home / "notes.txt")
            else:
                (site / "css").rename(site / "css-old")
                (site / "css").symlink_to(home)
        return secret

    monkeypatch.setattr(Boundary, "secret", swap_then_check)

    assert served.read("/css/notes.txt") is None
    assert (site / "css" if swapped == "folder" else site / "css" / "notes.txt").is_symlink()


def test_the_opened_preview_root_must_still_be_inside_the_boundary(home: Path) -> None:
    documents = home / "Documents"
    served = FolderServer(documents / "site", _boundary(home))
    relocated = home / "relocated"
    documents.rename(relocated)
    documents.symlink_to(relocated, target_is_directory=True)
    assert documents.is_symlink()

    try:
        with pytest.raises(FileRefusalError):
            served.start()
    finally:
        served.stop()


def test_the_root_descriptor_closes_if_setting_up_the_server_fails(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site = home / "Documents" / "site"
    served = FolderServer(site, _boundary(home))
    opened: list[int] = []
    real_open = os.open

    def remember(path: str | Path, flags: int, *args: int, **kwargs: int) -> int:
        fd = real_open(path, flags, *args, **kwargs)
        if path == site:
            opened.append(fd)
        return fd

    def fail(*_args: object) -> object:
        msg = "test listener could not start"
        raise OSError(msg)

    monkeypatch.setattr(os, "open", remember)
    monkeypatch.setattr(preview, "_Server", fail)
    try:
        with pytest.raises(OSError, match="test listener could not start"):
            served.start()
        (fd,) = opened
        with pytest.raises(OSError, check=lambda exc: exc.errno == EBADF):
            os.fstat(fd)
    finally:
        served.stop()


def _free_slots(server: FolderServer) -> int:
    """Return how many connections the running server would still take."""
    made = server._server
    assert made is not None
    handler = cast("type[preview._PreviewHandler]", made.RequestHandlerClass)
    return handler.slots._value


def _closed_by_the_server(client: socket.socket, within: float) -> bool:
    """Return whether the server closes `client`'s connection (an empty read) within `within`."""
    client.settimeout(within)
    try:
        return client.recv(1) == b""
    except TimeoutError:
        return False


def test_a_connection_that_never_finishes_its_request_is_dropped(
    served: FolderServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    handler = preview._PreviewHandler
    assert handler.timeout == preview.READ_TIMEOUT_S  # set at all: the standard library's is None
    monkeypatch.setattr(handler, "timeout", 0.3)
    with socket.create_connection(("127.0.0.1", served.port)) as client:
        client.sendall(b"GET / HT")  # no end of line, and no token needed to hold a thread

        assert _closed_by_the_server(client, within=3)


def test_connections_past_the_cap_are_closed_at_once_and_a_slot_comes_back(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(preview, "MAX_CONNECTIONS", 3)
    server = FolderServer(home / "Documents" / "site", _boundary(home))
    server.start()
    held: list[socket.socket] = []
    try:
        for _ in range(3):
            held.append(socket.create_connection(("127.0.0.1", server.port)))
            held[-1].sendall(b"GET / HT")
        assert wait_until(lambda: _free_slots(server) == 0)  # the three handlers took their slots

        with socket.create_connection(("127.0.0.1", server.port)) as over:
            assert _closed_by_the_server(over, within=3)

        held.pop().close()  # one slot is free again
        assert wait_until(lambda: _free_slots(server) == 1)
        page = _get(server.port, _from_proxy(server, b"GET / HTTP/1.0\r\n\r\n"))
        assert page.endswith(b"<h1>Built</h1>")
    finally:
        for client in held:
            client.close()
        server.stop()


def test_a_directory_without_its_slash_redirects_and_serves_html(
    home: Path,
    served: FolderServer,
) -> None:
    (home / "Documents" / "site" / "css" / "index.html").write_text("Directory", encoding="utf-8")
    request = _from_proxy(served, b"GET /css?v=2 HTTP/1.0\r\n\r\n")
    reply = _get(served.port, request)

    assert reply.startswith(b"HTTP/1.0 308")
    assert b"Location: /css/?v=2\r\n" in reply
    page = _get(served.port, _from_proxy(served, b"GET /css/?v=2 HTTP/1.0\r\n\r\n"))
    assert b"Content-Type: text/html\r\n" in page
    assert page.endswith(b"Directory")


def test_a_redirect_location_is_percent_encoded(home: Path, served: FolderServer) -> None:
    # Code scanning: the Location header was built from the request path as it came.
    (home / "Documents" / "site" / 'a"b').mkdir()
    (home / "Documents" / "site" / 'a"b' / "index.html").write_text("Quoted", encoding="utf-8")

    reply = _get(served.port, _from_proxy(served, b'GET /a"b?x=<1> HTTP/1.0\r\n\r\n'))

    assert reply.startswith(b"HTTP/1.0 308")
    assert b"Location: /a%22b/?x=%3C1%3E\r\n" in reply


def test_preview_file_opens_cannot_acquire_a_controlling_terminal(
    served: FolderServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    flags_used: list[int] = []
    real_open = os.open

    def remember(path: str | Path, flags: int, *args: int, **kwargs: int) -> int:
        if path == "a.css":
            flags_used.append(flags)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", remember)

    assert served.read("/css/a.css") == b"h1{}"
    (flags,) = flags_used
    assert flags & os.O_NOCTTY


def test_a_file_with_a_second_name_elsewhere_is_not_served(
    home: Path, served: FolderServer
) -> None:
    # A hard link passes every path check, but could be a file from outside the project.
    os.link(home / "secret.txt", home / "Documents" / "site" / "linked.txt")

    assert served.read("/linked.txt") is None


def test_something_other_than_a_file_is_not_served(home: Path, served: FolderServer) -> None:
    os.mkfifo(home / "Documents" / "site" / "pipe.html")

    assert served.read("/pipe.html") is None


def _ask(proxy: EgressProxy, request: bytes) -> bytes:
    line, _, rest = request.partition(b"\r\n")
    signed = line + b"\r\nProxy-Authorization: " + proxy.authorization.encode() + b"\r\n" + rest
    with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as client:
        client.sendall(signed)
        data = b""
        while chunk := client.recv(4096):
            data += chunk
        return data


def test_the_preview_proxy_reaches_its_one_port_and_nothing_else(served: FolderServer) -> None:
    proxy = EgressProxy(local_port=served.port, local_header=(served.header, served.token))
    proxy.start()
    host = f"127.0.0.1:{served.port}"
    try:
        ok = _ask(proxy, f"GET {served.origin}/ HTTP/1.1\r\nHost: {host}\r\n\r\n".encode())
        forged = _ask(
            proxy,
            f"GET {served.origin}/ HTTP/1.1\r\nHost: {host}\r\n{served.header}: x\r\n\r\n".encode(),
        )
        refused = [
            _ask(proxy, f"GET {url} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
            for url in (
                "http://127.0.0.1:8080/v1/models",
                "http://127.0.0.1:8888/",
                f"http://localhost:{served.port}/",
                "http://93.184.215.14/",
            )
        ]
        tunnel = _ask(proxy, b"CONNECT example.com:443 HTTP/1.1\r\n\r\n")
    finally:
        proxy.stop()

    assert ok.startswith((b"HTTP/1.0 200", b"HTTP/1.1 200"))
    assert forged.startswith((b"HTTP/1.0 200", b"HTTP/1.1 200"))  # the page's own is replaced
    assert all(answer.startswith(b"HTTP/1.1 403") for answer in refused)
    assert tunnel.startswith(b"HTTP/1.1 403")


def test_a_preview_browser_opens_only_its_project(tmp_path: Path, served: FolderServer) -> None:
    fake = FakeAgentBrowser(Page(url=f"{served.origin}/"))
    browser = preview_browser(
        served, "/usr/bin/agent-browser", tmp_path / "b", idle_close_s=60, run=fake
    )

    origin = served.origin
    view = browser.open(f"{origin}/")
    for elsewhere in ("https://example.com/", "http://127.0.0.1:8080/", "file:///etc/passwd"):
        with pytest.raises(BrowserError):
            browser.open(elsewhere)
    browser.close()

    assert view.url == f"{origin}/"


def test_the_web_browser_still_refuses_the_preview_origin(
    tmp_path: Path, served: FolderServer
) -> None:
    browser = Browser("/usr/bin/agent-browser", tmp_path / "b", idle_close_s=60)

    with pytest.raises(BrowserError):
        browser.open(f"{served.origin}/")


def test_closing_a_preview_browser_stops_its_server(tmp_path: Path, home: Path) -> None:
    server = FolderServer(home / "Documents" / "site", _boundary(home))
    server.start()
    fake = FakeAgentBrowser(Page(url=f"{server.origin}/"))
    browser = preview_browser(
        server, "/usr/bin/agent-browser", tmp_path / "b", idle_close_s=60, run=fake
    )
    browser.open(f"{server.origin}/")
    port = server.port

    browser.close()

    assert server.port == 0
    with pytest.raises(ConnectionRefusedError):
        socket.create_connection(("127.0.0.1", port), timeout=1).close()


# --- the preview an operation starts (`app.preview_starter`) -----------------------------------


def _starter(home: Path) -> Callable[[str], tuple[Browser, str]]:
    cfg = Config(files=FilesConfig(write_roots=["~/Documents"]))
    return preview_starter(cfg, "/usr/bin/agent-browser", home)


def test_a_page_is_previewed_with_its_folder_served_and_the_page_opened_first(home: Path) -> None:
    session, address = _starter(home)(str(home / "Documents" / "site" / "index.html"))
    try:
        assert address.startswith("http://127.0.0.1:")
        assert address.endswith("/index.html")
        with socket.create_connection(("127.0.0.1", int(address.split(":")[2].split("/")[0]))):
            pass  # the folder's server listens
    finally:
        session.close()
    port = int(address.split(":")[2].split("/")[0])
    with pytest.raises(OSError, match=r"."), socket.create_connection(("127.0.0.1", port), 1):
        pass  # closing the session stopped the server


def test_a_query_after_the_page_reaches_the_page_and_the_page_is_served(home: Path) -> None:
    """Regression: `index.html?selftest=1` was looked up as a file of that name, a 404."""
    session, address = _starter(home)(str(home / "Documents" / "site" / "index.html?selftest=1"))
    session.close()
    served = FolderServer(home / "Documents" / "site", _boundary(home))
    served.start()
    try:
        page = _get(
            served.port, _from_proxy(served, b"GET /index.html?selftest=1 HTTP/1.0\r\n\r\n")
        )
    finally:
        served.stop()

    assert address.endswith("/index.html?selftest=1")
    assert page.endswith(b"<h1>Built</h1>")


@pytest.mark.parametrize("where", [".", "Projects/site", "Documents/none/index.html"])
def test_a_preview_outside_the_write_roots_or_of_nothing_is_refused(home: Path, where: str) -> None:
    (home / "Projects" / "site").mkdir(parents=True, exist_ok=True)

    with pytest.raises(OperationError, match=r"outside|no folder|not"):
        _starter(home)(str(home / where))


def test_workspace_root_preview_allowed_only_when_opted_in(home: Path) -> None:
    ws = home / "workspace"
    ws.mkdir(mode=0o700)
    (ws / "index.html").write_text("<h1>Root build</h1>", encoding="utf-8")
    cfg = Config(files=FilesConfig(workspace=str(ws), read_roots=[str(ws)], write_roots=[str(ws)]))
    desktop = preview_starter(cfg, "/usr/bin/agent-browser", home)

    def whole(path: str) -> tuple[Browser, str]:  # as the page reader opens one for Jarvis Web
        boundary = files_boundary(cfg, home)
        return preview.open_preview(
            path,
            boundary,
            "/usr/bin/agent-browser",
            home / "preview",
            idle_close_s=60,
            allow_workspace_root=True,
        )

    with pytest.raises(OperationError):
        desktop(str(ws / "index.html"))
    with pytest.raises(OperationError):
        desktop(str(ws))

    for target, expected in ((str(ws), "/"), (str(ws / "index.html"), "/index.html")):
        session, address = whole(target)
        try:
            assert address.startswith("http://127.0.0.1:")
            assert address.endswith(expected)
        finally:
            session.close()


def test_cloud_preview_never_serves_a_mixed_build(home: Path) -> None:
    folder = home / "Documents" / "site"
    server = FolderServer(folder, _boundary(home), allow_workspace_root=True)
    server.start()
    try:
        assert server.read("/css/a.css") == b"h1{}"
        (folder / "css/a.css").write_bytes(b"new")
        (folder / "new.js").write_bytes(b"new")
        assert server.read("/css/a.css") is None
        assert server.read("/new.js") is None
        assert server.read("/out.txt") is None
        assert server.read("/.env") is None
        assert server.read("/id_rsa") is None
    finally:
        server.stop()
