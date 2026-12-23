"""Run the web server's tests with the Rust program at its address, unchanged.

    export JARVIS_WEB_PROGRAM=…/jarvis-web PYTHONPATH=tests
    uv run pytest -p front_plugin tests/test_webchat_service.py

Each `Server` a test starts then listens through `jarvis-web`: what the test asks reaches the
program first, as in the live service with `webchat.server = "rust"`.

A server without accounts is Python's alone. The tests of requests, of what an account sees of
itself and of the page's voice start such ones, so theirs get the account `local`, which every
page is signed in to.
"""

import os
import signal
import threading
import time
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import httpx
import pytest
from front_program import program
from gateway_client import WebSocket

from jarvis_host.webchat import front
from jarvis_host.webchat.auth import SESSION_COOKIE, AuthStore, DiscordAuth, Identity
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.front import FrontServer
from jarvis_host.webchat.server import Server, Site

if TYPE_CHECKING:
    from collections.abc import Mapping

    from jarvis_host.webchat.auth import OAuthProvider

_fronts: dict[Server, FrontServer] = {}
_starting = threading.Lock()
_close = Server.server_close
_send = httpx.Client.send
_dial = WebSocket.__init__
_run_of = ChatService.run_of

ABOUT_REQUESTS = (
    "test_webchat_queue.py",
    "test_webchat_runs.py",
    "test_webchat_steering.py",
    # What an account sees of itself.
    "test_the_profiles_memories_are_listed_searched_and_forgotten",
    "test_the_instructions_jarvis_keeps_are_listed_beside_memories_and_forgotten",
    "test_image_upload_reencodes_attaches_and_enforces_limits",
    # The page's voice.
    "test_nothing_is_served_until_the_current_terms_are_accepted",
    "test_voice_demos",
    "test_webchat_hardening.py",
)
# They change the Python server from within, so it answers them by itself.
# `test_webchat_front_queue.py` checks the same on both.
PYTHONS_OWN = (
    "test_a_refused_send_leaves_a_held_queue_held",
    "test_a_message_whose_run_fails_to_start_unexpectedly_is_put_back",
    "test_a_send_now_that_cannot_start_says_so_and_not_that_another_chat_is_busy",
    "test_a_page_does_not_wait_for_a_run_that_cannot_start_yet",
    "test_a_new_chat_is_found_while_its_next_message_starts",
)
LOCAL = Identity("1", "Owner", email="owner@example.com", linked_profile="local")
# The servers that got an account here, and the session of their pages.
_accounts: dict[Server, DiscordAuth] = {}
_pages: dict[Server, str] = {}


def _with_account(server: Server, site: Site) -> Site:
    test = os.environ.get("PYTEST_CURRENT_TEST", "")
    is_ours = any(name in test for name in ABOUT_REQUESTS)
    if site.auth is not None:
        if site.auth is not _accounts.get(server):  # the test has accounts of its own
            _pages.pop(server, None)
        return site
    if not is_ours or any(name in test for name in PYTHONS_OWN):
        return site
    store = AuthStore(site.root / "access.sqlite3")
    store.allow_discord(LOCAL.principal, permitted=True, owner=True)
    _pages[server] = store.grant(LOCAL) or ""
    _accounts[server] = DiscordAuth("2000", "a secret", "http://127.0.0.1/x", store)
    return replace(site, auth=_accounts[server])


def _signed_in(self: httpx.Client, request: httpx.Request, **how: object) -> httpx.Response:
    for server, token in _pages.items():
        if server.server_address[1] == request.url.port:
            request.headers.setdefault("Cookie", f"{SESSION_COOKIE}={token}")
    return _send(self, request, **how)  # ty: ignore[invalid-argument-type] - as they came


def _dialled(
    self: WebSocket, origin: str, path: str, headers: Mapping[str, str], **how: float
) -> None:
    for server, token in _pages.items():
        if server.server_address[1] == urlsplit(origin).port:
            headers = {"Cookie": f"{SESSION_COOKIE}={token}", **headers}
    _dial(self, origin, path, headers, **how)


