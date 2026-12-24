"""How a case of `contracts/cases/strata-updates.json` is put to `strataupdate.py`.

A case is laid out as in `services_cases.py`. `answers` holds what each command of Strata prints,
by its first two words: an object, or its exit code with what goes to its output and its errors.
`does` lists what is asked for, step by step. A program works in the folder `works_in` meanwhile,
and nobody may enter those of `shut`. `host-rs/services/tests/strataupdate.rs` has the same Strata
and puts the same cases to the Rust version.
"""

import json
import os
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, cast

import services_cases

from jarvis import paths
from jarvis.audit import AuditLog
from jarvis_host import ramguard, services, strataupdate
from jarvis_host.update import UpdateError

if TYPE_CHECKING:
    from collections.abc import Mapping

    import pytest
    from services_cases import Case

    from jarvis.config import Config

STRATA = '[strata]\nhome = "{home}/strata"\ncomponents_parent = "{home}/data"\n'
OURS = ("STRATA_DATA_DIR", "XDG_DATA_HOME", "PIPEWIRE_REMOTE", "PULSE_SERVER")


class Stand:
    """Stands for the `strata` command."""

    def __init__(self, answers: dict[str, object], *, is_off: bool) -> None:
        """Answer each command as `answers` says, and one it does not name with `ok`."""
        super().__init__()
        self.answers = answers
        self.is_off = is_off
        self.calls: list[object] = []
        self.tested: list[object] = []

    def __call__(  # ruff: ignore[too-many-parameters] - as `update.Launch`
        self,
        args: tuple[str, ...],
        *,
        cwd: Path,
        timeout: float,
        env: Mapping[str, str],
        show: bool,
        abort_when: object = None,
    ) -> subprocess.CompletedProcess[str]:
        """Note the call and answer it.

        Raises:
            UpdateError: the case says that this command never ends.
        """
        del show, abort_when
        self.calls.append([list(args), str(cwd), timeout, {name: env[name] for name in OURS}])
        if "--model-config" in args:
            test = Path(args[args.index("--model-config") + 1])
            self.tested.append([oct(test.stat().st_mode & 0o777), json.loads(test.read_bytes())])
        found = self.answers.get(" ".join(args[1:3]), {"ok": True})
        if found == "slow":
            msg = "strata took too long"
            raise UpdateError(msg)
        if isinstance(found, list):
            code, out, err = cast("tuple[int, str, str]", tuple(cast("list[object]", found)))
            return subprocess.CompletedProcess(args, code, out, err)
        return subprocess.CompletedProcess(args, 0, f"a line\n{json.dumps(found)}\n", "")


def _notes(cfg: Config, strata: Stand) -> list[str]:
    try:
        return strataupdate.doctor_notes(cfg, strata, lambda: strata.is_off)
    except UpdateError as exc:
        return [f"note Strata update check failed: {exc}"]


def _step(cfg: Config, strata: Stand, step: list[object]) -> object:
    match step:
        case ["here"]:
            return strataupdate.installed(cfg)
        case ["check"]:
            versions = strataupdate.check(cfg, strata)
            return [versions.describe(), versions.behind]
        case ["note"]:
            return _notes(cfg, strata)
        case ["update"]:
            done = strataupdate.update(cfg, strata)
            return [done.engine, done.control, sorted(done.unproven), done.changed]
        case ["remove", *new]:
            names = frozenset(str(name) for name in new)
            return strataupdate.remove_old(cfg, strata, names)
        case ["room", str(where)]:
            return strataupdate.require_room(cfg, where)
        case _:
            raise AssertionError(step)


def _done(cfg: Config, strata: Stand, step: list[object]) -> object:
    try:
        return _step(cfg, strata, step)
    except strataupdate.NoRoomError as exc:
        return {"no room": str(exc)}
    except (strataupdate.StrataUpdateError, UpdateError) as exc:
        return {"failed": str(exc)}


def _left(home: Path) -> list[str]:
    """Return what is there of Strata and of Jarvis's own state."""
    found: list[str] = []
    for folder in ("data", "state"):
        for path in (home / folder).rglob("*"):
            ending = "@" if path.is_symlink() else "/" if path.is_dir() else ""
            found.append(str(path.relative_to(home)) + ending)
    return sorted(name for name in found if "audit.jsonl" not in name)


def _audited() -> list[object]:
    log = paths.audit_file()
    lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    events = [{k: v for k, v in json.loads(line).items() if k != "ts"} for line in lines]
    return [event for event in events if event["event"] == "ram_refused"]


def _lay_out(home: Path, patch: pytest.MonkeyPatch, case: Case) -> None:
    services_cases.stand_in(home, patch, case)
    patch.setenv("HOME", str(home))
    services_cases.lay_out(home, case, {})
    services_cases.write(home, "meminfo", f"MemAvailable: {case.get('free_kib', 64 << 20)} kB\n")
    patch.setattr(ramguard, "MEMINFO", home / "meminfo")
    patch.setattr(ramguard, "CGROUP_ROOT", home / "cgroup")
    user = f"user.slice/user-{os.getuid()}.slice/user@{os.getuid()}.service"
    held = f"cgroup/{user}/{services.STRATA_UNIT}/memory.stat"
    services_cases.write(home, held, f"anon {case.get('held', 0)}\n")
    if last := case.get("last"):
        AuditLog(paths.audit_file()).record("strata-update", result=last)


def answer(
    home: Path, patch: pytest.MonkeyPatch, output: pytest.CaptureFixture[str], case: Case
) -> Case:
    """Return what came of each step of `case`, what was called and said, and what is left."""
    _lay_out(home, patch, case)
    cfg = services_cases.settings(home, {"settings": STRATA + case.get("settings", "")})
    said = json.dumps(case.get("answers", {})).replace(services_cases.HOME, str(home))
    strata = Stand(json.loads(said), is_off=case.get("off", False))
    works = [
        subprocess.Popen(["/usr/bin/sleep", "60"], cwd=home / folder)
        for folder in case.get("works_in", [])
    ]
    shut = [home / folder for folder in case.get("shut", [])]
    output.readouterr()
    try:
        for folder in shut:
            folder.chmod(0)
        answers = [_done(cfg, strata, step) for step in case["does"]]
    finally:
        for folder in shut:
            folder.chmod(0o700)
        for program in works:
            program.kill()
            program.wait()
    unproven = home / "state/jarvis-host/strata-unproven.json"
    found = {
        "answers": answers,
        "calls": strata.calls,
        "tested": strata.tested,
        "warned": output.readouterr().err.splitlines(),
        "audited": _audited(),
        "unproven": json.loads(unproven.read_bytes()) if unproven.is_file() else None,
        "left": _left(home),
    }
    return cast("Case", json.loads(json.dumps(found).replace(str(home), services_cases.HOME)))
