"""How the Python process behind `jarvis-web` starts and stops, and the account commands."""

import json
import os
import signal
import socket
import subprocess
import sys
from typing import TYPE_CHECKING, Any, cast

import pytest
from ctl_cases import NAMED, ask_program, environment
from web_accounts import Accounts, Identity, Use

from jarvis import config
from jarvis_host import hostprogram, services
from jarvis_host.enginelink import NAME, PROTOCOL
from jarvis_host.webchat import __main__ as entry
from jarvis_host.webchat import behind, sandbox
from jarvis_host.webchat.program import PROTOCOL as PROTOCOL_OF_WEB
from jarvis_host.webchat.usage import Spent

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

__all__ = ["environment"]

needs_ctl = pytest.mark.skipif(not NAMED, reason="needs the built program")


def test_the_server_starts_without_a_usable_engine(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    named = config.WebchatConfig(engine_program=str(tmp_path / "jarvis-engine"))
    setup = sandbox.Sandbox(cast("Any", None))
    answers = entry.with_engine(setup, named)
    assert answers.setup is setup
    assert not answers.usable()
    assert "Jarvis Web answers nobody: there is no program at the set path." in caplog.text
    assert str(tmp_path) not in caplog.text
    monkeypatch.setattr("jarvis_host.enginelink.problem", lambda _path: "")
    (tmp_path / "jarvis-engine").write_text("a build that fits")
    assert answers.usable()  # without a new start


def _build(path: Path, said: str, mode: int = 0o755) -> None:
    path.write_text(f"#!/bin/sh\necho {said}\n", encoding="utf-8")
    path.chmod(mode)


@pytest.mark.parametrize(
    ("said", "mode", "current", "why"),
    [
        (f"{NAME} 0.1.0 protocol 0", 0o755, True, "built from another version of Jarvis"),
        (f"{NAME} 0.1.0 protocol {PROTOCOL}", 0o644, True, "does not run"),
        (f"{NAME} 0.1.0 protocol {PROTOCOL}", 0o755, False, "built from other sources than its"),
    ],
    ids=["protocol", "runs", "sources"],
)
def test_an_engine_refused_at_the_start_answers_nobody_until_one_fits(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    said: str,
    mode: int,
    *,
    current: bool,
    why: str,
) -> None:
    program, moved_on = tmp_path / "at" / NAME, [not current]
    program.parent.mkdir()
    monkeypatch.setattr(hostprogram, "checkouts_of", lambda _path: [tmp_path])
    monkeypatch.setattr(hostprogram, "_is_current", lambda _said, _root: not moved_on[0])
    _build(program, said, mode)
    named = config.WebchatConfig(engine_program=str(program))
    answers = entry.with_engine(sandbox.Sandbox(cast("Any", None)), named)
    assert not answers.usable()
    assert not answers.usable()
    told = [r.getMessage() for r in caplog.records if "answers nobody" in r.getMessage()]
    assert len(told) == 1
    assert why in told[0]
    # Whatever mends it counts at once, also what leaves the file's text and time as they are.
    if mode == 0o644:
        program.chmod(0o755)
    elif not current:
        moved_on[0] = False
    else:
        _build(program, f"{NAME} 0.1.0 protocol {PROTOCOL}")
    assert answers.usable()


@pytest.fixture
def admin(environment: Path, host_namespace: None, tmp_path: Path) -> Callable[..., str]:
    """`jarvisctl webchat ACTION`, for the site in `tmp_path`: what it says, once it did it."""
    del host_namespace

    def run(action: str, *words: str, code: int = 0) -> str:
        done = ask_program(environment, "webchat", action, *words, f"--state-dir={tmp_path}")
        assert done.returncode == code, done.stderr
        return done.stdout

    return run


@needs_ctl
def test_tier_changes_require_approval_and_previous_sign_in(
    tmp_path: Path, admin: Callable[..., str]
) -> None:
    store = Accounts(tmp_path / "access.sqlite3")
    admin("allow", "1234")
    admin("tier", "T2", "1234", code=2)
    admin("allow", "abc", code=2)
    identity = Identity("1234", "Tester", email="tester@example.com")
    assert store.grant(identity)
    admin("tier", "T2", "1234")
    usage = Use(tmp_path / "usage.sqlite3", config.load().testers, store.is_owner)
    assert usage.usage(identity.profile).tier == "T2"
    assert "T2" in admin("usage")
    admin("revoke", "1234")
    assert not store.approved(identity.profile)
    admin("allow", "user@example.com")
    assert store.grant(Identity("google:1", "User", email="user@example.com"))
    admin("tier", "T3", "user@example.com")
    assert usage.usage(store.profiles_of("user@example.com")[0]).tier == "T3"


@needs_ctl
def test_reset_usage_for_an_account_or_everyone(tmp_path: Path, admin: Callable[..., str]) -> None:
    store = Accounts(tmp_path / "access.sqlite3")
    usage = Use(tmp_path / "usage.sqlite3")
    for identity in ("1234", "5678"):
        admin("allow", identity)
        assert store.grant(Identity(identity, "Tester", email=f"{identity}@example.com"))
        usage.record(store.profiles_of(identity)[0], Spent(500))
    first, second = (store.profiles_of(identity)[0] for identity in ("1234", "5678"))
    for account in ("bad", "9999", "all"):
        admin("reset-usage", account, code=2)
    assert usage.changes() == []
    admin("reset-usage", "1234")
    assert usage.usage(first).week.used == 0
    assert usage.usage(second).week.used == 500
    usage.record(first, Spent(300))
    admin("reset-usage", "--all")
    assert usage.usage(first).week.used == usage.usage(second).week.used == 0
    assert len(usage.changes()) == 3


class _Scope:
    """Stands in for `systemd-run --scope`: runs what the scope would, and keeps what was asked."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.asked: list[list[str]] = []
        self.held: list[subprocess.Popen[bytes]] = []
        popen = subprocess.Popen

        def start(
            argv: list[str], *, stdin: int, stdout: int, env: dict[str, str]
        ) -> subprocess.Popen[bytes]:
            self.asked.append(argv)
            command = argv[argv.index("--") + 1 :]
            held = popen(command, stdin=stdin, stdout=stdout, env=env)
            self.held.append(held)
            return held

        monkeypatch.setattr(sandbox.subprocess, "Popen", start)


def test_the_server_wants_the_speech_process_for_as_long_as_it_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scope = _Scope(monkeypatch)
    with sandbox.speech_wanted():
        (held,), (argv,) = scope.held, scope.asked
        assert f"Wants={services.SPEECH_UNIT}" in argv
        assert held.poll() is None
    assert held.poll() == 0


def test_the_server_goes_on_without_systemd(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(*_: object, **__: object) -> None:
        raise FileNotFoundError

    monkeypatch.setattr(sandbox.subprocess, "Popen", missing)
    with sandbox.speech_wanted():
        pass


@pytest.fixture
def program(monkeypatch: pytest.MonkeyPatch) -> Iterator[socket.socket]:
    """The program's end of the socket that this process gets as its standard input."""
    ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    monkeypatch.setattr(behind, "link_of_program", lambda: theirs)
    monkeypatch.setattr(behind, "choose_folders", lambda: None)
    monkeypatch.setattr(entry, "setup_logging", lambda _name: None)
    monkeypatch.setattr(entry.services, "read_key", lambda _: "test")
    monkeypatch.setattr(entry.services, "reads_pictures", lambda _: False)
    before = signal.getsignal(signal.SIGTERM)
    with ours:
        yield ours
    signal.signal(signal.SIGTERM, before)


def _starts(monkeypatch: pytest.MonkeyPatch, root: Path, *more: str) -> None:
    monkeypatch.setattr(sys, "argv", ["jarvis-webchat", f"--state-dir={root}", *more])
    previous = os.umask(0o077)
    try:
        entry.main()
    finally:
        os.umask(previous)


def test_it_says_that_it_answers_what_the_program_asks(
    program: socket.socket, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sites: list[behind.Site] = []
    serve = behind.Behind.serve_forever

    def serves(server: behind.Behind) -> None:
        sites.append(server.site)
        program.shutdown(socket.SHUT_WR)  # the program has nothing to ask, and ends
        serve(server)

    monkeypatch.setattr(behind.Behind, "serve_forever", serves)
    _Scope(monkeypatch)
    _starts(monkeypatch, tmp_path, f"--workspaces={tmp_path}/ws", "--fuse2fs=test")
    assert json.loads(program.recv(1000)) == {"protocol": PROTOCOL_OF_WEB}
    (site,) = sites
    assert site.chat.sandbox is not None


def test_it_asks_for_the_speech_process_until_the_program_ends(
    program: socket.socket, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    scope, serve = _Scope(monkeypatch), behind.Behind.serve_forever
    running: list[bool] = []

    def serves(server: behind.Behind) -> None:
        running.append(scope.held[0].poll() is None)
        program.shutdown(socket.SHUT_RDWR)
        serve(server)

    monkeypatch.setattr(behind.Behind, "serve_forever", serves)
    _starts(monkeypatch, tmp_path)
    assert running == [True]
    assert scope.held[0].poll() == 0


def test_only_the_program_starts_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(behind, "link_of_program", lambda: None)
    with pytest.raises(SystemExit) as caught:
        _starts(monkeypatch, tmp_path)
    assert caught.value.code == 2
    assert "jarvisctl webchat serve" in capsys.readouterr().err
    assert not list(tmp_path.iterdir())
