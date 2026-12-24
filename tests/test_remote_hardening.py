"""Review findings on the model server on another machine (ADR 0020): each one pinned by a test.

Nothing here reaches a real server, resolver, terminal of the owner or systemd: requests are
answered by httpx mock transports, names by a patched resolver, the clock by a fake one.
"""

import io
import json
import logging
import socket
import ssl
import subprocess
import threading
from dataclasses import replace
from typing import TYPE_CHECKING

import httpx
import pytest
from python_commands import main as python_main
from strata_key import make_remote_key
from test_remote import KEY, LISTED, TUNNEL
from told_about import facts, needs_program, told_about

from jarvis import config, paths
from jarvis.agent import Limits
from jarvis.model import REMOTE_PROBE_CACHE_S, ModelStatus, RemoteModelError, StrataModel
from jarvis_host import app
from jarvis_host.cli import run as cli_run

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


__all__ = ["told_about"]

PYTHON = config.AgentConfig(engine="python")  # the engine is no part of what these tests are about


def _listing(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"data": [LISTED]})


def _inactive(_unit: str) -> str:
    return "inactive"


def _no_systemctl(*_args: str) -> int:
    return 0


def _remote(**settings: object) -> config.Config:
    return config.Config(
        strata=config.StrataConfig.model_validate({"mode": "remote", "url": TUNNEL, **settings}),
        spotify=config.SpotifyConfig(client_id="abc"),
    )


def _fake_strata(monkeypatch: pytest.MonkeyPatch, transport: httpx.MockTransport) -> None:
    real = app.strata_model

    def make(cfg: config.Config, key: str) -> StrataModel:
        return replace(real(cfg, key), transport=transport)

    monkeypatch.setattr(app, "strata_model", make)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point every XDG folder at `tmp_path` and stand in for systemd."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    return tmp_path


pytestmark = pytest.mark.usefixtures("host_namespace", "home")

DNS_NAME = "https://model.example.test"


class Clock:
    """A clock that moves only when a test or a `sleep` moves it."""

    def __init__(self) -> None:
        super().__init__()
        self.now = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def _resolving(monkeypatch: pytest.MonkeyPatch, *addresses: str) -> list[str]:
    """Answer every name lookup with `addresses`; return the names asked for."""
    asked: list[str] = []

    def resolve(host: str) -> list[str]:
        asked.append(host)
        return list(addresses)

    monkeypatch.setattr("jarvis.addresses.resolve_addresses", resolve)
    return asked


def _model(
    cfg: config.Config, transport: httpx.MockTransport, clock: Clock | None = None
) -> StrataModel:
    clock = clock or Clock()
    return replace(app.strata_model(cfg, KEY), transport=transport, clock=clock, sleep=clock.sleep)


