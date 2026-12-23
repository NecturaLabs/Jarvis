"""The web chat's command line: the command time, the stop that drains, the start that resumes."""

import os
import signal
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock

import pytest

from jarvis import config
from jarvis.config import Config
from jarvis.model import ModelError
from jarvis.pictures import Picture
from jarvis_host import hostprogram, services
from jarvis_host.enginelink import NAME, PROTOCOL
from jarvis_host.webchat import __main__ as entry
from jarvis_host.webchat import sandbox
from jarvis_host.webchat.attachments import UNREAD_PICTURES
from jarvis_host.webchat.auth import AuthStore, Identity
from jarvis_host.webchat.usage import Spent, UsageStore

if TYPE_CHECKING:
    from pathlib import Path

    from jarvis_host.webchat.server import Site


@pytest.mark.parametrize("seconds", ["0", "3601", "-5"])
def test_a_command_time_outside_one_second_to_an_hour_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, seconds: str
) -> None:
    argv = ["jarvis-webchat", "--local", "--state-dir", str(tmp_path), "--command-seconds", seconds]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit):
        entry.main()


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
    answers = entry.with_engine(setup, named, config.ToolsConfig())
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
    answers = entry.with_engine(sandbox.Sandbox(cast("Any", None)), named, config.ToolsConfig())
    model = cast("Any", None)

    def ask() -> str:
        return answers.reply(
            tmp_path, model, [], "When?", cancelled=lambda: False, draft=lambda _text: None,
            pictures=[Picture("A tide", "image/png", b"", 1, 1)],
        )  # fmt: skip

    for _ in range(2):
        with pytest.raises(ModelError, match="no usable engine"):
            ask()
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
    assert ask() == UNREAD_PICTURES


def test_a_start_takes_up_the_runs_the_last_stop_set_aside(tmp_path: Path) -> None:
    asked: list[Path] = []

    def resume_runs(root: Path, _history: object, _alive: object) -> int:
        asked.append(root)
        return 2

    chat = SimpleNamespace(resume_runs=resume_runs)
    site = SimpleNamespace(chat=chat, auth_store=None, root=tmp_path)
    entry.front.resume(cast("Any", site))
    assert asked == [tmp_path]


def run_admin(monkeypatch: pytest.MonkeyPatch, root: Path, *args: str) -> None:
    monkeypatch.setattr(sys, "argv", ["jarvis-webchat", "--state-dir", str(root), *args])
    previous = os.umask(0o077)
    try:
        entry.main()
    finally:
        os.umask(previous)


def test_tier_changes_require_approval_and_previous_sign_in(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = AuthStore(tmp_path / "access.sqlite3")
    run_admin(monkeypatch, tmp_path, "--allow", "1234")
    with pytest.raises(SystemExit):
        run_admin(monkeypatch, tmp_path, "--tier", "T2", "1234")
    identity = Identity("1234", "Tester", email="tester@example.com")
    assert store.grant(identity)
    run_admin(monkeypatch, tmp_path, "--tier", "T2", "1234")
    usage = UsageStore(tmp_path / "usage.sqlite3", entry.config.load().testers, store.is_owner)
    assert usage.usage(identity.profile).tier == "T2"
    capsys.readouterr()
    run_admin(monkeypatch, tmp_path, "--usage")
    assert "T2" in capsys.readouterr().out
    run_admin(monkeypatch, tmp_path, "--revoke", "1234")
    assert not store.approved(identity.profile)
    run_admin(monkeypatch, tmp_path, "--allow-google", "user@example.com")
    assert store.grant(Identity("google:1", "User", email="user@example.com"))
    run_admin(monkeypatch, tmp_path, "--tier", "T3", "user@example.com")
    assert usage.usage(store.profiles_of("user@example.com")[0]).tier == "T3"


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["--local", "--port", "0"],
        ["--local", "--owner"],
        ["--allow", "abc"],
        ["--tier", "T9", "1234"],
        ["--tier", "T1", "bad"],
        ["--google", "missing"],
        ["--local", "--origin", "http://example.com"],
        ["--local", "--origin", "https://example.com"],
        ["--local", "--workspaces", "folder"],
        ["--local", "--spotify"],
        ["--local", "--tls-key", "key"],
        ["--local", "--tls-cert", "cert", "--tls-key", "key", "--https"],
    ],
)
def test_invalid_gateway_startup_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, args: list[str]
) -> None:
    with pytest.raises(SystemExit) as caught:
        run_admin(monkeypatch, tmp_path, *args)
    assert caught.value.code == 2


