"""How a case of `own-updates.json` or `stopped-updates.json` is put to the command.

A case is laid out as in `services_cases.py`, in a home with a real checkout of a made-up project
(`contracts/cases/checkout.sh`), which is one commit behind. `begin` is what happens there before
the update, as text for `sh`, and `at` what happens while the update runs a program: by its name,
what it is given and the how manyeth time. `systemctl.sh` stands in for systemd, `updated.sh` for
`uv` and the updated Jarvis, and `strata.sh` for Strata. `asked` may also turn the timer on or off.
`host-rs/services/tests/update.rs` puts the same cases to the library behind it.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, cast

import services_cases

from jarvis_host import services

if TYPE_CHECKING:
    from collections.abc import Callable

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
    case: Case,
    runs: dict[str, Case],
    command: Callable[[list[str]], subprocess.CompletedProcess[str]],
) -> Case:
    """Return what the update of `case` does, says and leaves behind, as `command` does it."""
    lay_out(home, case, runs)
    services_cases.stand_in(home, patch, case)
    patch.setenv("HOME", str(home))
    asked = case.get("asked", [])
    if "timer" in asked:
        patch.setenv("JARVIS_UPDATE_TIMER", "1")
        patch.setenv("JARVIS_UPDATE_UV", str(home / "bin/uv"))
    auto = next((word for word in asked if word in {"on", "off"}), None)
    words = ["update", *(["--apply"] if "apply" in asked else [])]
    words += [f"--auto={auto}"] if auto else []
    words += ["--quiet"] if "quiet" in asked else []
    with services_cases.others_hold(home, case):
        done = command(words)
    answer = {"code": done.returncode, "out": done.stdout, "err": done.stderr} | found(home)
    if auto is not None:
        settings = home / "config/jarvis-host/config.toml"
        answer["settings"] = settings.read_text(encoding="utf-8")
        answer["record"] = _record(home)
    return cast("Case", json.loads(json.dumps(answer).replace(str(home), services_cases.HOME)))