def _refusing(clock: Clock, seconds: float, seen: list[httpx.Request]) -> httpx.MockTransport:
    def refuse(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        clock.now += seconds
        raise httpx.ConnectError("offline", request=request)

    return httpx.MockTransport(refuse)


# 1. The local facts line is dev's, byte for byte.


@needs_program
def test_the_local_facts_line_is_devs_and_only_remote_words_it_differently() -> None:
    limits = Limits(tool_text_chars=3000)
    local = facts(config.Config(), "voice", limits)
    assert "free software, running only on this PC; one agent, no hosted model." in local
    remote = facts(_remote(), "voice", limits)
    assert "running only on this PC" not in remote
    assert "one agent on this PC, no hosted model" in remote


# 2. A down backend costs a short, bounded silence.


def test_a_remote_probe_makes_one_short_attempt() -> None:
    clock = Clock()
    seen: list[httpx.Request] = []
    model = _model(_remote(), _refusing(clock, 2.0, seen), clock)

    status = model.probe()

    assert not status.reachable
    assert len(seen) == 1
    timeout = seen[0].extensions["timeout"]
    assert timeout["connect"] + timeout["read"] <= 3.0


def test_a_recent_probe_is_reused_for_a_few_seconds_whether_it_worked_or_not() -> None:
    clock = Clock()
    answers = [httpx.Response(200, json={"data": [LISTED]}), httpx.ConnectError("offline")]
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    model = _model(_remote(), httpx.MockTransport(respond), clock)
    assert model.probe().reachable
    clock.now += REMOTE_PROBE_CACHE_S - 1
    assert model.probe().reachable
    assert len(seen) == 1
    clock.now += 2  # past the cache
    assert not model.probe().reachable
    assert len(seen) == 2
    assert not model.probe().reachable  # the failure is cached too
    assert len(seen) == 2
    assert not model.is_loaded()
    assert len(seen) == 2


def test_a_turn_with_the_backend_down_waits_one_probe_and_one_attempt() -> None:
    clock = Clock()
    seen: list[httpx.Request] = []
    model = _model(_remote(), _refusing(clock, 2.0, seen), clock)

    assert model.is_loaded() is None  # what the agent asks at the top of a turn
    with pytest.raises(RemoteModelError):
        model.chat([], [])

    assert [r.method for r in seen] == ["GET", "POST"]
    assert clock.now - 1000.0 <= 4.0


def test_a_remote_connection_that_drops_is_retried_once_after_a_short_bounded_pause() -> None:
    clock = Clock()
    seen: list[httpx.Request] = []
    model = _model(_remote(), _refusing(clock, 0.0, seen), clock)

    with pytest.raises(RemoteModelError):
        model.chat([], [])

    assert [r.method for r in seen] == ["POST", "POST"]
    assert len(clock.slept) == 1
    assert 0 < clock.slept[0] <= 1.0


# 3. `jarvisctl status` takes `running` from the unit and never waits long for a down backend.


def test_the_services_remote_status_is_a_cached_short_probe() -> None:
    clock = Clock()
    seen: list[httpx.Request] = []
    model = _model(_remote(), _refusing(clock, 2.0, seen), clock)
    report = cli_run._remote_status(_remote(), model)
    assert report is not None

    first = report()
    second = report()

    assert first["model_reachable"] is False
    assert second == first
    assert len(seen) == 1
    assert clock.now - 1000.0 <= 3.0


# 4. A DNS name is held to the private-address rule IP literals get.


@pytest.mark.parametrize(
    "addresses", [["8.8.8.8"], ["192.168.1.20", "8.8.8.8"], ["2001:db8::1"], []]
)
def test_a_name_that_resolves_anywhere_public_is_refused_by_the_client(
    monkeypatch: pytest.MonkeyPatch, addresses: list[str]
) -> None:
    _resolving(monkeypatch, *addresses)
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"data": [LISTED]})

    model = _model(_remote(url=DNS_NAME), httpx.MockTransport(respond))
    status = model.probe()
    assert not status.reachable
    assert "private network" in status.issue
    with pytest.raises(RemoteModelError, match="private network"):
        model.chat([], [])
    assert not seen


@pytest.mark.parametrize(
    "addresses",
    [["192.168.1.20"], ["100.101.102.103"], ["10.0.0.5", "fd00::20"], ["127.0.0.1", "::1"]],
)
def test_a_name_that_resolves_only_to_private_addresses_is_used(
    monkeypatch: pytest.MonkeyPatch, addresses: list[str]
) -> None:
    asked = _resolving(monkeypatch, *addresses)
    model = _model(
        _remote(url=DNS_NAME),
        httpx.MockTransport(_listing),
    )
    assert model.probe().reachable
    assert asked == ["model.example.test"]


def test_https_to_localhost_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _resolving(monkeypatch, "127.0.0.1", "::1")
    cfg = _remote(url="https://localhost:8443")
    assert cfg.model_base_url() == "https://localhost:8443/v1"
    model = _model(cfg, httpx.MockTransport(_listing))
    assert model.probe().reachable
    assert asked == ["localhost"]


def test_an_ip_literal_is_never_resolved(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _resolving(monkeypatch, "8.8.8.8")
    model = _model(
        _remote(),
        httpx.MockTransport(_listing),
    )
    assert model.probe().reachable
    assert not asked


# 5. `strata.tls_ca` is what the client trusts, and nothing else.


def _certificate(folder: Path, name: str) -> tuple[Path, Path]:
    """Write a self-signed localhost certificate usable as its own CA; return it and its key."""
    certificate, key = folder / f"{name}.pem", folder / f"{name}.key"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
            "-nodes", "-keyout", str(key), "-out", str(certificate), "-days", "2",
            "-subj", f"/CN={name}", "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1",
            "-addext", "basicConstraints=critical,CA:TRUE",
            "-addext", "keyUsage=critical,keyCertSign,digitalSignature",
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )  # fmt: skip
    return certificate, key


