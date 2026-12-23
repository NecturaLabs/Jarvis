"""How a case of `contracts/cases/lifecycle.json` is put to `cli/lifecycle.py`.

A case is laid out as in `services_cases.py`, and says which state each unit is in, how much memory
is free and who else holds a lock. `contracts/cases/systemctl.sh` stands in for `systemctl`.
`host-rs/services/tests/lifecycle.rs` puts the same cases to the Rust version.
"""

import argparse
import fcntl
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest
import services_cases

from jarvis import paths
from jarvis_host import modes, ramguard, services
from jarvis_host.cli import lifecycle

if TYPE_CHECKING:
    from services_cases import Case

STAND_IN = Path(__file__).resolve().parent.parent / "contracts" / "cases" / "systemctl.sh"
COMMANDS = {
    "start": lifecycle.cmd_start,
    "stop": lifecycle.cmd_stop,
    "restart": lifecycle.cmd_restart,
}


def fake_systemctl(home: Path, patch: pytest.MonkeyPatch) -> None:
    """Have the script answer each call of `systemctl`; a call of anything else fails the test."""
    script = Path(shutil.copy(STAND_IN, home / "bin/stand_in.sh"))
    real = subprocess.run

    def run(args: list[str], **how: Any) -> subprocess.CompletedProcess[Any]:  # ruff: ignore[any-type] - as `subprocess.run`
        if args[0] != "systemctl":
            pytest.fail(f"a command that no case has: {args}")
        return real([str(script), *args[1:]], **how)

    patch.setattr(subprocess, "run", run)


def _names(home: Path) -> list[str]:
    """Return the files Jarvis has in its folders."""
    found = [path for name in ("config", "state") for path in (home / name).rglob("*")]
    return sorted(str(path.relative_to(home)) for path in found if not path.is_dir())


def _audited(home: Path) -> list[Case]:
    """Return what the audit log holds, without when."""
    try:
        lines = (home / "state/jarvis-host/audit.jsonl").read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    return [{key: v for key, v in json.loads(line).items() if key != "ts"} for line in lines]


def answer(
    home: Path,
    patch: pytest.MonkeyPatch,
    output: pytest.CaptureFixture[str],
    case: Case,
    runs: dict[str, Case],
) -> Case:
    """Return what the command of `case` does, says and leaves behind."""
    services_cases.stand_in(home, patch, case)
    if case.get("sandbox"):
        patch.setattr(paths, "_selected", [paths.SANDBOX])
    services_cases.lay_out(home, case, runs)
    settings = case.get("settings", "").replace(services_cases.HOME, str(home))
    services_cases.write(home, "config/jarvis-host/config.toml", settings)
    for unit, state in case.get("units", {}).items():
        services_cases.write(home, f"units/{unit}", f"{state}\n")
    services_cases.write(home, "units/", "")
    services_cases.write(home, "bin/", "")
    fake_systemctl(home, patch)
    free = case.get("free_kib", 64 << 20)
    services_cases.write(home, "meminfo", f"MemTotal: 1 kB\nMemAvailable: {free} kB\n")
    user = f"user.slice/user-{os.getuid()}.slice/user@{os.getuid()}.service"
    held = f"cgroup/{user}/background.slice/{services.STRATA_UNIT}/memory.stat"
    services_cases.write(home, held, f"file 5\nanon {case.get('held', 0)}\n")
    patch.setattr(ramguard, "MEMINFO", home / "meminfo")
    patch.setattr(ramguard, "CGROUP_ROOT", home / "cgroup")
    if case.get("served"):  # what an earlier `setup` or `restart` wrote
        cfg = modes.effective(services_cases.settings(home, case), modes.current())
        services.write_strata_profile(cfg)
        services.write_strata_unit(cfg, services.key_file(cfg))
    held_lock = None
    if case.get("answering"):
        services_cases.write(home, "state/jarvis-host/mode-answering.lock", "")
        held_lock = (home / "state/jarvis-host/mode-answering.lock").open(encoding="utf-8")
        fcntl.flock(held_lock, fcntl.LOCK_SH)
    output.readouterr()
    try:
        with services_cases.others_hold(home, patch, case):
            code = COMMANDS[case["command"]](argparse.Namespace())
    except SystemExit as exc:
        code = exc.code
    finally:
        if held_lock is not None:
            held_lock.close()
    said = output.readouterr()
    calls = home / "calls"
    found = {
        "code": code,
        "out": said.out,
        "err": said.err,
        "calls": calls.read_text(encoding="utf-8").splitlines() if calls.exists() else [],
        "audited": _audited(home),
        "files": _names(home),
    }
    return cast("Case", json.loads(json.dumps(found).replace(str(home), services_cases.HOME)))
