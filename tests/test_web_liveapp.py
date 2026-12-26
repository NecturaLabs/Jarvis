"""Previews of an app that a command serves: its own socket, and nothing else of this computer."""

from __future__ import annotations

import os
import socket
import threading
from typing import TYPE_CHECKING

import pytest
from test_web_browser import FakeAgentBrowser, Page
from test_web_browser import browser_exit as browser_exit  # ruff: ignore[useless-import-alias] - share the autouse fixture

from jarvis.operations import OperationError
from jarvis_host.web.browser import Browser, BrowserError
from jarvis_host.web.liveapp import open_app

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from jarvis_host.web.proxy import EgressProxy

PROGRAM = "/usr/bin/agent-browser"


class _App:
    """What the engine leads to a command's server: it greets whoever sends a request."""

    def __init__(self, path: Path, says: bytes, *, listens: bool = True) -> None:
        super().__init__()
        self._says, self._listens = says, listens
        self.heard: list[bytes] = []
        self._line = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._line.bind(str(path))
        self._line.listen(16)
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                visit, _ = self._line.accept()
            except OSError:
                return
            if self._listens:
                threading.Thread(target=self._answer, args=(visit,), daemon=True).start()
            else:
                visit.close()

    def _answer(self, visit: socket.socket) -> None:
        with visit:
            if head := visit.recv(65536):
                self.heard.append(head)
                visit.sendall(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + self._says)

    def close(self) -> None:
        self._line.shutdown(socket.SHUT_RDWR)
        self._line.close()


@pytest.fixture
def apps(tmp_path: Path) -> Path:
    made = tmp_path / "apps"
    made.mkdir()
    return made