def _https_server(certificate: Path, key: Path, connections: int) -> tuple[int, threading.Thread]:
    """Answer GET /v1/models over TLS on loopback until `connections` clients have come."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, key)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.settimeout(10)
    body = json.dumps({"data": [LISTED]}).encode()

    def serve() -> None:
        with listener:
            for _ in range(connections):
                try:
                    connection, _address = listener.accept()
                except OSError:
                    return
                with connection:
                    try:
                        with context.wrap_socket(connection, server_side=True) as tls:
                            tls.settimeout(5)
                            tls.recv(4096)
                            tls.sendall(
                                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                                b"Connection: close\r\nContent-Length: %d\r\n\r\n%s"
                                % (len(body), body)
                            )
                    except ssl.SSLError, OSError:
                        continue  # a client that refused the certificate

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return listener.getsockname()[1], thread


def test_the_ca_file_is_the_clients_tls_trust_and_a_foreign_certificate_is_refused(
    home: Path, monkeypatch: pytest.MonkeyPatch, host_program: Callable[..., Path]
) -> None:
    host_program("openssl")  # makes the certificates of the test's TLS server
    served, key = _certificate(home, "served")
    other, _other_key = _certificate(home, "other")
    _resolving(monkeypatch, "127.0.0.1")
    port, thread = _https_server(served, key, connections=2)
    url = f"https://localhost:{port}"
    seen: list[str] = []
    real = ssl.create_default_context

    def create(*, cafile: str | None = None) -> ssl.SSLContext:
        seen.append(cafile or "")
        return real(cafile=cafile)

    monkeypatch.setattr(ssl, "create_default_context", create)

    trusting = app.strata_model(_remote(url=url, tls_ca=str(served)), KEY)
    assert trusting.probe().reachable
    assert seen == [str(served)]

    foreign = app.strata_model(_remote(url=url, tls_ca=str(other)), KEY)
    refused = foreign.probe()
    assert not refused.reachable
    assert KEY not in refused.report("m")
    thread.join(timeout=15)


def test_a_client_without_a_ca_does_not_trust_a_self_signed_server(
    home: Path, monkeypatch: pytest.MonkeyPatch, host_program: Callable[..., Path]
) -> None:
    host_program("openssl")  # makes the certificate of the test's TLS server
    served, key = _certificate(home, "served")
    _resolving(monkeypatch, "127.0.0.1")
    port, thread = _https_server(served, key, connections=1)

    model = app.strata_model(_remote(url=f"https://localhost:{port}"), KEY)

    assert not model.probe().reachable
    thread.join(timeout=15)


# Test gap: the key never leaks.

SENTINEL = "sentinel-key-9f3a"


def test_the_key_never_reaches_logs_audit_or_error_text(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    caplog.set_level(logging.DEBUG)
    cfg = _remote().model_copy(update={"agent": PYTHON})
    config.save(cfg)
    make_remote_key(cfg, SENTINEL)

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"offline {request.headers['Authorization']}", request=request)

    model = replace(app.strata_model(cfg, SENTINEL), transport=httpx.MockTransport(refuse))
    status = model.probe()
    with pytest.raises(RemoteModelError) as error:
        model.chat([], [])
    texts = [status.report("m"), str(error.value), repr(model), repr(status)]
    assert not any(SENTINEL in text for text in texts)

    _fake_strata(monkeypatch, httpx.MockTransport(refuse))
    monkeypatch.setattr("sys.stdin", io.StringIO())
    assert python_main(["-p", "hello"]) == 0
    seen = capsys.readouterr()
    assert "remote model server" in seen.out
    assert SENTINEL not in seen.out + seen.err
    audit = paths.audit_file()
    assert audit.exists()
    assert SENTINEL not in audit.read_text(encoding="utf-8")
    assert SENTINEL not in " ".join(r.getMessage() for r in caplog.records)


def test_a_probe_status_cannot_carry_a_url_or_key() -> None:
    status = ModelStatus(reachable=False, latency_ms=3, issue="unreachable")
    assert "http" not in status.report("m")
