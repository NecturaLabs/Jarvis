"""Exercise Git transactions using a local fixture remote and fake services."""

import json
import signal
import subprocess
import sys
from typing import TYPE_CHECKING

import pytest
from program_site import NAMES, Site, damage, write_programs, write_sources
from strata_fixture import engine_run_config

from jarvis import config, paths
from jarvis.audit import AuditLog
from jarvis_host import (
    cli,
    control,
    enginelink,
    hostprogram,
    installed,
    modes,
    programbuilds,
    ramguard,
    services,
    strataupdate,
    update,
)
from jarvis_host import paths as host_paths
from jarvis_host.cli import doctor as cli_doctor
from jarvis_host.cli import entry as cli_entry
from jarvis_host.cli import setup as cli_setup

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


@pytest.fixture
def site(tmp_path: Path) -> Site:
    """Return where the Rust programs come from; nothing is published yet."""
    return Site(tmp_path)


@pytest.fixture
def called(monkeypatch: pytest.MonkeyPatch, site: Site) -> list[tuple[str, ...]]:
    calls: list[tuple[str, ...]] = []
    original = update._run  # keep real Git within the fixture

    def fake(
        args: tuple[str, ...], *, cwd: Path, timeout: float, show: bool = False
    ) -> update.Finished:
        if any(word in args for word in site.broken):
            site.broken.clear()
            return subprocess.CompletedProcess(args, 1, "", "")
        if args[0] == "git":
            return original(args, cwd=cwd, timeout=timeout, show=show)
        if "programs" in args:  # which runs in the updated Jarvis
            launch = cli.launch_for_update  # for Git; `fake` stands before it for the others
            audit = AuditLog(paths.audit_file())
            found = update.finish_host_programs(cwd, launch, audit, quiet="--quiet" in args)
            return subprocess.CompletedProcess(args, int(not found), "", "")
        if site.slow and args[0].endswith(site.slow):
            msg = f"{site.slow} ran too long"
            raise update.UpdateError(msg)
        if args[0] == "nice" or args[0].endswith(("/curl", "/gh")):
            return site.answer(args)
        calls.append(args)
        code = site.other(args) if site.other else 0
        return subprocess.CompletedProcess(args, code, "", "")

    monkeypatch.setattr(update, "_run", fake)

    def which(command: str) -> str:
        return f"/usr/bin/{command}"

    def state(_folder: Path, unit: str) -> str:
        if unit in site.running:
            return "active"
        return "failed" if unit in site.failed else "inactive"

    monkeypatch.setattr(update.shutil, "which", which)
    monkeypatch.setattr(update, "_unit_state", state)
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


class _Systemd:
    """Stands for systemd: starting the voice service brings up what its unit wants.

    A start that the unit's memory check skips exits 0 and starts nothing (`skips`), one of a unit
    whose program is gone exits 1 (`broken`), and what does not run does not answer the update's
    `ready` check.
    """

    def __init__(self, site: Site, *running: str) -> None:
        super().__init__()
        self.running = site.running = set(running)
        self.failed = site.failed
        site.other = self.run
        self.broken: set[str] = set()
        self.at: dict[str, Callable[[], object]] = {}  # what happens at a phase of the update
        self.started: list[str] = []
        self.waited_for: list[str] = []
        self.fails = ""  # the phase of the update that fails, once
        self.skips: dict[str, int] = {}  # how many starts of a unit are skipped

    def run(self, args: tuple[str, ...]) -> int:
        """Do what one program of the update does to the services, and return its exit code."""
        for phase in [phase for phase in self.at if phase in args]:
            self.at.pop(phase)()
        if args[0] == "systemctl":
            units = [arg for arg in args[3:] if not arg.startswith("-")]
            self._systemctl(args[2], units, args)
            if args[2] in {"start", "restart"} and self.broken.intersection(units):
                return 1
        if args[3:4] == ("ready",):
            self.waited_for = [*args[4:]]
            units = {"strata": services.STRATA_UNIT, "voice": services.JARVIS_UNIT}
            if any(units[name] not in self.running for name in self.waited_for):
                return 1
        if self.fails and self.fails in args:
            self.fails = ""
            return 1
        return 0

    def _systemctl(self, what: str, units: list[str], args: tuple[str, ...]) -> None:
        if what == "stop":
            self.running.difference_update(units)
        if what not in {"start", "restart"}:
            return
        if services.JARVIS_UNIT in units and "--job-mode=ignore-requirements" not in args:
            speech = (services.unit_dir() / services.SPEECH_UNIT).is_file()
            units = [services.STRATA_UNIT, *units, *([services.SPEECH_UNIT] if speech else [])]
        for unit in units:
            if unit in self.running:
                continue
            if unit in self.broken:
                self.failed.add(unit)
                continue
            if self.skips.get(unit):
                self.skips[unit] -= 1
                continue
            self.started.append(unit)
            self.failed.discard(unit)
            self.running.add(unit)


_VOICE, _MODEL = services.JARVIS_UNIT, services.STRATA_UNIT


@pytest.mark.parametrize("fails", ["", "health", "ready"])
@pytest.mark.parametrize("ran", [{_VOICE}, set(), {_MODEL}, {_VOICE, _MODEL}])
def test_an_update_starts_nothing_that_was_stopped(
    checkout: tuple[Path, Path, str],
    called: list[tuple[str, ...]],
    site: Site,
    ran: set[str],
    fails: str,
) -> None:
    remote, local, previous = checkout
    _commit(remote, "new upstream")
    del called
    systemd = _Systemd(site, *ran)
    systemd.fails = fails

    code = cli.main(["update", "--apply"])

    undone = bool(fails) and (fails != "ready" or bool(ran))  # nothing ran: nothing to wait for
    assert bool(code) is undone
    assert (_git(local, "rev-parse", "HEAD") == previous) is undone
    assert systemd.running == ran
    assert set(systemd.started) <= ran
    names = {_MODEL: "strata", _VOICE: "voice"}
    assert set(systemd.waited_for) == {names[unit] for unit in ran}


