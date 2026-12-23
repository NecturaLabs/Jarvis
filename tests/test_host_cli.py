"""`jarvisctl` commands that move, serve or watch the host: paths, the web chat and its load bar."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from jarvis_host import paths as host
from jarvis_host.cli import lifecycle
from jarvis_host.cli import main as host_main
from jarvis_host.webchat import __main__ as web_main


def test_migration_previews_then_copies_only_host_state() -> None:
    old = host.legacy_state_dir()
    old.mkdir(parents=True, exist_ok=True)
    target = host.host_state_dir()
    (old / "audit.jsonl").write_text("record")
    (old / "tester-auth.json").write_text("private")
    (old / "link").symlink_to(old / "audit.jsonl")
    preview = host.migrate_paths(dry_run=True)
    assert preview.copied == ("state/audit.jsonl",)
    assert not target.exists()
    assert host.migrate_paths().copied == preview.copied
    assert {p.name for p in target.iterdir()} == {"audit.jsonl"}
    assert target.stat().st_mode & 0o777 == 0o700
    assert (target / "audit.jsonl").read_text() == "record"
    (target / "audit.jsonl").write_text("new")
    assert not host.migrate_paths().copied
    assert (target / "audit.jsonl").read_text() == "new"
    assert (old / "audit.jsonl").read_text() == "record"


def test_host_migration_cli_reports_config_and_cache(capsys: pytest.CaptureFixture[str]) -> None:
    for folder in (host.legacy_config_dir(), host.legacy_cache_dir()):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "sample").write_text("source", encoding="utf-8")
    assert host_main(["--agent", "migrate-paths", "--dry-run"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["dry_run"] is True
    assert preview["copied"] == ["config/sample", "cache/sample"]
    assert not (host.host_cache_dir() / "sample").exists()
    assert host_main(["--agent", "migrate-paths"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["copied"] == preview["copied"]
    for key in ("host_config_dir", "host_cache_dir"):
        path = Path(result[key])
        assert path == (
            host.host_config_dir() if key == "host_config_dir" else host.host_cache_dir()
        )
        assert (path / "sample").read_text(encoding="utf-8") == "source"


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (
            ["allow", "user@example.com", "--owner"],
            ["--allow-google", "user@example.com", "--owner"],
        ),
        (["allow", "123"], ["--allow", "123"]),
        (["revoke", "123"], ["--revoke", "123"]),
        (["revoke", "user@example.com"], ["--revoke-google", "user@example.com"]),
        (["tier", "T2", "123"], ["--tier", "T2", "123"]),
        (["usage"], ["--usage"]),
        (["reset-usage", "123"], ["--reset-usage", "123"]),
        (["reset-usage", "--all"], ["--reset-all-usage"]),
        (
            ["serve", "--local", "--port", "9050"],
            ["--port", "9050", "--slots", "1", "--command-seconds", "300", "--local"],
        ),
    ],
)
def test_webchat_subcommands_keep_the_state_directory(
    argv: list[str], expected: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[str] = []
    previous = sys.argv
    monkeypatch.setattr(web_main, "main", lambda: captured.extend(sys.argv[1:]))
    directory = ["--state-dir", str(tmp_path)]
    assert host_main(["webchat", *argv, *directory]) == 0
    assert captured == directory + expected
    assert sys.argv is previous


def test_host_load_bar_releases_journal_and_log_readers(monkeypatch: pytest.MonkeyPatch) -> None:
    readers = [Mock(), Mock()]
    for reader in readers:
        reader.stdout = io.StringIO("loading\n")
        reader.poll.return_value = 0
    readers[1].wait.side_effect = [subprocess.TimeoutExpired("tail", 2), 0]
    launch = Mock(side_effect=readers)
    monkeypatch.setattr(subprocess, "Popen", launch)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    with lifecycle.load_bar(lifecycle.modes.current()):
        assert [call.args[0][0] for call in launch.call_args_list] == ["journalctl", "tail"]
    for reader in readers:
        assert reader.stdout.closed
        reader.terminate.assert_called_once()
    readers[0].kill.assert_not_called()
    readers[1].kill.assert_called_once()