@dataclass(frozen=True)
class _Elsewhere:
    """A request that the program runs, as far as a test asks its server for it."""

    service: ChatService
    profile: str
    request: str
    chat: str
    started_at: float

    def going(self) -> bool:
        now = _program_runs(self.service, self.profile)
        return now is not None and now.request == self.request

    @property
    def finished(self) -> bool:
        return not self.going()


def _program_runs(service: ChatService, profile: str, chat: str | None = None) -> _Elsewhere | None:
    if service.keeper is None:
        return _run_of(service, profile, chat)  # ty: ignore[invalid-explicit-return] - Python's own
    run = service.keeper.run(profile)
    if run is None or chat not in {None, run["chat"]}:
        return None
    names = (str(run[name]) for name in ("request", "chat"))
    return _Elsewhere(service, profile, *names, float(str(run["started_at"])))


def _serve_forever(self: Server, _poll_interval: float = 0.5) -> None:
    with _starting:
        _fronts[self] = FrontServer(program(), self, [self.socket])
    _fronts[self].serve_forever()


def _shutdown(self: Server) -> None:
    deadline = time.monotonic() + 5
    while self not in _fronts and time.monotonic() < deadline:
        time.sleep(0.01)
    _fronts[self].shutdown()
    _pages.pop(self, None)
    _accounts.pop(self, None)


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
        value = _with_account(self, value)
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
_LIMIT = "it lowers a limit of the Python server"
_LINE = "it watches the line of the Python server"
_SITES = "it changes how the Python server releases a site"
# `test_webchat_front_voice.py` and `test_webchat_front_voice_waits.py` have a stand-in for it.
_SPEECH = "the program asks the speech service, and this one hears and speaks in Python"
# What these change in the Python server, the program does not have.
OF_PYTHON = {
    "test_server_daemon_threads_and_speech_busy_returns_429": _SPEECH,
    "test_speech_routes_take_only_recordings_and_saved_replies": _SPEECH,
    "test_a_kept_reply_is_sent_as_opus_to_a_page_that_plays_it": _SPEECH,
    "test_speech_uses_request_after_the_oldest_turn_is_evicted": _SPEECH,
    "test_gateway_voice_uses_the_signed_in_profile": _SPEECH,
    "test_a_browser_stays_signed_in_until_it_is_unused_for_fourteen_days": _CLOCK,
    "test_a_cookie_a_browser_may_soon_drop_is_given_again": _CLOCK,
    "test_a_host_from_before_saves_nothing_of_a_report": "it makes an older Python server",
    "test_without_the_program_a_report_is_not_the_clients_fault": "Rust has the builder in itself",
    # `api/gateway/voice.rs` has tests of these limits, with a clock of their own.
    "test_a_page_that_sends_next_to_nothing_is_let_go": _LIMIT,
    "test_a_page_that_stops_sending_is_let_go": _LIMIT,
    "test_a_dictation_ends_by_itself_at_its_limit": _LIMIT,
    # The order in which the Python server lets go of its line and queues.
    "test_a_sign_out_or_revoke_drops_the_queue_before_it_stops_the_run": _LINE,
    "test_a_browser_is_signed_out_before_its_messages_are_dropped": _LINE,
    "test_logout_cancels_only_its_own_session_request": _LINE,
    # `test_webchat_front_releases.py` checks what is refused, and that the old page stays.
    "test_actual_serving_failure_rolls_back_before_readers_switch": _SITES,
    "test_failed_or_ambiguous_relay_has_no_receipt_or_effect": _SITES,
}


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Leave out the tests above. `test_webchat_front_{accounts,queue}.py` check their rules."""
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
    setattr(httpx.Client, "send", _signed_in)  # ruff: ignore[setattr-with-constant] - as above
    setattr(WebSocket, "__init__", _dialled)  # ruff: ignore[setattr-with-constant] - as above
    setattr(ChatService, "run_of", _program_runs)  # ruff: ignore[setattr-with-constant] - as above
