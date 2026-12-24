"""How a case of `own-updates.json` or `stopped-updates.json` is put to `update.py`.

A case is laid out as in `services_cases.py`, in a home with a real checkout of a made-up project
(`contracts/cases/checkout.sh`), which is one commit behind. `begin` is what happens there before
the update, as text for `sh`, and `at` what happens while the update runs a program: by its name,
what it is given and the how manyeth time. `systemctl.sh` stands in for systemd, `updated.sh` for
`uv` and the updated Jarvis, and `strata.sh` for Strata. `asked` may also turn the timer on or off,
or ask for the lines of `jarvisctl doctor`. `host-rs/services/tests/update.rs` puts the same cases
to Rust.
"""

import json
import os
import shutil
import subprocess
import sys
from argparse import Namespace
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import services_cases

from jarvis import config
from jarvis_host import cli, ramguard, services, update

if TYPE_CHECKING:
    import pytest
    from services_cases import Case

SCRIPTS = Path(__file__).resolve().parent.parent / "contracts" / "cases"
GIT = shutil.which("git") or "/usr/bin/git"


def _program(home: Path, name: str, script: str) -> None:
    services_cases.write(home, name, (SCRIPTS / script).read_text(encoding="utf-8"))
    (home / name).chmod(0o755)


def lay_out(home: Path, case: Case, runs: dict[str, Case]) -> None:
    """Make the home of `case`, with its checkout and its services."""
    services_cases.lay_out(home, case, runs)
    settings = '[update]\nbranch = "main"\n' + case.get("settings", "")
    services_cases.write(home, "config/jarvis-host/config.toml", settings)
    services_cases.write(home, "units/", "")
    services_cases.write(home, "calls", "")
    for unit, state in case.get("units", {}).items():
        services_cases.write(home, f"units/{unit}", f"{state}\n")
        services_cases.write(home, f"config/systemd/user/{unit}", "[Unit]\n")
    services_cases.write(home, f"units/{services.JARVIS_UNIT}.wants", f"{services.STRATA_UNIT}\n")
    free = case.get("free_kib", 64 << 20)
    services_cases.write(home, "meminfo", f"MemTotal: 1 kB\nMemAvailable: {free} kB\n")
    _program(home, "bin/systemctl", "systemctl.sh")
    _program(home, "bin/uv", "updated.sh")
    services_cases.write(home, "jarvis/.venv/bin/", "")
    _program(home, "jarvis/host-rs/target/release/jarvis-ctl", "updated.sh")
    _program(home, "strata-home/terminal/current/bin/strata", "strata.sh")
    (home / "bin/git").symlink_to(GIT)
    for call, does in case.get("at", {}).items():
        services_cases.write(home, f"at/{call.replace(' ', '_')}", does)
    services_cases.write(home, "begin", case.get("begin", ""))
    subprocess.run(["/bin/sh", str(SCRIPTS / "checkout.sh"), str(home)], check=True)
    if case.get("without"):
        (home / case["without"]).unlink()


def _launch(home: Path) -> update.Launch:
    """Return the real launcher, which starts the script where `systemctl` is asked for."""
    stand_in = shutil.copy(home / "bin/systemctl", home / "bin/stand_in.sh")

    def launch(args: tuple[str, ...], **how: Any) -> update.Finished:  # ruff: ignore[any-type] - as `update.Launch`
        if args[0] == "systemctl":
            args = (str(stand_in), *args[1:])
        return cli.launch_for_update(args, **how)

    return launch


def _audited(home: Path) -> list[Case]:
    try:
        lines = (home / "state/jarvis-host/audit.jsonl").read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    return [{key: v for key, v in json.loads(line).items() if key != "ts"} for line in lines]


def _left(home: Path) -> dict[str, str]:
    """Return the files of the services with their rights, and which units run."""
    found = {}
    for folder in ("config/systemd/user", "config/jarvis-host"):
        for path in (home / folder).glob("*"):
            if path.is_file() and path.name not in {"config.toml", ".config.toml.lock"}:
                rights = path.stat().st_mode & 0o777
                name = str(path.relative_to(home))
                found[name] = f"{rights:o} {path.read_text(encoding='utf-8')}"
    for path in (home / "units").glob("*.service"):
        found[path.name] = path.read_text(encoding="utf-8").strip()
    return dict(sorted(found.items()))


def _record(home: Path) -> list[str]:
    """Return the units that an uninstall removes, by the record of the install."""
    record = home / "state/jarvis-host/installed.json"
    return json.loads(record.read_bytes())["units"] if record.is_file() else []


def found(home: Path) -> Case:
    """Return what was run and written down in `home`, and what is there now."""
    head = subprocess.run(
        [GIT, "rev-parse", "HEAD"],
        cwd=home / "jarvis",
        env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        capture_output=True,
        text=True,
        check=False,  # one case has no checkout
    )
    return {
        "calls": (home / "calls").read_text(encoding="utf-8").splitlines(),
        "audited": _audited(home),
        "left": _left(home),
        "head": head.stdout.strip()[:12] if not head.returncode else "",
        "marker": (home / "jarvis/marker").read_text(encoding="utf-8"),
    }


def answer(
    home: Path,
    patch: pytest.MonkeyPatch,
    output: pytest.CaptureFixture[str],
    case: Case,
    runs: dict[str, Case],
) -> Case:
    """Return what the update of `case` does, says and leaves behind."""
    lay_out(home, case, runs)
    services_cases.stand_in(home, patch, case)
    patch.setenv("HOME", str(home))
    patch.setattr(sys, "prefix", str(home / "jarvis/.venv"))
    patch.setattr(ramguard, "MEMINFO", home / "meminfo")
    patch.setattr(ramguard, "CGROUP_ROOT", home / "cgroup")
    asked = case.get("asked", [])
    if "timer" in asked:
        patch.setenv(update.TIMER_ENV, "1")
        patch.setenv(update.UV_ENV, str(home / "bin/uv"))
    given = Namespace(apply="apply" in asked, quiet="quiet" in asked, auto=None)
    given.auto = next((word for word in asked if word in {"on", "off"}), None)
    output.readouterr()
    with services_cases.others_hold(home, patch, case):
        if "doctor" in asked:
            print(*update.doctor_notes(config.load(), _launch(home)), sep="\n")
            code = 0
        else:
            code = update.command(given, _launch(home))
    said = output.readouterr()
    answer = {"code": code, "out": said.out, "err": said.err} | found(home)
    if given.auto is not None:
        settings = home / "config/jarvis-host/config.toml"
        answer["settings"] = settings.read_text(encoding="utf-8")
        answer["record"] = _record(home)
    return cast("Case", json.loads(json.dumps(answer).replace(str(home), services_cases.HOME)))
