"""How the Python process behind `jarvis-web` starts and stops, and the account commands."""

import json
import os
import signal
import socket
import subprocess
import sys
import threading
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from jarvis import config, paths
from jarvis.config import Config
from jarvis_host import hostprogram, services
from jarvis_host.cli import webchat_cmd
from jarvis_host.cli.parser import build_parser
from jarvis_host.enginelink import NAME, PROTOCOL
from jarvis_host.webchat import __main__ as entry
from jarvis_host.webchat import behind, sandbox
from jarvis_host.webchat.auth import AuthStore, Identity
from jarvis_host.webchat.program import PROTOCOL as PROTOCOL_OF_WEB
from jarvis_host.webchat.usage import Spent, UsageStore

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from jarvis_host.webchat.server import Site


def test_a_stop_signal_drains_the_runs_and_then_stops_the_server() -> None:
    drained: list[float] = []
    stopped = threading.Event()
    chat = SimpleNamespace(drain=drained.append)
    site = SimpleNamespace(chat=chat)
    server = SimpleNamespace(shutdown=stopped.set)
    before = signal.getsignal(signal.SIGTERM)
    try:
        entry.drain_on_term(cast("Any", site), cast("Any", server))
        handler = signal.getsignal(signal.SIGTERM)
        assert callable(handler)
        handler(signal.SIGTERM, None)
        assert stopped.wait(5)
        assert drained == [entry.DRAIN_S]
    finally:
        signal.signal(signal.SIGTERM, before)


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


def run_admin(root: Path, action: str, *words: str) -> int:
    """Run `jarvisctl webchat ACTION`, as Python does it without the program behind `jarvisctl`."""
    options = build_parser().parse_args(["webchat", action, *words, f"--state-dir={root}"])
    previous = os.umask(0o077)
    try:
        return webchat_cmd.cmd_webchat(options)
    finally:
        os.umask(previous)