def test_preview_wires_unlimited_account_and_usage_recording(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config.save(Config(webchat=config.WebchatConfig(server="python")))  # it is stood in for below
    sites: list[entry.Site] = []
    monkeypatch.setattr(entry.services, "read_key", lambda _: "test")
    monkeypatch.setattr(entry.services, "reads_pictures", lambda _: False)
    monkeypatch.setattr(entry, "start_sweeper", lambda *_: None)
    monkeypatch.setattr(entry.Speech, "warm", lambda _self: None)
    monkeypatch.setattr(entry, "drain_on_term", lambda *_: None)
    monkeypatch.setattr(entry.Server, "serve_forever", lambda server: sites.append(server.site))
    run_admin(
        monkeypatch, tmp_path, "--local", "--workspaces", str(tmp_path / "ws"), "--fuse2fs", "test"
    )
    (site,) = sites
    with closing(sqlite3.connect(site.artifact_store().file)) as db:  # nobody asked for it yet
        assert db.execute("SELECT count(*) FROM built_since").fetchone() == (1,)
    assert site.chat.sandbox is not None
    assert site.chat.on_spent is not None
    assert site.chat.on_workspace_written is not None
    site.chat.on_spent("local", Spent(prompt=12))
    site.chat.on_workspace_written("local", 21)
    used = site.usage_store().usage("local")
    assert used.tier == "T0"
    assert used.five.used == 12
    assert used.upload.used == 21


def test_reset_usage_for_an_account_or_everyone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = AuthStore(tmp_path / "access.sqlite3")
    usage = UsageStore(tmp_path / "usage.sqlite3")
    for identity in ("1234", "5678"):
        run_admin(monkeypatch, tmp_path, "--allow", identity)
        assert store.grant(Identity(identity, "Tester", email=f"{identity}@example.com"))
        usage.record(store.profiles_of(identity)[0], Spent(500))
    first, second = (store.profiles_of(identity)[0] for identity in ("1234", "5678"))
    for account in ("bad", "9999", "all"):
        with pytest.raises(SystemExit):
            run_admin(monkeypatch, tmp_path, "--reset-usage", account)
    assert usage.changes() == []
    run_admin(monkeypatch, tmp_path, "--reset-usage", "1234")
    assert usage.usage(first).week.used == 0
    assert usage.usage(second).week.used == 500
    usage.record(first, Spent(300))
    run_admin(monkeypatch, tmp_path, "--reset-all-usage")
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


def test_a_started_server_asks_for_the_speech_process(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    alone = config.WebchatConfig(server="python")  # the server that is stood in for below
    config.save(Config(webchat=alone))
    scope = _Scope(monkeypatch)
    running: list[bool] = []
    monkeypatch.setattr(entry.services, "read_key", lambda _: "test")
    monkeypatch.setattr(entry.services, "reads_pictures", lambda _: False)
    monkeypatch.setattr(entry, "start_sweeper", lambda *_: None)
    monkeypatch.setattr(entry.Speech, "warm", lambda _self: running.append(bool(scope.held)))
    monkeypatch.setattr(entry, "drain_on_term", lambda *_: None)
    monkeypatch.setattr(
        entry.Server, "serve_forever", lambda _: running.append(scope.held[0].poll() is None)
    )
    run_admin(monkeypatch, tmp_path, "--local")
    assert running == [True, True]  # before its voices are loaded, and while it serves
    assert scope.held[0].poll() == 0


@pytest.mark.parametrize("has_accounts", [True, False])
def test_the_voices_are_loaded_by_whichever_server_speaks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, has_accounts: bool
) -> None:
    """The Rust program does where it has the accounts; a preview without any speaks from Python."""
    config.save(Config())
    warmed: list[bool] = []
    _Scope(monkeypatch)
    monkeypatch.setattr(entry.services, "read_key", lambda _: "test")
    monkeypatch.setattr(entry.services, "reads_pictures", lambda _: False)
    monkeypatch.setattr(entry, "start_sweeper", lambda *_: None)
    monkeypatch.setattr(entry.Speech, "warm", lambda _self: warmed.append(True))
    monkeypatch.setattr(entry, "drain_on_term", lambda *_: None)
    monkeypatch.setattr(entry.front, "resume", lambda _site: None)
    server = MagicMock(spec=entry.front.FrontServer)
    server.__enter__.return_value = server

    def listener(_port: int, site: Site, *_: object) -> MagicMock:
        site.chat.keeper = MagicMock() if has_accounts else None
        return server

    monkeypatch.setattr(entry, "listener", listener)
    run_admin(monkeypatch, tmp_path, "--local")
    server.serve_forever.assert_called_once()
    assert warmed == ([] if has_accounts else [True])
