"""Run the web server's tests with the Rust program at its address, unchanged.

    export JARVIS_WEB_PROGRAM=…/jarvis-web PYTHONPATH=tests
    uv run pytest -p front_plugin tests/test_webchat_service.py

Each `Server` a test starts then listens through `jarvis-web`: what the test asks reaches the
program first, as in the live service with `webchat.server = "rust"`.
"""

import os
import signal
import threading
import time
from typing import TYPE_CHECKING

import pytest
from front_program import program

from jarvis_host.webchat import front
from jarvis_host.webchat.front import FrontServer
from jarvis_host.webchat.server import Server, Site

if TYPE_CHECKING:
    from jarvis_host.webchat.auth import OAuthProvider

_fronts: dict[Server, FrontServer] = {}
_starting = threading.Lock()
_close = Server.server_close


def _serve_forever(self: Server, _poll_interval: float = 0.5) -> None:
    with _starting:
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


def _set(self: Server, name: str, value: object) -> None:
    """Make the tables with the site, and start the program again when a test changes its site.

    The service does both before anyone connects.
    """
    if isinstance(value, Site):
        front.prepare(value)
    with _starting:
        self.__dict__[name] = value
        running = _fronts.get(self) if name == "site" else None
    if running is not None:
        before = running.pid
        os.kill(before, signal.SIGKILL)
        while running.pid == before:
            time.sleep(0.01)


_CLOCK = "it moves the clock of the Python server"
# What these change in the Python server, the program does not have.
OF_PYTHON = {
    "test_a_browser_stays_signed_in_until_it_is_unused_for_fourteen_days": _CLOCK,
    "test_a_cookie_a_browser_may_soon_drop_is_given_again": _CLOCK,
    "test_a_host_from_before_saves_nothing_of_a_report": "it makes an older Python server",
    "test_without_the_program_a_report_is_not_the_clients_fault": "Rust has the builder in itself",
}


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Leave out the tests above.

    `test_webchat_front_accounts.py` checks the rules of the clock on both.
    """
    for item in items:
        if reason := OF_PYTHON.get(item.name.partition("[")[0]):
            item.add_marker(pytest.mark.skip(reason=reason))


def pytest_configure() -> None:
    """Put the program in front of every server the tests of this run start.

    None of them may ask a real provider: the program is out of reach of `conftest.py`.
    """
    front.CRASHES = 1000  # `_set` ends the program too
    provider = front.provider

    def never_asked(auth: OAuthProvider | None, user_url: str = "") -> dict[str, object] | None:
        known = provider(auth, user_url)
        return known and known | {"exchange": False}

    setattr(front, "provider", never_asked)  # ruff: ignore[setattr-with-constant] - ty: a module's own function
    for name, change in (
        ("serve_forever", _serve_forever),
        ("shutdown", _shutdown),
        ("server_close", _server_close),
        ("__setattr__", _set),
    ):
        setattr(Server, name, change)