def test_tier_changes_require_approval_and_previous_sign_in(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = AuthStore(tmp_path / "access.sqlite3")
    run_admin(tmp_path, "allow", "1234")
    assert run_admin(tmp_path, "tier", "T2", "1234") == 2
    assert run_admin(tmp_path, "allow", "abc") == 2
    identity = Identity("1234", "Tester", email="tester@example.com")
    assert store.grant(identity)
    run_admin(tmp_path, "tier", "T2", "1234")
    usage = UsageStore(tmp_path / "usage.sqlite3", config.load().testers, store.is_owner)
    assert usage.usage(identity.profile).tier == "T2"
    capsys.readouterr()
    run_admin(tmp_path, "usage")
    assert "T2" in capsys.readouterr().out
    run_admin(tmp_path, "revoke", "1234")
    assert not store.approved(identity.profile)
    run_admin(tmp_path, "allow", "user@example.com")
    assert store.grant(Identity("google:1", "User", email="user@example.com"))
    run_admin(tmp_path, "tier", "T3", "user@example.com")
    assert usage.usage(store.profiles_of("user@example.com")[0]).tier == "T3"


def test_reset_usage_for_an_account_or_everyone(tmp_path: Path) -> None:
    store = AuthStore(tmp_path / "access.sqlite3")
    usage = UsageStore(tmp_path / "usage.sqlite3")
    for identity in ("1234", "5678"):
        run_admin(tmp_path, "allow", identity)
        assert store.grant(Identity(identity, "Tester", email=f"{identity}@example.com"))
        usage.record(store.profiles_of(identity)[0], Spent(500))
    first, second = (store.profiles_of(identity)[0] for identity in ("1234", "5678"))
    for account in ("bad", "9999", "all"):
        assert run_admin(tmp_path, "reset-usage", account) == 2
    assert usage.changes() == []
    run_admin(tmp_path, "reset-usage", "1234")
    assert usage.usage(first).week.used == 0
    assert usage.usage(second).week.used == 500
    usage.record(first, Spent(300))
    run_admin(tmp_path, "reset-usage", "--all")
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
    monkeypatch.setattr(entry, "drain_on_term", lambda *_: None)
    monkeypatch.setattr(entry.services, "read_key", lambda _: "test")
    monkeypatch.setattr(entry.services, "reads_pictures", lambda _: False)
    with ours:
        yield ours


def _starts(monkeypatch: pytest.MonkeyPatch, root: Path, *more: str) -> None:
    monkeypatch.setattr(sys, "argv", ["jarvis-webchat", f"--state-dir={root}", *more])
    previous = os.umask(0o077)
    try:
        entry.main()
    finally:
        os.umask(previous)


def test_it_says_that_it_answers_and_counts_what_requests_use(
    program: socket.socket, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sites: list[Site] = []
    monkeypatch.setattr(behind.Behind, "relay", lambda server, _link: sites.append(server.site))
    _Scope(monkeypatch)
    _starts(monkeypatch, tmp_path, "--local", f"--workspaces={tmp_path}/ws", "--fuse2fs=test")
    assert json.loads(program.recv(1000)) == {"protocol": PROTOCOL_OF_WEB}
    (site,) = sites
    assert site.chat.sandbox is not None
    assert site.chat.on_spent is not None
    assert site.chat.on_workspace_written is not None
    site.chat.on_spent("local", Spent(prompt=12))
    site.chat.on_workspace_written("local", 21)
    used = site.usage_store().usage("local")
    assert used.tier == "T0"
    assert used.five.used == 12
    assert used.upload.used == 21


def test_it_asks_for_the_speech_process_until_the_program_ends(
    program: socket.socket, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    scope, relay = _Scope(monkeypatch), behind.Behind.relay
    running: list[bool] = []

    def relays(server: behind.Behind, link: socket.socket) -> None:
        running.append(scope.held[0].poll() is None)
        program.shutdown(socket.SHUT_RDWR)
        relay(server, link)

    monkeypatch.setattr(behind.Behind, "relay", relays)
    _starts(monkeypatch, tmp_path, "--local")
    assert running == [True]
    assert scope.held[0].poll() == 0


def test_only_the_program_starts_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(behind, "link_of_program", lambda: None)
    with pytest.raises(SystemExit) as caught:
        _starts(monkeypatch, tmp_path, "--local")
    assert caught.value.code == 2
    assert "jarvisctl webchat serve" in capsys.readouterr().err
    assert not list(tmp_path.iterdir())


SERVES = """#!/bin/sh
[ "$1" = --version ] && echo jarvis-web 0 protocol {protocol} && exit
trap 'echo stopped; exit 3' TERM
echo "$MALLOC_MMAP_THRESHOLD_ $*"
[ -n "$ENDS" ] && exit "$ENDS"
kill -TERM $PPID
while :; do sleep 0.05; done
"""


def test_the_command_serves_with_the_program_and_passes_a_stop_on(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    web = tmp_path / "jarvis-web"
    web.write_text(SERVES.format(protocol=PROTOCOL_OF_WEB), encoding="utf-8")
    web.chmod(0o755)
    config.save(Config(webchat=config.WebchatConfig(program=str(web))))
    words = ["webchat", "serve", f"--state-dir={tmp_path}/a b", "--local", "--port=9"]
    options = build_parser().parse_args(words)
    before = {of: signal.getsignal(of) for of in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)}
    try:
        assert webchat_cmd.cmd_webchat(options) == 3
        monkeypatch.setenv("ENDS", "2")
        assert webchat_cmd.cmd_webchat(options) == 2
    finally:
        for of, handler in before.items():
            signal.signal(of, handler)
    said = capfd.readouterr().out.splitlines()
    start = f"1048576 serve {sys.executable} --state-dir={tmp_path}/a b"
    assert said[0].startswith(f"{start} --port=9 ")
    assert said[0].endswith(" --local")
    assert (said[1], said[2]) == ("stopped", said[0])


@pytest.mark.parametrize("wrong", ["missing", "old", "settings"])
def test_nothing_serves_without_a_usable_program_and_the_repair_is_said(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], wrong: str
) -> None:
    web = tmp_path / "jarvis-web"
    if wrong == "old":
        web.write_text("#!/bin/sh\necho jarvis-web 0 protocol 1\n", encoding="utf-8")
        web.chmod(0o755)
    config.save(Config(webchat=config.WebchatConfig(program=str(web))))
    if wrong == "settings":
        paths.config_file().write_text("[webchat]\nprogram = 3\n", encoding="utf-8")
    code = run_admin(tmp_path / "site", "serve", "--local")
    said = capsys.readouterr()
    assert (code, said.out) == (2 if wrong == "settings" else 127, "")
    assert said.err.startswith("jarvisctl webchat: error: ")
    if wrong != "settings":
        assert str(web) in said.err
        assert "jarvisctl update --apply" in said.err
    assert not (tmp_path / "site").exists()
