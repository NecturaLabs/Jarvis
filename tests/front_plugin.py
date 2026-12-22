"""Run the web server's tests with the Rust program at its address, unchanged.

    export JARVIS_WEB_PROGRAM=…/jarvis-web PYTHONPATH=tests
    uv run pytest -p front_plugin tests/test_webchat_service.py

Each `Server` a test starts then listens through `jarvis-web`: what the test asks reaches the
program first, as in the live service with `webchat.server = "rust"`.
"""

import time

from front_program import program

from jarvis_host.webchat.front import FrontServer
from jarvis_host.webchat.server import Server

_fronts: dict[Server, FrontServer] = {}
_close = Server.server_close


def _serve_forever(self: Server, _poll_interval: float = 0.5) -> None:
    _fronts[self] = FrontServer(program(), self, [self.socket])
    _fronts[self].serve_forever()


def _shutdown(self: Server) -> None:
    deadline = time.monotonic() + 5
    while self not in _fronts and time.monotonic() < deadline:
        time.sleep(0.01)
    _fronts[self].shutdown()


def _server_close(self: Server) -> None:
    if (front := _fronts.pop(self, None)) is None:
        _close(self)
    else:
        front.server_close()


def pytest_configure() -> None:
    """Put the program in front of every server the tests of this run start."""
    for name, change in (
        ("serve_forever", _serve_forever),
        ("shutdown", _shutdown),
        ("server_close", _server_close),
    ):
        setattr(Server, name, change)