@pytest.fixture
def service() -> Iterator[int]:
    """Have a service of this computer listen on the port that a command names too."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        server.settimeout(0.2)
        yield server.getsockname()[1]
        with pytest.raises(TimeoutError):  # nobody came, whatever the test did
            server.accept()


def _open(
    apps: Path, task: str = "b1", page: str = "", *, ready_s: float = 1.0
) -> tuple[Browser, str, EgressProxy]:
    """Open an app and return its browser, its address and the proxy that browser gets."""
    made: list[Callable[[], EgressProxy]] = []

    def make(program: str, root: Path, **options: object) -> Browser:
        made.append(options["proxy"])  # ty: ignore[invalid-argument-type] - what `open_app` gives
        address = f"{options['origin']}/"
        fake = FakeAgentBrowser(Page(url=address))
        return Browser(program, root, run=fake, **options)  # ty: ignore[invalid-argument-type] - as above

    browser, address = open_app(
        task,
        page,
        PROGRAM,
        apps.parent / "b",
        idle_close_s=60,
        make=make,
        folder=apps,
        ready_s=ready_s,
    )
    return browser, address, made[0]()


def _ask(proxy: EgressProxy, request: bytes, then: bytes = b"") -> bytes:
    signed = b"Proxy-Authorization: " + proxy.authorization.encode() + b"\r\n\r\n"
    with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as line:
        line.sendall(request + signed)
        said = b""
        while data := line.recv(65536):
            said += data
            if then and said.endswith(b"\r\n\r\n"):
                line.sendall(then)
                then = b""
        return said


def test_an_app_is_reached_at_its_socket_and_never_at_the_port_of_this_computer(
    apps: Path, service: int
) -> None:
    app = _App(apps / f"b1.{service}.sock", b"the app")
    browser, address, proxy = _open(apps, page="/login?next=a b#top")
    here = f"127.0.0.1:{service}".encode()
    proxy.start()
    try:
        page = _ask(proxy, b"GET http://" + here + b"/a HTTP/1.1\r\nHost: " + here + b"\r\n")
        # A web socket of the page goes by a tunnel.
        upgrade = b"GET /live HTTP/1.1\r\nUpgrade: websocket\r\n\r\n"
        tunnel = _ask(proxy, b"CONNECT " + here + b" HTTP/1.1\r\n", upgrade)
    finally:
        proxy.stop()
        app.close()

    assert address == f"http://127.0.0.1:{service}/login?next=a%20b#top"
    assert page.endswith(b"the app")
    assert tunnel.startswith(b"HTTP/1.1 200")
    assert tunnel.endswith(b"the app")
    assert app.heard[-1] == upgrade
    assert browser.preview_build is not None
    assert browser.preview_build() == f"b1-{service}"


def test_the_preview_of_an_app_reaches_nothing_else(apps: Path, service: int) -> None:
    app = _App(apps / "b1.4000.sock", b"the app")
    browser, _, proxy = _open(apps)
    proxy.start()
    try:
        refused = [
            _ask(proxy, f"GET http://{where}/ HTTP/1.1\r\nHost: {where}\r\n".encode())
            for where in (f"127.0.0.1:{service}", "localhost:4000", "example.com", "10.0.0.1:4000")
        ]
        tunnel = _ask(proxy, f"CONNECT 127.0.0.1:{service} HTTP/1.1\r\n".encode())
    finally:
        proxy.stop()
        app.close()

    assert all(answer.startswith(b"HTTP/1.1 403") for answer in (*refused, tunnel))
    for elsewhere in ("https://example.com/", f"http://127.0.0.1:{service}/", "file:///etc/passwd"):
        with pytest.raises(BrowserError):
            browser.open(elsewhere)


@pytest.mark.parametrize("task", ["b2", "b11", "", "..", "b1.4000", "../apps/b1", "b", "begins0"])
def test_only_the_command_that_was_named_is_opened(apps: Path, task: str) -> None:
    app = _App(apps / "b1.4000.sock", b"the app")
    begins = _App(apps / "begins0.4001.sock", b"not yet")
    try:
        with pytest.raises(OperationError):
            _open(apps, task)
    finally:
        app.close()
        begins.close()


@pytest.mark.parametrize("kind", ["link", "file"])
def test_a_name_that_is_no_socket_leads_nowhere(apps: Path, tmp_path: Path, kind: str) -> None:
    other = _App(tmp_path / "other.sock", b"another chat")
    at = apps / "b1.4000.sock"
    if kind == "link":
        at.symlink_to(tmp_path / "other.sock")
    else:
        at.write_text("", encoding="utf-8")
    try:
        with pytest.raises(OperationError, match="Nothing answers on port 4000 of b1"):
            _open(apps, ready_s=0.1)
    finally:
        other.close()

    assert other.heard == []


def test_a_socket_swapped_for_a_link_after_the_look_is_not_followed(
    apps: Path, tmp_path: Path
) -> None:
    app = _App(apps / "b1.4000.sock", b"the app")
    other = _App(tmp_path / "other.sock", b"another chat")
    _, _, proxy = _open(apps)
    (apps / "b1.4000.sock").unlink()
    (apps / "b1.4000.sock").symlink_to(tmp_path / "other.sock")
    proxy.start()
    try:
        answer = _ask(proxy, b"GET http://127.0.0.1:4000/ HTTP/1.1\r\nHost: 127.0.0.1:4000\r\n")
    finally:
        proxy.stop()
        app.close()
        other.close()

    assert answer.startswith(b"HTTP/1.1 403")
    assert other.heard == []


def test_a_server_that_does_not_listen_is_told_of_and_one_that_starts_late_is_waited_for(
    apps: Path,
) -> None:
    silent = _App(apps / "b1.4000.sock", b"", listens=False)
    with pytest.raises(OperationError, match="command_output"):
        _open(apps, ready_s=0.3)
    silent.close()
    (apps / "b1.4000.sock").unlink()

    late = _App(apps / "b1.4000.sock", b"the app", listens=False)
    threading.Timer(0.5, setattr, (late, "_listens", True)).start()
    _, address, _ = _open(apps, ready_s=10)
    late.close()

    assert address == "http://127.0.0.1:4000/"
    assert late.heard == []  # the look asked it for nothing


def test_no_folder_of_apps_is_no_app(tmp_path: Path) -> None:
    with pytest.raises(OperationError, match="No background command b1 serves"):
        _open(tmp_path / "nowhere")
    assert not os.path.lexists(tmp_path / "nowhere")