@pytest.mark.parametrize("ran", [{_VOICE}, {_VOICE, services.SPEECH_UNIT}])
def test_the_voice_service_comes_back_with_its_speech_process_and_without_the_model(
    checkout: tuple[Path, Path, str],
    called: list[tuple[str, ...]],
    site: Site,
    ran: set[str],
) -> None:
    remote, _local, _previous = checkout
    _commit(remote, "new upstream")
    services.write_speech_unit()
    systemd = _Systemd(site, *ran)

    assert cli.main(["update", "--apply"]) == 0

    # In one call: alone, the speech process would stop at once, for nobody needs it yet.
    start = ("start", _VOICE, services.SPEECH_UNIT, "--job-mode=ignore-requirements")
    assert [args[2:] for args in called if "start" in args] == [start]
    # The voice service needs its speech process, so that one runs also when it was off before.
    assert systemd.running == {_VOICE, services.SPEECH_UNIT}


@pytest.mark.usefixtures("checkout", "called")
def test_the_speech_process_comes_with_the_voice_service_while_the_model_runs(
    checkout: tuple[Path, Path, str], site: Site
) -> None:
    remote, _local, _previous = checkout
    _commit(remote, "new upstream")
    services.write_speech_unit()
    systemd = _Systemd(site, _VOICE, _MODEL)

    assert cli.main(["update", "--apply"]) == 0

    assert systemd.running == {_VOICE, _MODEL, services.SPEECH_UNIT}


