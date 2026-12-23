"""The edges of `jarvisctl update` and its rollback, against a scripted host.

A real Git repository pair made in `tmp_path` stands for the release remote and the checkout. A
fake `systemctl` keeps each unit's state, a fake `uv` and a fake updated Jarvis (the `health` and
`ready` checks) answer from a script, and nothing reaches the real services or the network.
"""

import json
import os
import subprocess
from typing import TYPE_CHECKING

import pytest

from jarvis import config, paths
from jarvis_host import cli, services, update

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

VOICE = services.JARVIS_UNIT
STRATA = services.STRATA_UNIT
START_ALONE = f"start {VOICE} --job-mode=ignore-requirements"  # without the model, which was off


def _git(folder: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(folder), *args], check=True, capture_output=True, text=True, timeout=10
    )
    return done.stdout.strip()


def _commit(folder: Path, value: str) -> str:
    (folder / "marker").write_text(value, encoding="utf-8")
    _git(folder, "add", "marker")
    _git(
        folder,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.com",
        "commit",
        "-m",
        value,
    )
    return _git(folder, "rev-parse", "HEAD")


class Host:
    """A fake user-service environment: `systemctl`, `uv` and the updated Jarvis's checks.

    Each program the update starts (but Git) lands in `log` as one line: `systemctl stop x`,
    `uv sync`, `worker health`. A rule from `fail` makes the matching run exit 1; a unit whose
    start fails is `failed`, as it would be after a crash.
    """

    def __init__(self, local: Path) -> None:
        super().__init__()
        self.local = local
        self.units = {VOICE: "inactive", STRATA: "inactive"}
        self.log: list[str] = []
        self.rules: list[tuple[str, int]] = []  # (the line to fail, how many runs it fails)
        self.at_worker: dict[str, Callable[[], None]] = {}
        self.at_sync_files: list[str] = []

    def fail(self, line: str, times: int = 1) -> None:
        """Make the next `times` runs of the program whose log line is `line` exit 1."""
        self.rules.append((line, times))

    def __call__(
        self, args: tuple[str, ...], *, cwd: Path, timeout: float, show: bool = False
    ) -> update.Finished:
        if args[0] == "git":
            env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
            return cli.launch_for_update(args, cwd=cwd, timeout=timeout, env=env, show=show)
        if args[0] == "systemctl" and args[2] == "show":
            if "ActiveEnterTimestamp" in args:
                return subprocess.CompletedProcess(args, 0, "Thu 2099-01-01 00:00:01.0 UTC\n", "")
            return subprocess.CompletedProcess(args, 0, self.units[args[-1]] + "\n", "")
        line = self._line(args)
        self.log.append(line)
        if line == "uv sync":
            self.at_sync_files.append((self.local / "marker").read_text(encoding="utf-8"))
        if line.startswith("worker "):
            self.at_worker.get(line.split()[1], lambda: None)()
        for index, (rule, times) in enumerate(self.rules):
            if rule == line and times:
                self.rules[index] = (rule, times - 1)
                if args[0] == "systemctl" and args[2] in {"start", "restart"}:
                    self.units[args[3]] = "failed"
                return subprocess.CompletedProcess(args, 1, "", f"{line} failed\n")
        if args[0] == "systemctl":
            self._systemctl(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    @staticmethod
    def _line(args: tuple[str, ...]) -> str:
        if args[0] == "systemctl":
            return " ".join(args[2:])
        if args[1:3] == ("sync", "--locked"):
            return "uv sync"
        return "worker " + " ".join(args[3:])  # the updated Jarvis: its phase, then its options

    def _systemctl(self, args: tuple[str, ...]) -> None:
        verb, unit = args[2], args[3] if args[3:] else ""
        match verb:
            case "start" | "restart":
                self.units[unit] = "active"
            case "stop" if self.units[unit] == "active":
                self.units[unit] = "inactive"
            case "reset-failed":
                self.units[unit] = "inactive"
            case _:
                pass


@pytest.fixture
def remote_and_local(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git: Path
) -> tuple[Path, Path, str]:
    """A release remote and a clone of it, one commit in; the clone is the installed checkout."""
    del git  # a real Git, so the update's fetch, merge and reset run for real
    remote = tmp_path / "remote"
    remote.mkdir()
    _git(remote, "init", "--initial-branch=dev")
    previous = _commit(remote, "before")
    local = tmp_path / "checkout"
    _git(tmp_path, "clone", str(remote), str(local))
    venv = local / ".venv" / "bin"
    venv.mkdir(parents=True)
    (local / ".git" / "info" / "exclude").write_text(".venv/\n", encoding="utf-8")
    monkeypatch.setattr(update.sys, "prefix", str(venv.parent))
    config.save(config.Config())
    return remote, local, previous


@pytest.fixture
def host(remote_and_local: tuple[Path, Path, str], monkeypatch: pytest.MonkeyPatch) -> Host:
    """The fake host, wired in place of the programs `jarvisctl update` starts."""
    _remote, local, _previous = remote_and_local
    fake = Host(local)

    def which(command: str) -> str:
        return f"/usr/bin/{command}"

    monkeypatch.setattr(update, "_run", fake)
    monkeypatch.setattr(update.shutil, "which", which)
    return fake


def _results() -> list[str]:
    path = paths.audit_file()
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    return [row["result"] for row in rows if row["event"] == "update"]


def _audit_error() -> str:
    """The `error` the last `update` row of the audit log carries."""
    path = paths.audit_file()
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    return str([row for row in rows if row["event"] == "update"][-1].get("error", ""))


def _running(host: Host, *units: str) -> None:
    for unit in units:
        host.units[unit] = "active"


def _update_fails(capsys: pytest.CaptureFixture[str], *, rolled_back: bool = True) -> str:
    """Run `jarvisctl update --apply`, expect it to fail, and return what it said on stderr."""
    assert cli.main(["update", "--apply"]) == 1
    said = capsys.readouterr().err
    assert ("restored" in said) is rolled_back
    return said


# A checkout that is not clean or not a forward move is refused before anything is touched.


@pytest.mark.parametrize("dirty", ["edited", "staged", "untracked"])
def test_a_dirty_checkout_is_refused_with_its_edits_and_the_services_untouched(
    remote_and_local: tuple[Path, Path, str],
    host: Host,
    capsys: pytest.CaptureFixture[str],
    dirty: str,
) -> None:
    remote, local, previous = remote_and_local
    _commit(remote, "new release")
    _running(host, VOICE, STRATA)
    match dirty:
        case "edited":
            (local / "marker").write_text("mine", encoding="utf-8")
        case "staged":
            (local / "marker").write_text("mine", encoding="utf-8")
            _git(local, "add", "marker")
        case _:
            (local / "notes").write_text("mine", encoding="utf-8")

    assert cli.main(["update", "--apply"]) == 1

    assert "checkout is dirty" in capsys.readouterr().err
    assert _git(local, "rev-parse", "HEAD") == previous
    assert (local / ("notes" if dirty == "untracked" else "marker")).read_text("utf-8") == "mine"
    assert host.log == []
    assert host.units == {VOICE: "active", STRATA: "active"}
    assert _results() == ["refused"]


@pytest.mark.parametrize("shape", ["diverged", "ahead"])
def test_a_checkout_that_is_not_behind_the_remote_is_refused_with_its_commits_kept(
    remote_and_local: tuple[Path, Path, str],
    host: Host,
    capsys: pytest.CaptureFixture[str],
    shape: str,
) -> None:
    remote, local, previous = remote_and_local
    if shape == "diverged":
        _commit(remote, "upstream")
    mine = _commit(local, "local commit")
    _running(host, VOICE, STRATA)

    assert cli.main(["update", "--apply"]) == 1

    assert "ahead of or diverged from the remote" in capsys.readouterr().err
    assert _git(local, "rev-parse", "HEAD") == mine
    assert _git(local, "rev-parse", "HEAD~1") == previous
    assert host.log == []
    assert host.units == {VOICE: "active", STRATA: "active"}
    assert _results() == ["refused"]


def test_a_checkout_that_turns_dirty_while_fetching_is_refused_before_anything_stops(
    remote_and_local: tuple[Path, Path, str],
    host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    remote, local, previous = remote_and_local
    _commit(remote, "new release")
    _running(host, VOICE)
    fetch = update.Checkout.fetch

    def edit_while_fetching(self: update.Checkout) -> str:
        target = fetch(self)
        (local / "marker").write_text("edited meanwhile", encoding="utf-8")
        return target

    monkeypatch.setattr(update.Checkout, "fetch", edit_while_fetching)

    assert cli.main(["update", "--apply"]) == 1

    assert "checkout is dirty" in capsys.readouterr().err
    assert _git(local, "rev-parse", "HEAD") == previous
    assert (local / "marker").read_text(encoding="utf-8") == "edited meanwhile"
    assert host.log == []
    assert host.units[VOICE] == "active"


# A service that is in the middle of something holds the update off before it touches anything.


@pytest.mark.parametrize("settling", [VOICE, STRATA])
def test_a_service_that_is_still_starting_holds_the_update_off(
    remote_and_local: tuple[Path, Path, str],
    host: Host,
    capsys: pytest.CaptureFixture[str],
    settling: str,
) -> None:
    remote, local, previous = remote_and_local
    _commit(remote, "new release")
    _running(host, VOICE, STRATA)
    host.units[settling] = "activating"

    assert cli.main(["update", "--apply"]) == 1

    assert "could not establish whether" in capsys.readouterr().err
    assert _git(local, "rev-parse", "HEAD") == previous
    assert host.log == []
    assert _results() == ["refused"]


# A failed step puts the old code, environment, generated files and services back.


def test_a_failed_sync_restores_the_old_code_then_syncs_it_and_starts_the_voice_service_again(
    remote_and_local: tuple[Path, Path, str], host: Host, capsys: pytest.CaptureFixture[str]
) -> None:
    remote, local, previous = remote_and_local
    _commit(remote, "new release")
    _running(host, VOICE, STRATA)
    host.fail("uv sync")

    said = _update_fails(capsys)

    assert f"restored {previous[:12]}" in said
    assert _git(local, "rev-parse", "HEAD") == previous
    assert (local / "marker").read_text(encoding="utf-8") == "before"
    assert host.at_sync_files == ["new release", "before"]  # the second sync is of the old code
    assert host.log == [
        f"stop {VOICE}",
        "uv sync",
        "uv sync",
        f"start {VOICE}",
        "worker ready strata voice",
    ]
    assert host.units == {VOICE: "active", STRATA: "active"}
    assert _results() == ["rolled back"]


def test_a_failed_health_check_restores_the_old_code_and_leaves_the_config_alone(
    remote_and_local: tuple[Path, Path, str], host: Host, capsys: pytest.CaptureFixture[str]
) -> None:
    remote, local, previous = remote_and_local
    _commit(remote, "new release")
    _running(host, VOICE)
    owner_config = paths.config_file().read_bytes()
    model = paths.config_dir() / "model.gguf"
    model.write_bytes(b"weights")
    host.fail("worker health")

    _update_fails(capsys)

    assert _git(local, "rev-parse", "HEAD") == previous
    assert host.at_sync_files == ["new release", "before"]
    assert host.log == [
        f"stop {VOICE}",
        "uv sync",
        "worker health",
        "uv sync",
        START_ALONE,
        "worker ready voice",
    ]
    assert host.units[VOICE] == "active"
    assert paths.config_file().read_bytes() == owner_config
    assert model.read_bytes() == b"weights"
    assert _results() == ["rolled back"]


def test_a_failed_start_resets_the_failed_unit_restores_the_code_and_starts_it_again(
    remote_and_local: tuple[Path, Path, str], host: Host, capsys: pytest.CaptureFixture[str]
) -> None:
    remote, local, previous = remote_and_local
    _commit(remote, "new release")
    _running(host, VOICE)
    host.fail(START_ALONE)

    _update_fails(capsys)

    assert _git(local, "rev-parse", "HEAD") == previous
    assert host.at_sync_files == ["new release", "before"]
    assert host.log == [
        f"stop {VOICE}",
        "uv sync",
        "worker health",
        START_ALONE,
        f"stop {VOICE}",
        "uv sync",
        f"reset-failed {VOICE}",
        START_ALONE,
        "worker ready voice",
    ]
    assert host.units[VOICE] == "active"
    assert _results() == ["rolled back"]


def test_a_failed_strata_restart_restores_the_old_files_and_restarts_strata_on_them(
    remote_and_local: tuple[Path, Path, str], host: Host, capsys: pytest.CaptureFixture[str]
) -> None:
    remote, local, previous = remote_and_local
    _commit(remote, "new release")
    _running(host, STRATA)
    host.fail(f"restart {STRATA}")
    profile = services.strata_profile_file()

    def new_version_writes() -> None:
        profile.write_text("new profile", encoding="utf-8")

    host.at_worker["health"] = new_version_writes
    profile.write_text("old profile", encoding="utf-8")

    _update_fails(capsys)

    assert _git(local, "rev-parse", "HEAD") == previous
    assert profile.read_text(encoding="utf-8") == "old profile"
    assert host.log == [
        "uv sync",
        "worker health",
        "daemon-reload",
        f"restart {STRATA}",  # fails: the model server is `failed`
        "uv sync",
        f"reset-failed {STRATA}",
        f"restart {STRATA}",  # on the old profile
        "worker ready strata",
    ]
    assert host.units[STRATA] == "active"
    assert _results() == ["rolled back"]


def test_a_failed_ready_check_puts_back_every_generated_file_and_the_services_that_ran(
    remote_and_local: tuple[Path, Path, str], host: Host, capsys: pytest.CaptureFixture[str]
) -> None:
    remote, local, previous = remote_and_local
    _commit(remote, "new release")
    _running(host, VOICE, STRATA)
    unit_dir = services.unit_dir()
    unit_dir.mkdir(parents=True)
    profile = services.strata_profile_file()
    strata_unit = unit_dir / STRATA
    voice_unit = unit_dir / VOICE  # absent before the update, written by the new version
    profile.write_text("old profile", encoding="utf-8")
    strata_unit.write_bytes(b"old strata unit")

    def new_version_writes() -> None:
        profile.write_text("new profile", encoding="utf-8")
        strata_unit.write_bytes(b"new strata unit")
        voice_unit.write_bytes(b"new voice unit")

    host.at_worker["health"] = new_version_writes
    host.fail("worker ready strata voice")

    _update_fails(capsys)

    assert _git(local, "rev-parse", "HEAD") == previous
    assert profile.read_text(encoding="utf-8") == "old profile"
    assert strata_unit.read_bytes() == b"old strata unit"
    assert not voice_unit.exists()
    assert host.log == [
        f"stop {VOICE}",
        "uv sync",
        "worker health",
        "daemon-reload",
        f"restart {STRATA}",
        f"start {VOICE}",
        "worker ready strata voice",  # fails
        f"stop {VOICE}",
        "uv sync",
        "daemon-reload",  # the old unit files are read again
        f"restart {STRATA}",
        f"start {VOICE}",
        "worker ready strata voice",
    ]
    assert host.units == {VOICE: "active", STRATA: "active"}
    assert host.at_sync_files == ["new release", "before"]
    assert _results() == ["rolled back"]


def test_a_model_server_that_starts_again_by_itself_does_not_keep_the_voice_service_down(
    remote_and_local: tuple[Path, Path, str],
    host: Host,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """systemd starts a server that crashed again, and is at it when the update goes back."""
    remote, _local, _previous = remote_and_local
    _commit(remote, "new release")
    _running(host, VOICE, STRATA)
    host.at_worker["health"] = lambda: host.units.update({STRATA: "activating"})
    host.fail("worker health")

    _update_fails(capsys)

    assert host.units == {VOICE: "active", STRATA: "active"}


def test_a_voice_service_that_was_off_stays_off_and_a_strata_that_was_off_stays_off(
    remote_and_local: tuple[Path, Path, str], host: Host, capsys: pytest.CaptureFixture[str]
) -> None:
    remote, local, previous = remote_and_local
    _commit(remote, "new release")
    host.fail("worker health")

    _update_fails(capsys)

    assert _git(local, "rev-parse", "HEAD") == previous
    assert host.log == ["uv sync", "worker health", "uv sync"]
    assert host.units == {VOICE: "inactive", STRATA: "inactive"}


# A rollback that cannot finish says so and still leaves the checkout on the old commit.


def test_a_rollback_whose_services_will_not_start_says_so_with_the_checkout_already_restored(
    remote_and_local: tuple[Path, Path, str], host: Host, capsys: pytest.CaptureFixture[str]
) -> None:
    remote, local, previous = remote_and_local
    _commit(remote, "new release")
    _running(host, VOICE)
    host.fail(START_ALONE, times=2)

    said = _update_fails(capsys, rolled_back=False)

    assert "rollback failed" in said
    assert f"previous commit was {previous}" in said
    assert _git(local, "rev-parse", "HEAD") == previous
    assert host.at_sync_files == ["new release", "before"]
    assert _results() == ["rollback failed"]


def test_a_rollback_whose_sync_fails_says_so_keeps_the_old_commit_and_still_starts_the_services(
    remote_and_local: tuple[Path, Path, str], host: Host, capsys: pytest.CaptureFixture[str]
) -> None:
    remote, local, previous = remote_and_local
    _commit(remote, "new release")
    _running(host, VOICE, STRATA)
    host.fail("uv sync", times=2)

    said = _update_fails(capsys, rolled_back=False)

    assert f"previous commit was {previous}" in said
    assert "uv sync --locked failed" in said
    assert _git(local, "rev-parse", "HEAD") == previous
    assert host.log == [
        f"stop {VOICE}",
        "uv sync",
        "uv sync",  # fails: the old environment is not known to work
        f"start {VOICE}",  # the service the owner had running gets its attempt all the same
        "worker ready strata voice",
    ]
    assert host.units == {VOICE: "active", STRATA: "active"}
    assert _results() == ["rollback failed"]
    assert "uv sync --locked failed" in _audit_error()


def test_a_rollback_that_fails_to_sync_and_to_start_reports_both_failures(
    remote_and_local: tuple[Path, Path, str], host: Host, capsys: pytest.CaptureFixture[str]
) -> None:
    remote, local, previous = remote_and_local
    _commit(remote, "new release")
    _running(host, VOICE)
    host.fail("uv sync", times=2)
    host.fail(START_ALONE)

    said = _update_fails(capsys, rolled_back=False)

    assert "uv sync --locked failed" in said
    assert "systemd could not start" in said
    assert f"previous commit was {previous}" in said
    assert _git(local, "rev-parse", "HEAD") == previous
    assert _results() == ["rollback failed"]
    error = _audit_error()
    assert "uv sync --locked failed" in error
    assert "systemd could not start" in error


pytestmark = pytest.mark.usefixtures("host_namespace")
