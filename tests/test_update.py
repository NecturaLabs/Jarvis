"""Exercise Git transactions using a local fixture remote and fake services."""

import json
import subprocess
import sys
from typing import TYPE_CHECKING, Any, cast

import pytest
from strata_fixture import engine_run_config

from jarvis import config, paths
from jarvis.audit import AuditLog
from jarvis_host import cli, hostprogram, installed, modes, ramguard, services, update
from jarvis_host.cli import doctor as cli_doctor
from jarvis_host.cli import entry as cli_entry

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path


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


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git: Path) -> tuple[Path, Path, str]:
    # A real git: the update under test fetches and resets a real clone.
    del git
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


class _Cargo:
    """Cargo as the update starts it: how it was called, and what it does."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[str, ...]] = []
        self.code = 0
        self.builds = True
        self.worker_fails = False
        self.error: BaseException | None = None

    def build(self, args: tuple[str, ...], root: Path) -> update.Finished:
        self.calls.append(args)
        if self.error is not None:
            raise self.error
        if self.builds:
            manifest = root.joinpath(args[args.index("--manifest-path") + 1])
            folder = manifest.parent.name
            made = hostprogram.HOST if folder == "host-rs" else hostprogram.ENGINE
            sources = hostprogram.digest(root, made.sources)
            for name in made.names:
                path = root / made.built / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(
                    f"#!/bin/sh\necho {name} 0 protocol 1 sources {sources}\n", encoding="utf-8"
                )
                path.chmod(0o755)
        return subprocess.CompletedProcess(args, self.code, "", "error: it does not compile\n")


@pytest.fixture
def cargo() -> _Cargo:
    return _Cargo()


@pytest.fixture
def called(monkeypatch: pytest.MonkeyPatch, cargo: _Cargo) -> list[tuple[str, ...]]:
    calls: list[tuple[str, ...]] = []
    original = update._run  # keep real Git within the fixture

    def fake(
        args: tuple[str, ...], *, cwd: Path, timeout: float, show: bool = False
    ) -> update.Finished:
        if args[0] == "git":
            return original(args, cwd=cwd, timeout=timeout, show=show)
        if "programs" in args and not cargo.worker_fails:  # which runs in the updated Jarvis
            launch = cast("Any", None)  # `fake` stands before it
            audit = AuditLog(paths.audit_file())
            update.build_host_programs(cwd, launch, audit, quiet="--quiet" in args)
            return subprocess.CompletedProcess(args, 0, "", "")
        if "programs" in args:
            return subprocess.CompletedProcess(args, 1, "", "")
        if "build" in args:
            return cargo.build(args, cwd)
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(update, "_run", fake)

    def which(command: str) -> str:
        return f"/usr/bin/{command}"

    def inactive(_folder: Path, _unit: str) -> str:
        return "inactive"

    monkeypatch.setattr(update.shutil, "which", which)
    monkeypatch.setattr(update, "_unit_state", inactive)
    return calls


def _results() -> list[str]:
    return [
        json.loads(line)["result"]
        for line in paths.audit_file().read_text(encoding="utf-8").splitlines()
    ]


def test_preview_then_apply(
    checkout: tuple[Path, Path, str],
    called: list[tuple[str, ...]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    remote, local, previous = checkout
    target = _commit(remote, "new release")
    assert cli.main(["update"]) == 0
    assert "new release" in capsys.readouterr().out
    assert _git(local, "rev-parse", "HEAD") == previous
    assert not called

    assert cli.main(["update", "--apply"]) == 0
    assert _git(local, "rev-parse", "HEAD") == target
    assert any(args[1:3] == ("sync", "--locked") for args in called)
    assert _results() == ["available", "applied"]


def _release(folder: Path, version: str) -> None:
    (folder / "pyproject.toml").write_text(
        f'[project]\nname = "jarvis"\nversion = "{version}"\n', encoding="utf-8"
    )
    _git(folder, "add", "pyproject.toml")
    _commit(folder, f"release {version}")


def test_the_preview_says_which_version_an_update_brings(
    checkout: tuple[Path, Path, str],
    called: list[tuple[str, ...]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    remote, local, _previous = checkout
    _release(remote, "0.1.0")
    _git(local, "pull", "--ff-only")
    _release(remote, "0.2.0")

    assert cli.main(["update"]) == 0

    assert "jarvis: version 0.1.0 → 0.2.0" in capsys.readouterr().out
    assert not called


def test_the_preview_says_when_the_version_stays_the_same(
    checkout: tuple[Path, Path, str],
    called: list[tuple[str, ...]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    remote, local, _previous = checkout
    _release(remote, "0.1.0")
    _git(local, "pull", "--ff-only")
    _commit(remote, "a change that is no release")

    assert cli.main(["update"]) == 0

    assert "jarvis: version 0.1.0 (unchanged)" in capsys.readouterr().out
    assert not called


def test_the_preview_names_no_version_when_either_side_has_none(
    checkout: tuple[Path, Path, str],
    called: list[tuple[str, ...]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    remote, _local, _previous = checkout
    _commit(remote, "new release")

    assert cli.main(["update"]) == 0

    assert "version" not in capsys.readouterr().out
    assert not called


@pytest.mark.parametrize("reason", ["dirty", "branch", "diverged", "ahead"])
def test_refuses_unsafe_checkout(
    checkout: tuple[Path, Path, str], called: list[tuple[str, ...]], reason: str
) -> None:
    remote, local, _previous = checkout
    if reason != "ahead":
        _commit(remote, "new upstream")
    match reason:
        case "dirty":
            (local / "new file").touch()
        case "branch":
            _git(local, "switch", "-c", "other")
        case _:
            _commit(local, "local commit")
    before = _git(local, "rev-parse", "HEAD")

    assert cli.main(["update", "--apply"]) != 0

    assert _git(local, "rev-parse", "HEAD") == before
    assert not called
    assert _results() == ["refused"]


def test_request_in_flight_defers_apply(
    checkout: tuple[Path, Path, str], called: list[tuple[str, ...]]
) -> None:
    remote, local, previous = checkout
    _commit(remote, "new upstream")
    with modes.Answering():
        assert cli.main(["update", "--apply"]) == 75
    assert _git(local, "rev-parse", "HEAD") == previous
    assert not called
    assert _results() == ["busy"]


def test_spoken_request_holds_off_update_through_playback(
    checkout: tuple[Path, Path, str],
    called: list[tuple[str, ...]],
) -> None:
    remote, local, previous = checkout
    _commit(remote, "new upstream")
    with modes.voice_request() as admitted:
        assert admitted
        assert cli.main(["update", "--apply"]) == 75
    assert _git(local, "rev-parse", "HEAD") == previous
    assert not called


@pytest.mark.parametrize("failed_phase", ["sync", "health", "start"])
def test_failure_restores_checkout_and_locked_environment(
    checkout: tuple[Path, Path, str],
    called: list[tuple[str, ...]],
    monkeypatch: pytest.MonkeyPatch,
    failed_phase: str,
) -> None:
    remote, local, previous = checkout
    _commit(remote, "new upstream")
    original = update._run  # extends the fixture stub
    attempted = False

    def fail_once(
        args: tuple[str, ...], *, cwd: Path, timeout: float, show: bool = False
    ) -> update.Finished:
        nonlocal attempted
        done = original(args, cwd=cwd, timeout=timeout, show=show)
        if not attempted and failed_phase in args:
            attempted = True
            return subprocess.CompletedProcess(args, 1, "", "")
        return done

    monkeypatch.setattr(update, "_run", fail_once)

    def active(_folder: Path, _unit: str) -> str:
        return "active"

    if failed_phase == "start":
        monkeypatch.setattr(update, "_unit_state", active)

    assert cli.main(["update", "--apply"]) != 0

    assert attempted
    assert _git(local, "rev-parse", "HEAD") == previous
    assert sum(args[1:3] == ("sync", "--locked") for args in called) == 2
    assert _results() == ["rolled back"]


@pytest.mark.parametrize("broken", ["cli.entry", "voice.loop", "webchat.server", "webchat.worker"])
def test_an_update_whose_services_do_not_load_is_not_healthy(
    monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    # A stopped service loads its code only when it starts, so nothing else here would.
    monkeypatch.setattr(sys, "argv", ["jarvis", "health"])
    monkeypatch.setitem(sys.modules, f"jarvis_host.{broken}", None)

    with pytest.raises(ImportError, match=broken):
        cli.finish_update()


@pytest.mark.parametrize(("phase", "written"), [("health", False), ("ready", True)])
def test_an_update_writes_the_migrated_config_only_once_it_is_ready(
    monkeypatch: pytest.MonkeyPatch, phase: str, written: bool
) -> None:
    # The version that ran before reads only its own schema, and its rollback cannot put the file
    # back: the new version writes it as the update's last step, never before (C-03).
    old = "# mine\nschema_version = 1\n[audio]\nspeech_speed = 1.1\n"
    target = paths.config_file()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(old, encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["jarvis", phase])

    def no_checks(_cfg: config.Config) -> tuple[list[object], list[str]]:
        return [], []

    def no_profiles(_cfg: config.Config) -> tuple[None, None]:
        return None, None

    def no_units(*_args: object) -> None:
        return None

    monkeypatch.setattr(cli_doctor, "essential_checks", no_checks)
    monkeypatch.setattr(cli_doctor, "write_mode_profiles", no_profiles)
    monkeypatch.setattr(services, "write_units", no_units)

    assert cli.finish_update() == 0

    assert (target.read_text(encoding="utf-8") != old) is written
    assert (config.pending_migration() is None) is written


def test_timer_is_opt_in_and_can_be_removed(
    checkout: tuple[Path, Path, str],
    called: list[tuple[str, ...]],
) -> None:
    _remote, local, _previous = checkout
    unit_dir = paths.xdg_config_home() / "systemd" / "user"
    assert not config.load().update.auto
    assert not unit_dir.exists()

    assert cli.main(["update", "--auto", "on"]) == 0

    assert config.load().update.auto
    timer = unit_dir / "jarvis-update.timer"
    service = unit_dir / "jarvis-update.service"
    assert "OnCalendar=daily" in timer.read_text(encoding="utf-8")
    assert "RandomizedDelaySec=" in timer.read_text(encoding="utf-8")
    text = service.read_text(encoding="utf-8")
    assert str(local / ".venv" / "bin" / "jarvisctl") in text
    assert "update --apply --quiet" in text
    assert any(args[1:] == ("--user", "enable", "--now", "jarvis-update.timer") for args in called)
    record = installed.read()
    assert record is not None
    assert record.units == (update.TIMER, update.JOB)  # so `jarvisctl uninstall` removes them

    assert cli.main(["update", "--auto", "off"]) == 0

    assert not config.load().update.auto
    assert not timer.exists()
    assert not service.exists()
    record = installed.read()
    assert record is not None
    assert record.units == ()
    assert _results() == ["auto on", "auto off"]


@pytest.mark.parametrize("profile_newer", [True, False])
def test_apply_preserves_running_strata_unless_its_profile_needs_reloading(
    checkout: tuple[Path, Path, str],
    called: list[tuple[str, ...]],
    monkeypatch: pytest.MonkeyPatch,
    *,
    profile_newer: bool,
) -> None:
    remote, local, _previous = checkout
    target = _commit(remote, "release")
    profile = paths.config_dir() / "strata-profile.json"
    profile.parent.mkdir(parents=True, exist_ok=True)
    profile.write_text("existing profile", encoding="utf-8")

    def active(_folder: Path, _unit: str) -> str:
        return "active"

    original = update._run  # extends the service stub

    def start_time(
        args: tuple[str, ...], *, cwd: Path, timeout: float, show: bool = False
    ) -> update.Finished:
        done = original(args, cwd=cwd, timeout=timeout, show=show)
        if "ActiveEnterTimestamp" in args:
            stamp = "Thu 1970-01-01" if profile_newer else "Thu 2099-01-01"
            return subprocess.CompletedProcess(args, 0, f"{stamp} 00:00:01.000000 UTC\n", "")
        return done

    monkeypatch.setattr(update, "_run", start_time)
    monkeypatch.setattr(update, "_unit_state", active)

    assert cli.main(["update", "--apply"]) == 0
    assert _git(local, "rev-parse", "HEAD") == target
    restarted = ("systemctl", "--user", "restart", "jarvis-strata.service") in called
    assert restarted == profile_newer


def test_rollback_refuses_to_move_a_branch_checked_out_mid_update(
    checkout: tuple[Path, Path, str], called: list[tuple[str, ...]], monkeypatch: pytest.MonkeyPatch
) -> None:
    remote, local, _previous = checkout
    target = _commit(remote, "release")
    original = update._run  # extends the service stub

    def change_branch(
        args: tuple[str, ...], *, cwd: Path, timeout: float, show: bool = False
    ) -> update.Finished:
        done = original(args, cwd=cwd, timeout=timeout, show=show)
        if "health" in args:
            _git(local, "switch", "-c", "personal")
            return subprocess.CompletedProcess(args, 1, "", "")
        return done

    monkeypatch.setattr(update, "_run", change_branch)

    assert cli.main(["update", "--apply"]) != 0
    assert _git(local, "branch", "--show-current") == "personal"
    assert _git(local, "rev-parse", "HEAD") == target
    assert _results() == ["rollback failed"]
    assert sum(args[1:3] == ("sync", "--locked") for args in called) == 1


def test_doctor_uses_the_cached_branch_and_reports_the_last_attempt(
    checkout: tuple[Path, Path, str],
    called: list[tuple[str, ...]],
) -> None:
    remote, _local, _previous = checkout
    target = _commit(remote, "new release")
    assert cli.main(["update"]) == 0

    available, automatic, result = update.doctor_notes(config.load(), cli.launch_for_update)

    assert target[:12] in available
    assert automatic.endswith("off")
    assert "available" in result
    assert not called


def test_apply_does_not_restart_a_stale_strata_into_too_little_memory(
    checkout: tuple[Path, Path, str],
    called: list[tuple[str, ...]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    remote, local, _previous = checkout
    target = _commit(remote, "release")
    run = engine_run_config(tmp_path)
    model = tmp_path / "models" / "q4.gguf"
    with model.open("wb") as file:
        file.truncate(39 * 1024**3)
    config.save(config.Config(strata=config.StrataConfig(run_config=run, vram_reserve_mib=12000)))
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemAvailable:   17825792 kB\n", encoding="utf-8")  # 17 GiB
    monkeypatch.setattr(ramguard, "MEMINFO", meminfo)
    monkeypatch.setattr(ramguard, "CGROUP_ROOT", tmp_path / "cgroup")
    profile = paths.config_dir() / "strata-profile.json"
    profile.parent.mkdir(parents=True, exist_ok=True)
    profile.write_text("existing profile", encoding="utf-8")

    def active(_folder: Path, _unit: str) -> str:
        return "active"

    original = update._run  # extends the service stub

    def stale(
        args: tuple[str, ...], *, cwd: Path, timeout: float, show: bool = False
    ) -> update.Finished:
        done = original(args, cwd=cwd, timeout=timeout, show=show)
        if "ActiveEnterTimestamp" in args:
            return subprocess.CompletedProcess(args, 0, "Thu 1970-01-01 00:00:01.000000 UTC\n", "")
        return done

    monkeypatch.setattr(update, "_run", stale)
    monkeypatch.setattr(update, "_unit_state", active)

    assert cli.main(["update", "--apply"]) == 0

    assert _git(local, "rev-parse", "HEAD") == target
    assert ("systemctl", "--user", "restart", "jarvis-strata.service") not in called
    assert "was not restarted" in capsys.readouterr().err


def _strata_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, installs: Mapping[str, object] | None = None
) -> list[tuple[str, ...]]:
    """Install a Strata whose feed offers a newer engine; route `strata` to a scripted one.

    `installs` is what `strata update --yes --json` answers, instead of a successful install.
    """
    cfg = config.Config(
        strata=config.StrataConfig(
            home=tmp_path / "strata",
            components_parent=tmp_path,
            run_config=engine_run_config(tmp_path),
            vram_reserve_mib=4096,
        )
    )
    root = services.strata_components(cfg)
    (root / "control" / "0.1.70").mkdir(parents=True)
    (root / "control" / "active.json").write_text('{"folder": "0.1.70"}', encoding="utf-8")
    (root / "engine" / "0.1.69-x").mkdir(parents=True)
    (root / "engine" / "0.1.69-x" / services.READER).touch()
    config.save(cfg)
    services.write_strata_profile(cfg)  # what `jarvisctl setup` left
    answers: dict[str, object] = {
        "update --check": {
            "ok": True,
            "engine": {"installed": {"version": "0.1.66"}, "offered": {"version": "0.1.69"},
                       "status": "available"},
            "control": {"installed": "0.1.70", "offered": "0.1.70", "status": "current"},
        },
        "update --yes": installs or {"ok": True, "results": [
            {"component": "engine", "status": "updated", "test_start": {"mode": "full"},
             "installed_after": {"version": "0.1.69", "folder": "0.1.69-x"}},
        ]},
        "components engines": {"ok": True, "families": []},
    }  # fmt: skip
    strata_calls: list[tuple[str, ...]] = []
    real = cli.launch_for_update

    def launch(
        args: tuple[str, ...],
        *,
        cwd: Path,
        timeout: float,
        env: Mapping[str, str],
        show: bool,
        abort_when: Callable[[], bool] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        if not args[0].endswith("strata"):
            return real(args, cwd=cwd, timeout=timeout, env=env, show=show, abort_when=abort_when)
        strata_calls.append(args[1:])
        answer = answers.get(" ".join(args[1:3]), {"ok": True})
        return subprocess.CompletedProcess(args, 0, json.dumps(answer), "")

    monkeypatch.setattr(cli_entry, "launch_for_update", launch)
    return strata_calls


@pytest.mark.usefixtures("checkout")
def test_apply_updates_strata_with_its_services_stopped_then_starts_them_again(
    called: list[tuple[str, ...]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    strata_calls = _strata_behind(tmp_path, monkeypatch)

    def active(_folder: Path, _unit: str) -> str:
        return "active"

    monkeypatch.setattr(update, "_unit_state", active)

    assert cli.main(["update", "--apply"]) == 0

    assert strata_calls[1][:4] == ("update", "--yes", "--json", "--model-config")
    stops = [args for args in called if args[2] == "stop"]
    starts = [args for args in called if args[2] == "start"]
    assert [a[3] for a in stops] == ["jarvis.service", "jarvis-strata.service"]
    assert {a[3] for a in starts} == {"jarvis.service", "jarvis-strata.service"}
    profile = json.loads(services.strata_profile_file().read_text(encoding="utf-8"))
    assert "4096" in profile["args"]
    assert "Strata updated (engine 0.1.66 → 0.1.69" in capsys.readouterr().out


@pytest.mark.usefixtures("checkout")
def test_preview_says_strata_is_behind_and_changes_nothing(
    called: list[tuple[str, ...]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    strata_calls = _strata_behind(tmp_path, monkeypatch)

    assert cli.main(["update"]) == 0

    assert strata_calls == [("update", "--check", "--json")]
    assert "Strata engine 0.1.66 → 0.1.69" in capsys.readouterr().out
    assert not called


@pytest.mark.usefixtures("checkout")
def test_a_request_in_flight_holds_off_the_strata_update(
    called: list[tuple[str, ...]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    strata_calls = _strata_behind(tmp_path, monkeypatch)
    with modes.Answering():
        assert cli.main(["update", "--apply"]) == 75
    assert all(call[:2] != ("update", "--yes") for call in strata_calls)
    assert not called


@pytest.mark.usefixtures("checkout")
def test_a_spoken_request_holds_off_the_strata_update_through_playback(
    called: list[tuple[str, ...]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    strata_calls = _strata_behind(tmp_path, monkeypatch)
    with modes.voice_request() as admitted:
        assert admitted
        assert cli.main(["update", "--apply"]) == 75
    assert all(call[:2] != ("update", "--yes") for call in strata_calls)
    assert not called
    assert _results() == ["busy"]


@pytest.mark.usefixtures("checkout")
def test_a_strata_that_refuses_its_update_keeps_its_engine_files_and_services(
    called: list[tuple[str, ...]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    refusal = {"ok": False, "error": "test start of the new engine failed"}
    strata_calls = _strata_behind(tmp_path, monkeypatch, installs=refusal)
    profile = services.strata_profile_file().read_bytes()

    def active(_folder: Path, _unit: str) -> str:
        return "active"

    monkeypatch.setattr(update, "_unit_state", active)

    assert cli.main(["update", "--apply"]) == 0

    assert "Strata not updated" in capsys.readouterr().err
    assert services.strata_profile_file().read_bytes() == profile  # still the old engine's
    assert all(call[:2] != ("components", "engines") for call in strata_calls)  # none removed
    assert {a[3] for a in called if a[2] == "start"} == {"jarvis.service", "jarvis-strata.service"}
    assert [row["result"] for row in _events("strata-update")] == ["failed"]


def _crowded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gib_free: int) -> None:
    """Make the served model 39 GiB and the memory free `gib_free` GiB."""
    with (tmp_path / "models" / "q4.gguf").open("wb") as file:
        file.truncate(39 * 1024**3)
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(f"MemAvailable:   {gib_free * 1024**2} kB\n", encoding="utf-8")
    monkeypatch.setattr(ramguard, "MEMINFO", meminfo)
    monkeypatch.setattr(ramguard, "CGROUP_ROOT", tmp_path / "cgroup")


def _events(name: str) -> list[dict[str, object]]:
    rows = [
        json.loads(line) for line in paths.audit_file().read_text(encoding="utf-8").splitlines()
    ]
    return [row for row in rows if row["event"] == name]


@pytest.mark.usefixtures("checkout")
def test_a_strata_update_waits_for_room_before_it_stops_anything(
    called: list[tuple[str, ...]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    strata_calls = _strata_behind(tmp_path, monkeypatch)
    _crowded(tmp_path, monkeypatch, gib_free=17)

    def active(_folder: Path, _unit: str) -> str:
        return "active"

    monkeypatch.setattr(update, "_unit_state", active)

    assert cli.main(["update", "--apply"]) == 0

    assert not [args for args in called if args[2] in {"stop", "start"}]
    assert all(call[:2] != ("update", "--yes") for call in strata_calls)
    assert "Strata update waits" in capsys.readouterr().err
    (refused,) = _events("ram_refused")
    assert refused["where"] == "strata update"
    assert [row["result"] for row in _events("strata-update")] == ["waiting"]


@pytest.mark.usefixtures("checkout")
def test_a_game_that_starts_while_the_services_stop_holds_the_strata_update_off(
    called: list[tuple[str, ...]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    strata_calls = _strata_behind(tmp_path, monkeypatch)
    _crowded(tmp_path, monkeypatch, gib_free=17)
    free = iter([60 * 1024**3, 17 * 1024**3])  # room at first, a game by the time they stopped
    monkeypatch.setattr(ramguard, "available_bytes", lambda: next(free))

    def active(_folder: Path, _unit: str) -> str:
        return "active"

    monkeypatch.setattr(update, "_unit_state", active)

    assert cli.main(["update", "--apply"]) == 0

    assert all(call[:2] != ("update", "--yes") for call in strata_calls)
    assert [a[3] for a in called if a[2] == "stop"] == ["jarvis.service", "jarvis-strata.service"]
    assert {a[3] for a in called if a[2] == "start"} == {"jarvis.service", "jarvis-strata.service"}
    assert [row["result"] for row in _events("strata-update")] == ["waiting"]


def _answering(monkeypatch: pytest.MonkeyPatch, *, fail: tuple[str, ...]) -> None:
    """Every unit counts as running; a command containing all of `fail` exits 1."""
    original = update._run  # extends the service stub

    def run(
        args: tuple[str, ...], *, cwd: Path, timeout: float, show: bool = False
    ) -> update.Finished:
        done = original(args, cwd=cwd, timeout=timeout, show=show)
        if fail and all(part in args for part in fail):
            return subprocess.CompletedProcess(args, 1, "", "")
        return done

    def active(_folder: Path, _unit: str) -> str:
        return "active"

    monkeypatch.setattr(update, "_run", run)
    monkeypatch.setattr(update, "_unit_state", active)


@pytest.mark.usefixtures("checkout")
def test_a_strata_that_fails_to_start_again_does_not_keep_the_voice_service_down(
    called: list[tuple[str, ...]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _strata_behind(tmp_path, monkeypatch)
    _answering(monkeypatch, fail=("start", "jarvis-strata.service"))

    assert cli.main(["update", "--apply"]) == 0

    assert ("systemctl", "--user", "start", "jarvis.service") in called
    assert "Strata updated" not in capsys.readouterr().out
    assert [row["result"] for row in _events("strata-update")] == ["not running"]


@pytest.mark.usefixtures("checkout")
def test_a_strata_update_is_reported_only_once_the_model_server_answers(
    called: list[tuple[str, ...]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    strata_calls = _strata_behind(tmp_path, monkeypatch)
    _answering(monkeypatch, fail=("ready", "strata", "voice"))

    assert cli.main(["update", "--apply"]) == 0

    assert [a[3:] for a in called if "ready" in a] == [("ready", "strata", "voice")]
    captured = capsys.readouterr()
    assert "Strata updated" not in captured.out
    assert "does not answer" in captured.err
    assert [row["result"] for row in _events("strata-update")] == ["not running"]
    assert all(call[:2] != ("components", "engines") for call in strata_calls)  # no cleanup yet


@pytest.mark.usefixtures("checkout")
def test_a_strata_update_that_answers_after_the_start_is_reported(
    called: list[tuple[str, ...]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _strata_behind(tmp_path, monkeypatch)
    _answering(monkeypatch, fail=())

    assert cli.main(["update", "--apply"]) == 0

    ready = [i for i, a in enumerate(called) if "ready" in a]
    starts = [i for i, a in enumerate(called) if a[2:3] == ("start",)]
    assert ready
    assert max(starts) < ready[0]
    assert "Strata updated" in capsys.readouterr().out


@pytest.mark.parametrize("speech", [False, True])
def test_a_merge_that_fails_on_an_edit_still_brings_the_voice_service_back(
    checkout: tuple[Path, Path, str],
    called: list[tuple[str, ...]],
    monkeypatch: pytest.MonkeyPatch,
    *,
    speech: bool,
) -> None:
    if speech:
        services.write_speech_unit()
    remote, local, previous = checkout
    (remote / "extra").write_text("release", encoding="utf-8")
    _git(remote, "add", "extra")
    _commit(remote, "release adds a file")
    original = update._run  # extends the service stub

    def edit_before_merge(
        args: tuple[str, ...], *, cwd: Path, timeout: float, show: bool = False
    ) -> update.Finished:
        if args[:2] == ("git", "merge"):
            (local / "extra").write_text("mine", encoding="utf-8")  # blocks the fast-forward
        return original(args, cwd=cwd, timeout=timeout, show=show)

    def active(_folder: Path, unit: str) -> str:
        return "active" if unit == "jarvis.service" else "inactive"

    monkeypatch.setattr(update, "_run", edit_before_merge)
    monkeypatch.setattr(update, "_unit_state", active)

    assert cli.main(["update", "--apply"]) != 0

    assert _git(local, "rev-parse", "HEAD") == previous
    assert (local / "extra").read_text(encoding="utf-8") == "mine"
    systemctl = [a[2:4] for a in called if a[0] == "systemctl"]
    # The speech process may have gone on for the web chat: it gets the code that is there now.
    again = [("try-restart", "jarvis-speech.service")] if speech else []
    assert systemctl == [("stop", "jarvis.service"), *again, ("start", "jarvis.service")]
    assert _results() == ["rolled back"]


def test_turning_auto_update_off_keeps_a_setting_another_command_saved_meanwhile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config.save(config.Config())
    real = config.load

    def load_then_another_save(path: Path | None = None) -> config.Config:
        snapshot = real(path)
        monkeypatch.setattr(config, "load", real)
        other = real()
        bounds = other.boundaries.model_copy(update={"max_actions": 20})
        config.save(other.model_copy(update={"boundaries": bounds}), base=other)
        return snapshot

    monkeypatch.setattr(config, "load", load_then_another_save)

    update._timer(config.Config(), on=False)  # the save itself

    saved = config.load()
    assert saved.boundaries.max_actions == 20
    assert not saved.update.auto


pytestmark = pytest.mark.usefixtures("host_namespace")


# --- the Rust programs ----------------------------------------------------------------------------


@pytest.fixture
def programs(
    checkout: tuple[Path, Path, str],
    called: list[tuple[str, ...]],
    cargo: _Cargo,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> _Cargo:
    """Give the release sources of the programs, not pulled yet, and the computer a Cargo."""
    remote, _, _ = checkout
    del called  # which starts `cargo`
    for name in {*hostprogram.HOST.sources, *hostprogram.ENGINE.sources}:
        path = remote / name if "Cargo" in name else remote / name / "a"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    for folder in ("host-rs", "cli-rs"):
        (remote / folder / ".gitignore").write_text("target/\n", encoding="utf-8")
    _git(remote, "add", "host-rs", "cli-rs", "contracts")
    _commit(remote, "with programs")
    program = tmp_path / "cargo"
    program.touch(0o755)

    def which(command: str) -> str:
        return str(program) if command == "cargo" else f"/usr/bin/{command}"

    monkeypatch.setattr(update.shutil, "which", which)
    return cargo


def test_an_update_builds_the_programs_and_says_so(
    checkout: tuple[Path, Path, str], programs: _Cargo, capsys: pytest.CaptureFixture[str]
) -> None:
    _, local, _ = checkout
    assert cli.main(["update"]) == 0
    assert not programs.calls
    capsys.readouterr()

    assert cli.main(["update", "--apply"]) == 0

    said = capsys.readouterr().out
    assert said.index("updated ") < said.index("building the Rust programs")
    assert "built the Rust programs" in said
    host, engine = programs.calls
    for args, folder in ((host, "host-rs"), (engine, "cli-rs")):
        assert args[:3] == ("nice", "-n", "19")
        assert "--locked" in args
        assert args[-1] == str(local / folder / "target")
    assert "jarvis-engine-process" in engine  # not the terminal client beside it
    assert not hostprogram.outdated(local)
    assert not hostprogram.outdated(local, hostprogram.ENGINE)

    assert cli.main(["update", "--apply"]) == 0
    assert "Rust" not in capsys.readouterr().out
    assert len(programs.calls) == 2


def test_an_update_with_nothing_to_pull_builds_what_is_missing(
    checkout: tuple[Path, Path, str], programs: _Cargo
) -> None:
    _, local, _ = checkout
    _git(local, "pull", "--ff-only")
    assert cli.main(["update", "--apply"]) == 0
    assert len(programs.calls) == 2


@pytest.mark.parametrize(
    ("way", "why"),
    [
        ("exit", "cargo build failed"),
        ("nothing", "cargo built no current jarvis-tools and jarvis-web and jarvis-engine"),
        ("error", "ran too long"),
        ("stopped", "interrupted"),
        ("worker", "the updated Jarvis could not check them"),
    ],
)
def test_a_build_that_fails_fails_no_update(
    checkout: tuple[Path, Path, str],
    programs: _Cargo,
    capsys: pytest.CaptureFixture[str],
    way: str,
    why: str,
) -> None:
    remote, local, _ = checkout
    programs.builds = False
    programs.code = int(way == "exit")
    errors = {"error": update.UpdateError("ran too long"), "stopped": KeyboardInterrupt()}
    programs.error = errors.get(way)
    programs.worker_fails = way == "worker"

    assert cli.main(["update", "--apply"]) == 0

    said = capsys.readouterr().err
    assert f"not built ({why})" in said
    assert "Python does their work" in said
    assert ("it does not compile" in said) == (way == "exit")
    assert _git(local, "rev-parse", "HEAD") == _git(remote, "rev-parse", "HEAD")
    assert _results() == ["applied", "not built"]


def test_the_updated_jarvis_builds_its_own_programs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[tuple[Path, bool]] = []

    def build(root: Path, launch: update.Launch, audit: AuditLog, *, quiet: bool) -> None:
        assert callable(launch)
        audit.record("host-programs", result="built")
        asked.append((root, quiet))

    monkeypatch.setattr(update, "build_host_programs", build)
    monkeypatch.chdir(tmp_path)
    for more in ([], ["--quiet"]):
        monkeypatch.setattr(sys, "argv", ["-c", "programs", *more])
        assert cli.finish_update() == 0
    assert asked == [(tmp_path, False), (tmp_path, True)]


def test_without_cargo_an_update_says_who_does_the_work(
    programs: _Cargo, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    which = update.shutil.which

    def without(command: str) -> str | None:
        return None if command == "cargo" else which(command)

    monkeypatch.setattr(update.shutil, "which", without)
    assert cli.main(["update", "--apply"]) == 0
    assert "there is no cargo. Python does their work." in capsys.readouterr().out
    assert cli.main(["update", "--apply", "--quiet"]) == 0  # as the daily one does
    assert not capsys.readouterr().out
    assert not programs.calls