@pytest.mark.parametrize(
    "broken", ["cli.entry", "voice.loop", "webchat.__main__", "reader.__main__"]
)
def test_an_update_whose_services_do_not_load_is_not_healthy(
    monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    # A stopped service loads its code only when it starts, so nothing else here would.
    monkeypatch.setattr(sys, "argv", ["jarvis", "health"])
    monkeypatch.setitem(sys.modules, f"jarvis_host.{broken}", None)

    with pytest.raises(ImportError, match=broken):
        cli.finish_update()


def test_an_updates_own_process_reads_the_hosts_files_not_the_clients(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `python -c` starts it, so nothing before it chose between `jarvis-host` and `jarvis`: it said
    # that a voice service that was up did not answer, and the update went back.
    asked: list[Path] = []

    def answer(_command: str, **_more: object) -> dict[str, object]:
        asked.append(control.socket_path())
        return {"ok": True}

    paths.select_app(paths.USER_APP)  # what a new process begins with
    host = host_paths.host_config_dir() / "config.toml"
    host.parent.mkdir(parents=True)
    host.write_text('[persona]\nname = "Host"\n', encoding="utf-8")
    read: list[str] = []
    monkeypatch.setattr(cli_doctor, "_write_migrated", lambda cfg: read.append(cfg.persona.name))
    monkeypatch.setattr(control, "send", answer)
    monkeypatch.setattr(sys, "argv", ["-c", "ready", "voice"])

    assert cli.finish_update() == 0

    assert read == ["Host"]
    assert [path.parent.name for path in asked] == [paths.HOST_APP]


@pytest.mark.parametrize(("phase", "written"), [("health", False), ("ready", True)])
def test_an_update_writes_the_migrated_config_only_once_it_is_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str, written: bool
) -> None:
    # The version that ran before reads only its own schema, and its rollback cannot put the file
    # back: the new version writes it as the update's last step, never before (C-03).
    old = "# mine\nschema_version = 1\n[audio]\nspeech_speed = 1.1\n"
    target = paths.config_file()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(old, encoding="utf-8")
    monkeypatch.setattr(enginelink, "problem", lambda _path: "")
    monkeypatch.setattr(sys, "argv", ["jarvis", phase])
    monkeypatch.chdir(tmp_path)  # a checkout without Rust programs

    def no_checks(_cfg: config.Config) -> tuple[list[object], list[str]]:
        return [], []

    def no_profiles(_cfg: config.Config) -> tuple[None, None]:
        return None, None

    def no_units(*_args: object) -> None:
        return None

    monkeypatch.setattr(cli_doctor, "essential_checks", no_checks)
    monkeypatch.setattr(cli_doctor, "write_mode_profiles", no_profiles)
    monkeypatch.setattr(services, "write_units", no_units)
    monkeypatch.setattr(cli_setup, "systemctl", lambda *_: 0)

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
    lines = text.splitlines()
    (limit,) = [line.removeprefix("TimeoutStopSec=") for line in lines if "TimeoutStopSec" in line]
    # What an undo can take. Omarchy's own limit is two seconds.
    assert int(limit) > update.SYNC_S + update.SYSTEMCTL_S
    assert f"SuccessExitStatus={update.BUSY} {update.INTERRUPTED}" in lines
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


@pytest.mark.usefixtures("checkout")
def test_an_update_renews_the_job_of_an_older_jarvis(called: list[tuple[str, ...]]) -> None:
    job = services.unit_dir() / update.JOB
    assert cli.main(["update", "--apply"]) == 0
    assert not job.exists()  # nobody asked for automatic updates
    assert cli.main(["update", "--auto", "on"]) == 0
    now = job.read_text(encoding="utf-8")
    job.write_text(now.replace("TimeoutStopSec=1800\n", ""), encoding="utf-8")
    called.clear()

    assert cli.main(["update"]) == 0
    assert "TimeoutStopSec" not in job.read_text(encoding="utf-8")  # it only looks
    for _again in range(2):
        assert cli.main(["update", "--apply"]) == 0
        assert job.read_text(encoding="utf-8") == now
    assert len([args for args in called if "daemon-reload" in args]) == 1  # nothing to renew twice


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


@pytest.mark.usefixtures("checkout", "called")
@pytest.mark.parametrize("ran", [{_VOICE}, set()])
def test_a_strata_update_does_not_load_a_model_that_was_off(
    monkeypatch: pytest.MonkeyPatch,
    site: Site,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    ran: set[str],
) -> None:
    """`strata update` starts the model for its test."""
    strata_calls = _strata_behind(tmp_path, monkeypatch)
    systemd = _Systemd(site, *ran)

    assert cli.main(["update", "--apply"]) == 0

    assert not [args for args in strata_calls if "--yes" in args]
    assert systemd.running == ran
    assert not systemd.started
    assert "Strata update waits until the model server runs" in capsys.readouterr().err
    assert _events("strata-update")[-1]["result"] == "server off"


@pytest.mark.usefixtures("checkout")
def test_a_strata_update_leaves_a_stopped_voice_service_alone(
    called: list[tuple[str, ...]], monkeypatch: pytest.MonkeyPatch, site: Site, tmp_path: Path
) -> None:
    _strata_behind(tmp_path, monkeypatch)
    systemd = _Systemd(site, _MODEL)
    assert cli.main(["update", "--apply"]) == 0
    assert called
    assert systemd.running == {_MODEL}
    assert systemd.waited_for == ["strata"]


# --- what ran before Strata's own update and does not come back after it ----------------------

ALWAYS = 99


@pytest.mark.usefixtures("checkout", "called")
@pytest.mark.parametrize(
    ("ran", "skips"),
    [({_MODEL}, 1), ({_VOICE, _MODEL}, 1), ({_VOICE, _MODEL}, 2)],  # the voice's start is a try too
)
@pytest.mark.parametrize("new", [True, False])
def test_a_model_server_that_strata_s_update_left_off_is_tried_again(  # ruff: ignore[too-many-positional-parameters] - fixtures and cases
    checkout: tuple[Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    site: Site,
    tmp_path: Path,
    ran: set[str],
    skips: int,
    *,
    new: bool,
) -> None:
    """Whether Jarvis itself has something new or not."""
    remote, local, _previous = checkout
    if new:
        _commit(remote, "new upstream")
    _strata_behind(tmp_path, monkeypatch)
    systemd = _Systemd(site, *ran)
    systemd.skips = {_MODEL: skips}

    assert cli.main(["update", "--apply"]) == 0

    assert systemd.running == ran
    assert _git(local, "rev-parse", "HEAD") == _git(remote, "rev-parse", "HEAD")


@pytest.mark.usefixtures("checkout", "called")
@pytest.mark.parametrize(
    ("left", "names"),
    [
        ({_MODEL}, "the model server ran"),
        ({_VOICE}, "the voice service ran"),
        ({_VOICE, _MODEL}, "the model server and the voice service ran"),
    ],
)
@pytest.mark.parametrize("new", [True, False])
def test_an_update_fails_and_names_what_ran_and_does_not_come_back(  # ruff: ignore[too-many-positional-parameters] - fixtures and cases
    checkout: tuple[Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    site: Site,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    left: set[str],
    names: str,
    *,
    new: bool,
) -> None:
    remote, local, previous = checkout
    if new:
        _commit(remote, "new upstream")
    _strata_behind(tmp_path, monkeypatch)
    systemd = _Systemd(site, _VOICE, _MODEL)
    systemd.skips = dict.fromkeys(left, ALWAYS)

    assert cli.main(["update", "--apply"]) == 1

    said = capsys.readouterr()
    assert f"{names} before the update and did not come back" in said.err
    assert "updated" not in said.out
    assert systemd.running == {_VOICE, _MODEL} - left
    assert _git(local, "rev-parse", "HEAD") == previous
    last = _events("update")[-1]
    assert last["result"] == ("rollback failed" if new else "not running")
    assert names in str(last["error"])


@pytest.mark.usefixtures("checkout", "called")
@pytest.mark.parametrize("skips", [2, ALWAYS])
def test_a_model_server_left_off_by_an_update_that_strata_refuses_is_tried_again(
    monkeypatch: pytest.MonkeyPatch,
    site: Site,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    skips: int,
) -> None:
    refusal = {"ok": False, "error": "test start of the new engine failed"}
    _strata_behind(tmp_path, monkeypatch, installs=refusal)
    systemd = _Systemd(site, _VOICE, _MODEL)
    systemd.skips = {_MODEL: skips}

    code = cli.main(["update", "--apply"])

    left = skips == ALWAYS
    assert code == int(left)
    assert ("the model server ran" in capsys.readouterr().err) is left
    assert (_MODEL in systemd.running) is not left


@pytest.mark.usefixtures("checkout", "called")
@pytest.mark.parametrize("skips", [2, ALWAYS])
@pytest.mark.parametrize(
    ("refusal", "code"),
    [(update.UpdateError("no"), 1), (update.BusyError("Jarvis is handling a request"), 75)],
    ids=["refused", "busy"],
)
def test_a_refused_update_of_jarvis_still_brings_back_what_strata_s_left_off(  # ruff: ignore[too-many-positional-parameters] - fixtures and cases
    checkout: tuple[Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    site: Site,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    refusal: update.UpdateError,
    code: int,
    skips: int,
) -> None:
    """75 (busy) is no failure to the timer's unit, so it must not stand for a server left off."""
    remote, _local, _previous = checkout
    _commit(remote, "new upstream")
    _strata_behind(tmp_path, monkeypatch)
    systemd = _Systemd(site, _VOICE, _MODEL)
    systemd.skips = {_MODEL: skips}

    def refuse(*_args: object, **_more: object) -> int:
        raise refusal

    monkeypatch.setattr(update, "_apply", refuse)

    left = skips == ALWAYS
    assert cli.main(["update", "--apply"]) == (1 if left else code)

    said = capsys.readouterr().err
    assert str(refusal) in said
    assert ("the model server ran" in said) is left
    assert (_MODEL in systemd.running) is not left


@pytest.mark.usefixtures("checkout", "called")
def test_what_the_user_switches_between_the_two_updates_stays_so(
    checkout: tuple[Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    site: Site,
    tmp_path: Path,
) -> None:
    """Getting the Rust programs can take an hour, and nobody waits with a game for that."""
    remote, _local, _previous = checkout
    _commit(remote, "new upstream")
    _strata_behind(tmp_path, monkeypatch)
    systemd = _Systemd(site, _MODEL)

    def programs(*_args: object, **_more: object) -> None:
        assert systemd.running == {_MODEL}  # Strata's update brought it back
        systemd.running.remove(_MODEL)
        systemd.running.add(_VOICE)

    monkeypatch.setattr(update, "_ready_programs", programs)

    assert cli.main(["update", "--apply"]) == 0

    assert systemd.running == {_VOICE}


def _full_after_the_stop(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """There is room for the test of the new Strata at first, and none once the services stopped."""
    _crowded(tmp_path, monkeypatch, gib_free=60)
    free = iter([60 * 1024**3])
    monkeypatch.setattr(ramguard, "available_bytes", lambda: next(free, 17 * 1024**3))


@pytest.mark.usefixtures("checkout", "called")
@pytest.mark.parametrize("how", ["refused", "no room", "late"])
@pytest.mark.parametrize("stops", [{_MODEL}, {_VOICE, _MODEL}])
@pytest.mark.parametrize("new", [True, False])
def test_what_is_stopped_after_a_strata_update_that_did_not_go_through_stays_off(  # ruff: ignore[too-many-positional-parameters] - fixtures and cases
    checkout: tuple[Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    site: Site,
    tmp_path: Path,
    how: str,
    stops: set[str],
    *,
    new: bool,
) -> None:
    """Both ran again after it, also when the model server was too slow to answer in time."""
    remote, _local, _previous = checkout
    if new:
        _commit(remote, "new upstream")
    refusal = {"ok": False, "error": "test start of the new engine failed"}
    _strata_behind(tmp_path, monkeypatch, installs=refusal if how == "refused" else None)
    if how == "no room":
        _full_after_the_stop(monkeypatch, tmp_path)
    systemd = _Systemd(site, _VOICE, _MODEL)
    systemd.fails = "ready" if how == "late" else ""
    fetch = update.Checkout.fetch

    def stopped(checkout: update.Checkout) -> str:
        assert systemd.running == {_VOICE, _MODEL}
        systemd.running.difference_update(stops)  # the user's own `jarvisctl stop`
        return fetch(checkout)

    monkeypatch.setattr(update.Checkout, "fetch", stopped)

    assert cli.main(["update", "--apply"]) == 0

    assert systemd.running == {_VOICE, _MODEL} - stops


@pytest.mark.usefixtures("checkout", "called")
@pytest.mark.parametrize("new", [True, False])
def test_a_model_server_whose_start_fails_does_not_keep_the_voice_service_down(
    checkout: tuple[Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    site: Site,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    *,
    new: bool,
) -> None:
    remote, local, previous = checkout
    if new:
        _commit(remote, "new upstream")
    _strata_behind(tmp_path, monkeypatch)
    systemd = _Systemd(site, _VOICE, _MODEL)
    systemd.broken = {_MODEL}

    assert cli.main(["update", "--apply"]) == 1

    assert systemd.running == {_VOICE}
    assert _git(local, "rev-parse", "HEAD") == previous
    said = capsys.readouterr().err
    assert "the model server ran before the update and did not come back" in said
    assert "voice service ran" not in said


@pytest.mark.usefixtures("checkout", "called")
@pytest.mark.parametrize("phase", ["health", "--yes"])
def test_an_update_that_is_told_to_end_brings_back_what_it_stopped(
    checkout: tuple[Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    site: Site,
    tmp_path: Path,
    phase: str,
) -> None:
    """`systemctl --user stop jarvis-update.service` sends SIGTERM, which counts as Ctrl+C."""
    remote, local, previous = checkout
    _commit(remote, "new upstream")
    systemd = _Systemd(site, _VOICE, _MODEL)
    before = signal.getsignal(signal.SIGTERM)

    def end(*_args: object, **_more: object) -> None:
        assert _VOICE not in systemd.running
        signal.raise_signal(signal.SIGTERM)

    if phase == "health":
        systemd.at = {phase: end}
    else:
        _strata_behind(tmp_path, monkeypatch)
        monkeypatch.setattr(strataupdate, "update", end)

    assert cli.main(["update", "--apply"]) != 0

    assert systemd.running == {_VOICE, _MODEL}
    assert _git(local, "rev-parse", "HEAD") == previous
    assert _events("update")[-1]["result"] == ("rolled back" if phase == "health" else "stopped")
    assert signal.getsignal(signal.SIGTERM) is before


def _term() -> None:
    signal.raise_signal(signal.SIGTERM)


def _ctrl_c() -> None:
    raise KeyboardInterrupt


@pytest.mark.usefixtures("checkout", "called")
@pytest.mark.parametrize("stop", [_term, _ctrl_c])
@pytest.mark.parametrize("fails", ["health", "ready"])
def test_an_undo_that_is_interrupted_leaves_nothing_off(
    checkout: tuple[Path, Path, str],
    site: Site,
    stop: Callable[[], object],
    fails: str,
) -> None:
    _commit(checkout[0], "new upstream")
    systemd = _Systemd(site, _VOICE, _MODEL)
    systemd.fails = fails
    # The second sync is that of the undo.
    systemd.at = {"sync": lambda: systemd.at.update(sync=stop)}

    assert cli.main(["update", "--apply"]) == update.INTERRUPTED

    assert systemd.running == {_VOICE, _MODEL}


@pytest.mark.usefixtures("checkout", "called")
def test_a_second_sigterm_does_not_cut_the_undo_short(
    checkout: tuple[Path, Path, str], site: Site
) -> None:
    remote, local, previous = checkout
    _commit(remote, "new upstream")
    systemd = _Systemd(site, _VOICE, _MODEL)
    systemd.at = {"health": _term, "sync": lambda: systemd.at.update(sync=_term)}

    # A stop that undid the update is no failure of the timer's job.
    assert cli.main(["update", "--apply"]) == update.INTERRUPTED

    assert not systemd.at  # both came
    assert _events("update")[-1]["result"] == "rolled back"
    assert _git(local, "rev-parse", "HEAD") == previous
    assert systemd.running == {_VOICE, _MODEL}


@pytest.mark.usefixtures("checkout", "called")
def test_a_sigterm_handler_of_the_caller_stays(monkeypatch: pytest.MonkeyPatch, site: Site) -> None:
    def own(_number: int, _frame: object) -> None:
        """Do nothing."""

    seen: list[object] = []
    before = signal.signal(signal.SIGTERM, own)
    try:
        _Systemd(site)
        fetch = update.Checkout.fetch

        def look(checkout: update.Checkout) -> str:
            seen.append(signal.getsignal(signal.SIGTERM))
            return fetch(checkout)

        monkeypatch.setattr(update.Checkout, "fetch", look)
        assert cli.main(["update", "--apply"]) == 0
        assert [*seen, signal.getsignal(signal.SIGTERM)] == [own, own]
    finally:
        signal.signal(signal.SIGTERM, before)


@pytest.mark.usefixtures("checkout", "called")
@pytest.mark.parametrize("stop", [_term, _ctrl_c])
def test_a_model_stopped_while_the_update_waits_for_it_is_not_loaded_by_an_interrupt(
    monkeypatch: pytest.MonkeyPatch, site: Site, tmp_path: Path, stop: Callable[[], object]
) -> None:
    _strata_behind(tmp_path, monkeypatch)
    systemd = _Systemd(site, _VOICE, _MODEL)

    def stopped_by_somebody() -> None:
        systemd.running.remove(_MODEL)
        stop()

    systemd.at = {"ready": stopped_by_somebody}

    assert cli.main(["update", "--apply"]) == update.INTERRUPTED

    assert systemd.running == {_VOICE}


@pytest.mark.usefixtures("checkout", "called")
def test_a_strata_update_that_is_interrupted_twice_leaves_nothing_off(
    monkeypatch: pytest.MonkeyPatch, site: Site, tmp_path: Path
) -> None:
    _strata_behind(tmp_path, monkeypatch)
    systemd = _Systemd(site, _VOICE, _MODEL)

    def next_stop() -> None:  # the voice service stops, and the interrupt comes with the model's
        systemd.at["stop"] = _ctrl_c

    systemd.at = {"stop": next_stop, "start": _ctrl_c}

    assert cli.main(["update", "--apply"]) == update.INTERRUPTED

    assert systemd.running == {_VOICE, _MODEL}


@pytest.mark.usefixtures("checkout")
def test_what_failed_is_started_once_more_with_a_clean_state_and_no_switch_of_modes_beside_it(
    called: list[tuple[str, ...]], monkeypatch: pytest.MonkeyPatch, site: Site, tmp_path: Path
) -> None:
    _strata_behind(tmp_path, monkeypatch)
    systemd = _Systemd(site, _MODEL)
    systemd.broken = {_MODEL}
    free: list[bool] = []

    def once_more() -> None:
        systemd.broken.clear()
        with modes.locked_if_free() as got:
            free.append(got)

    systemd.at = {"reset-failed": once_more}

    assert cli.main(["update", "--apply"]) == 0

    assert systemd.running == {_MODEL}
    assert free == [False]
    asked = [args[2:] for args in called if args[0] == "systemctl"]
    assert ("reset-failed", _MODEL) in asked


@pytest.mark.usefixtures("checkout", "called")
def test_an_undo_names_a_model_server_that_does_not_start(
    checkout: tuple[Path, Path, str], site: Site, capsys: pytest.CaptureFixture[str]
) -> None:
    _commit(checkout[0], "new upstream")
    systemd = _Systemd(site, _VOICE, _MODEL)
    systemd.broken = {_MODEL}
    systemd.fails = "health"

    def crashes() -> None:
        systemd.running.discard(_MODEL)
        systemd.failed.add(_MODEL)

    systemd.at = {"sync": crashes}

    assert cli.main(["update", "--apply"]) == 1

    assert systemd.running == {_VOICE}
    assert _events("update")[-1]["result"] == "rollback failed"
    said = capsys.readouterr().err
    assert "the model server ran before the update and did not come back" in said


@pytest.mark.usefixtures("checkout", "called")
def test_a_speech_process_that_does_not_restart_does_not_keep_the_voice_service_down(
    checkout: tuple[Path, Path, str], site: Site, capsys: pytest.CaptureFixture[str]
) -> None:
    _commit(checkout[0], "new upstream")
    services.write_speech_unit()
    systemd = _Systemd(site, _VOICE, _MODEL)
    site.other = lambda args: 1 if "try-restart" in args else systemd.run(args)

    assert cli.main(["update", "--apply"]) == 1

    assert systemd.running >= {_VOICE, _MODEL}
    assert "systemd could not try-restart" in capsys.readouterr().err


@pytest.mark.usefixtures("checkout", "called")
def test_an_update_stopped_between_its_steps_still_brings_back_what_strata_s_left_off(
    monkeypatch: pytest.MonkeyPatch, site: Site, tmp_path: Path
) -> None:
    _strata_behind(tmp_path, monkeypatch)
    systemd = _Systemd(site, _VOICE, _MODEL)
    systemd.skips = {_MODEL: 2}

    def interrupted(_checkout: update.Checkout) -> str:
        assert _MODEL not in systemd.running
        raise KeyboardInterrupt

    monkeypatch.setattr(update.Checkout, "fetch", interrupted)

    assert cli.main(["update", "--apply"]) != 0

    assert systemd.running == {_VOICE, _MODEL}


@pytest.mark.usefixtures("checkout", "called")
def test_a_model_server_that_crashed_between_the_two_updates_is_started_again(
    checkout: tuple[Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    site: Site,
    tmp_path: Path,
) -> None:
    remote, _local, _previous = checkout
    _commit(remote, "new upstream")
    _strata_behind(tmp_path, monkeypatch)
    systemd = _Systemd(site, _MODEL)

    def programs(*_args: object, **_more: object) -> None:
        systemd.running.remove(_MODEL)
        site.failed.add(_MODEL)

    monkeypatch.setattr(update, "_ready_programs", programs)

    assert cli.main(["update", "--apply"]) == 0

    assert systemd.running == {_MODEL}


@pytest.mark.usefixtures("checkout")
@pytest.mark.parametrize("runs", [True, False])
def test_preview_says_strata_is_behind_and_changes_nothing(
    called: list[tuple[str, ...]],
    monkeypatch: pytest.MonkeyPatch,
    site: Site,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    *,
    runs: bool,
) -> None:
    strata_calls = _strata_behind(tmp_path, monkeypatch)
    site.running = {_MODEL} if runs else set()

    assert cli.main(["update"]) == 0

    assert strata_calls == [("update", "--check", "--json")]
    said = capsys.readouterr().out
    assert "Strata engine 0.1.66 → 0.1.69" in said
    assert ("(jarvisctl update --apply installs it)" in said) is runs
    assert ("waits until the model server runs" in said) is not runs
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
    site: Site,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _strata_behind(tmp_path, monkeypatch)
    systemd = _Systemd(site, _VOICE, _MODEL)
    systemd.skips = {_MODEL: ALWAYS}

    assert cli.main(["update", "--apply"]) == 1

    assert ("systemctl", "--user", "start", "jarvis.service") in called
    assert systemd.running == {_VOICE}
    assert "Strata updated" not in capsys.readouterr().out
    assert [row["result"] for row in _events("strata-update")] == ["not running"]


@pytest.mark.usefixtures("checkout")
def test_a_strata_update_is_reported_only_once_the_model_server_answers(
    called: list[tuple[str, ...]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A server that runs and does not answer is looked at once more, and then the update fails."""
    strata_calls = _strata_behind(tmp_path, monkeypatch)
    _answering(monkeypatch, fail=("ready", "strata"))

    assert cli.main(["update", "--apply"]) == 1

    asked = [a[4:] for a in called if "ready" in a]
    assert asked == [("strata",), ("voice",), ("strata",)]
    captured = capsys.readouterr()
    assert "Strata updated" not in captured.out
    assert "does not answer" in captured.err
    assert "the model server ran before the update and did not come back" in captured.err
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


class _Programs:
    """An installed checkout that runs its programs, and a release of other ones, not pulled yet."""

    def __init__(self, remote: Path, local: Path, site: Site) -> None:
        super().__init__()
        self.remote, self.local, self.site = remote, local, site
        self.old = self._release("programs")
        _git(local, "pull", "--ff-only")
        write_programs(local / "host-rs" / "target" / "release", self.old)
        self.new = self._release("other programs")

    def _release(self, change: str) -> str:
        write_sources(self.remote, change)
        _git(self.remote, "add", "host-rs", "cli-rs", "contracts", "LICENSE")
        _commit(self.remote, change)
        return hostprogram.digest(self.remote)

    def head(self) -> str:
        return _git(self.local, "log", "-1", "--format=%s")

    def runs(self) -> set[str]:
        release = self.local / "host-rs" / "target" / "release"
        return {hostprogram.built_from(release / name) for name in NAMES}


@pytest.fixture
def programs(
    checkout: tuple[Path, Path, str], called: list[tuple[str, ...]], site: Site
) -> _Programs:
    remote, local, _ = checkout
    del called  # which asks `site`
    return _Programs(remote, local, site)


def _with_cargo(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    program = tmp_path / "cargo"
    program.touch(0o755)
    monkeypatch.setattr(programbuilds, "cargo", lambda: str(program))


def test_an_update_brings_the_published_programs(
    programs: _Programs, called: list[tuple[str, ...]], capsys: pytest.CaptureFixture[str]
) -> None:
    programs.site.publish(programs.remote)
    assert cli.main(["update"]) == 0
    assert not programs.site.calls
    capsys.readouterr()

    assert cli.main(["update", "--apply"]) == 0

    said = capsys.readouterr().out
    assert said.index("getting the Rust programs") < said.index("updated ")
    assert programs.head() == "other programs"
    assert programs.runs() == {programs.new}
    assert programs.site.names() == ["curl", "curl", "curl", "gh"]
    assert _results() == ["available", "applied"]

    called.clear()
    assert cli.main(["update", "--apply"]) == 0
    assert "Rust" not in capsys.readouterr().out
    assert len(programs.site.calls) == 4


def test_an_update_without_a_newer_version_mends_a_damaged_program(
    programs: _Programs, capsys: pytest.CaptureFixture[str]
) -> None:
    programs.site.publish(programs.remote)
    assert cli.main(["update", "--apply"]) == 0
    damage(programs.local / "host-rs" / "target" / "release" / NAMES[1])
    programs.site.calls.clear()
    capsys.readouterr()

    assert cli.main(["update", "--apply"]) == 0

    assert "the Rust programs are ready" in capsys.readouterr().out
    assert "gh" in programs.site.names()
    assert not programbuilds.damaged(programs.local)


def test_a_build_of_an_older_jarvis_gets_its_sums(programs: _Programs) -> None:
    programs.site.publish(programs.remote)
    assert cli.main(["update", "--apply"]) == 0
    sums = programs.local / "host-rs" / "target" / "programs" / programs.new / "SHA256SUMS"
    sums.unlink()  # as one that updated with the code from before them leaves it
    assert cli.main(["update", "--apply"]) == 0
    assert sums.is_file()


def test_without_a_build_and_cargo_nothing_is_touched(
    programs: _Programs, called: list[tuple[str, ...]], capsys: pytest.CaptureFixture[str]
) -> None:
    for quiet in ([], ["--quiet"]):  # as the daily one does
        assert cli.main(["update", "--apply", *quiet]) == 1
        said = capsys.readouterr().err
        assert "Jarvis was not updated: no build of the Rust programs" in said
        assert "there is no Cargo" in said

    assert programs.head() == "programs"
    assert programs.runs() == {programs.old}
    assert not [args for args in called if "sync" in args or "systemctl" in args[0]]
    assert _results() == ["missing", "refused"] * 2  # the programs, and the update


def test_with_cargo_the_programs_are_built_before_the_update(
    programs: _Programs,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _with_cargo(monkeypatch, tmp_path)
    assert cli.main(["update", "--apply"]) == 0
    said = capsys.readouterr().out
    assert said.index("Building them with Cargo") < said.index("updated ")
    assert programs.runs() == {programs.new}


@pytest.mark.parametrize("slow", ["curl", "gh"])
def test_a_check_that_never_ends_leaves_the_work_to_cargo(
    programs: _Programs, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, slow: str
) -> None:
    _with_cargo(monkeypatch, tmp_path)
    programs.site.publish(programs.remote)
    programs.site.slow = slow
    assert cli.main(["update", "--apply"]) == 0
    assert programs.site.names()[-1] == "cargo"
    assert programs.runs() == {programs.new}


@pytest.mark.parametrize("fails", ["sync", "health"])
def test_a_rolled_back_update_runs_the_programs_of_before(
    programs: _Programs, monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    programs.site.publish(programs.remote)
    programs.site.broken.append(fails)
    used: list[str] = []
    use = programbuilds.use

    def watched(root: Path, digest: str, before: str) -> None:
        use(root, digest, before)
        used.append(digest)

    monkeypatch.setattr(programbuilds, "use", watched)

    assert cli.main(["update", "--apply"]) == 1

    assert used == [programs.new, programs.old]
    assert programs.head() == "programs"
    assert programs.runs() == {programs.old}
    assert _results() == ["rolled back"]
    programs.site.calls.clear()
    assert cli.main(["update", "--apply"]) == 0  # the new ones were kept
    assert programs.runs() == {programs.new}
    assert not programs.site.calls


def test_programs_that_cannot_be_put_in_place_roll_the_update_back(
    programs: _Programs, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    programs.site.publish(programs.remote)

    def full(_path: Path, _to: Path) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(programbuilds, "_link", full)
    assert cli.main(["update", "--apply"]) == 1
    assert "No space left" in capsys.readouterr().err
    assert programs.head() == "programs"
    assert programs.runs() == {programs.old}


def test_a_checkout_pulled_by_hand_gets_its_programs(
    programs: _Programs, capsys: pytest.CaptureFixture[str]
) -> None:
    _git(programs.local, "pull", "--ff-only")
    assert cli.main(["update", "--apply"]) == 1
    assert "are not the ones this version needs: no build" in capsys.readouterr().err
    assert _results() == ["up to date", "missing"]

    programs.site.publish(programs.remote)
    assert cli.main(["update", "--apply"]) == 0
    assert "the Rust programs are ready" in capsys.readouterr().out
    assert programs.runs() == {programs.new}


@pytest.mark.parametrize("error", [update.UpdateError("ran too long"), KeyboardInterrupt()])
def test_a_check_of_the_programs_that_breaks_off_is_said(
    programs: _Programs,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: BaseException,
) -> None:
    programs.site.publish(programs.remote)

    def ends(*_args: object, **_more: object) -> bool:
        raise error

    monkeypatch.setattr(update, "finish_host_programs", ends)
    assert cli.main(["update", "--apply"]) == 1
    assert (str(error) or "interrupted") in capsys.readouterr().err
    assert _results() == ["applied", "missing"]


@pytest.mark.parametrize(
    ("published", "with_cargo", "code"), [(True, False, 0), (False, True, 0), (False, False, 1)]
)
def test_an_older_jarvis_goes_back_when_the_programs_cannot_be_had(
    programs: _Programs,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    published: bool,
    with_cargo: bool,
    code: int,
) -> None:
    """One from before ADR 0077 pulls first, then runs this version's `health` for a minute."""
    _git(programs.local, "pull", "--ff-only")
    if published:
        programs.site.publish(programs.remote)
    if with_cargo:
        _with_cargo(monkeypatch, tmp_path)
    launch = cli.launch_for_update  # for Git; the others come from `site`
    audit = AuditLog(paths.audit_file())
    found = update.finish_host_programs(programs.local, launch, audit, quiet=True, hurry=True)
    assert found is not bool(code)
    assert "cargo" not in programs.site.names()
    assert (programs.runs() == {programs.new}) is published


def test_a_refused_build_is_in_the_audit_log_also_when_quiet(
    programs: _Programs,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _with_cargo(monkeypatch, tmp_path)
    programs.site.publish(programs.remote, **{"--source-ref": "refs/heads/x"})
    assert cli.main(["update", "--apply", "--quiet"]) == 0
    assert "the published build was refused" in capsys.readouterr().err
    assert _results() == ["refused", "applied"]


@pytest.mark.parametrize("there", [True, False])
def test_the_health_check_fails_without_the_programs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, there: bool
) -> None:
    """This is where an update by a Jarvis from before ADR 0077 learns of them."""
    asked: list[tuple[Path, bool]] = []

    def finish(root: Path, *_args: object, hurry: bool, **_more: object) -> bool:
        asked.append((root, hurry))
        return there

    def no_checks(_cfg: config.Config) -> tuple[list[object], list[str]]:
        return [], []

    def nothing(_cfg: config.Config) -> None:
        return None

    monkeypatch.setattr(update, "finish_host_programs", finish)
    monkeypatch.setattr(cli_doctor, "essential_checks", no_checks)
    monkeypatch.setattr(cli_doctor, "_write_service_files", nothing)
    monkeypatch.setattr(cli_setup, "systemctl", lambda *_: 0)
    monkeypatch.setattr(enginelink, "problem", lambda _path: "")
    monkeypatch.setattr(sys, "argv", ["-c", "health"])
    monkeypatch.chdir(tmp_path)
    assert cli.finish_update() == int(not there)
    assert asked == [(tmp_path, True)]


@pytest.mark.parametrize(
    ("mode", "refuses", "code"),
    [("local", False, 0), ("local", True, 1), ("remote", False, 0), ("backend", True, 0)],
)
def test_an_updated_jarvis_has_its_speech_process_wanted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, mode: str, refuses: bool, code: int
) -> None:
    """The unit is written and enabled by the new version, so an older one's update does it, too."""
    strata = {"mode": mode} | ({"url": "http://127.0.0.1:9000"} if mode == "remote" else {})
    config.save(config.Config.model_validate({"strata": strata}))
    installed.record(units=(services.JARVIS_UNIT,))
    told: list[tuple[str, ...]] = []

    def systemctl(*args: str) -> int:
        told.append(args)
        return int(refuses)

    monkeypatch.setattr(cli_setup, "systemctl", systemctl)
    monkeypatch.setattr(update, "finish_host_programs", lambda *_args, **_more: True)
    monkeypatch.setattr(cli_doctor, "essential_checks", lambda _cfg: ([], []))
    monkeypatch.setattr(cli_doctor, "_write_service_files", lambda _cfg: None)
    monkeypatch.setattr(enginelink, "problem", lambda _path: "")
    monkeypatch.setattr(sys, "argv", ["-c", "health"])
    monkeypatch.chdir(tmp_path)

    assert cli.finish_update() == code

    listens = mode != "backend"
    assert told == [("enable", services.SPEECH_UNIT)] * listens
    assert (services.unit_dir() / services.SPEECH_UNIT).is_file() is listens
    record = installed.read()
    assert record is not None
    assert (services.SPEECH_UNIT in record.units) is listens


@pytest.mark.parametrize("section", ["agent", "webchat"])
@pytest.mark.parametrize(
    ("said", "code"),
    [(f"protocol {enginelink.PROTOCOL}", 0), ("protocol 0", 1), ("", 1), (None, 1)],
)
def test_an_update_goes_back_when_the_engine_the_settings_name_is_for_another_version(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    *,
    said: str | None,
    code: int,
    section: str,
) -> None:
    """The update brings no program for a path of the user's own, and nothing answers without."""
    engine = tmp_path / enginelink.NAME
    if said is not None:
        words = f"{enginelink.NAME} 0.1.0 {said}"
        engine.write_text(f"#!/bin/sh\necho '{words}'\n", encoding="utf-8")
        engine.chmod(0o755)
    config.save(config.Config.model_validate({section: {"engine_program": str(engine)}}))
    real = enginelink.problem  # the other one's engine came with the update
    monkeypatch.setattr(enginelink, "problem", lambda path: real(path) if path == engine else "")
    monkeypatch.setattr(update, "finish_host_programs", lambda *_args, **_more: True)
    monkeypatch.setattr(cli_doctor, "essential_checks", lambda _cfg: ([], []))
    monkeypatch.setattr(cli_doctor, "_write_service_files", lambda _cfg: None)
    monkeypatch.setattr(cli_setup, "systemctl", lambda *_: 0)
    monkeypatch.setattr(sys, "argv", ["-c", "health"])
    monkeypatch.chdir(tmp_path)

    assert cli.finish_update() == code

    assert ("so Jarvis answers none of them" in "".join(capsys.readouterr())) is bool(code)


def test_the_updated_jarvis_checks_its_own_programs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[tuple[Path, bool]] = []

    def finish(
        root: Path, launch: update.Launch, audit: AuditLog, *, quiet: bool, hurry: bool
    ) -> bool:
        assert callable(launch)
        assert not hurry
        audit.record("host-programs", result="ready")
        asked.append((root, quiet))
        return not quiet

    monkeypatch.setattr(update, "finish_host_programs", finish)
    monkeypatch.chdir(tmp_path)
    for more, code in (([], 0), (["--quiet"], 1)):
        monkeypatch.setattr(sys, "argv", ["-c", "programs", *more])
        assert cli.finish_update() == code
    assert asked == [(tmp_path, False), (tmp_path, True)]
