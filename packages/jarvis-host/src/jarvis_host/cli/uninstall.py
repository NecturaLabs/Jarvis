"""`jarvisctl uninstall`: stop and remove what Jarvis installed; settings, data and models stay.

What goes is what the install record lists (`jarvis_host.installed`, ADR 0019): Jarvis's user units
by name, the environment the installer synced and the `jarvisctl` command link it made. An install
from before the record falls back on the names Jarvis installs under and the installer's default
checkout, each printed before it goes. A unit of such a name that Jarvis did not write stays.

The environment goes only when all that is in it came with Jarvis. A file that no package lists,
that Python did not compile and that `uv` does not make is somebody's own, and then all of it stays.
That is looked at before anything is stopped and once more right before it goes.

Nothing here deletes the settings, a model, a voice or the owner's data (memory, transcripts,
recordings, the audit log, keys), whatever is asked: the end of the command says where they are, for
a person to delete by hand. Never touched either: the source checkout, the workspace and Strata.
"""

import csv
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from jarvis import cliout, config, contract, paths
from jarvis_host import installed, services, unfinished, update
from jarvis_host.cli.units import RUNNING, reset_failed, systemctl, unit_state
from jarvis_host.pc.workspace import workspace_path
from jarvis_host.services import JARVIS_UNIT, SPEECH_UNIT, STRATA_UNIT, said

if TYPE_CHECKING:
    import argparse

# Stopped in this order: the timer before the update it starts, the voice before its model server.
UNITS = (update.TIMER, update.JOB, JARVIS_UNIT, SPEECH_UNIT, STRATA_UNIT)
CONFIRM = "yes"
VENV_MARK = "pyvenv.cfg"  # what makes a folder a Python environment
# What `uv` makes in an environment, beside the files of the packages.
UV_FILE = re.compile(contract.SERVICES["uv_files"])
# Options of earlier releases that deleted these (`contracts/jarvisctl.json` has them hidden).
OLD_OPTIONS = ("config", "data", "models")


def default_checkout() -> Path:
    """Return the installer's default checkout (install.sh)."""
    return paths.state_dir() / "checkout"


@dataclass(slots=True)
class Plan:
    """What an uninstall stops, removes and keeps, and why."""

    recorded: bool  # the install record lists what goes; else the known names do
    units: list[str] = field(default_factory=list[str])
    remove: list[tuple[Path, str]] = field(default_factory=list[tuple[Path, str]])
    keep: list[tuple[Path, str]] = field(default_factory=list[tuple[Path, str]])
    notes: list[str] = field(default_factory=list[str])
    left: list[tuple[str, Path]] = field(default_factory=list[tuple[str, Path]])  # the last lines
    venv: Path | None = None  # when it goes
    link: tuple[Path, Path] | None = None  # when it goes, with the environment it must lead into


def _unseen(path: Path) -> OSError | None:
    """Return why nobody can tell whether something is at `path`, as its folder may be shut."""
    try:
        path.lstat()
    except FileNotFoundError, NotADirectoryError:
        return None
    except OSError as exc:
        return exc
    return None


def _exists(path: Path) -> bool:
    """Return whether something is at `path`; what cannot be looked at is not gone."""
    return os.path.lexists(path) or _unseen(path) is not None


def _config(notes: list[str]) -> config.Config | None:
    try:
        return config.load()
    except config.ConfigError as exc:
        notes.append(said("gone_no_settings", why=exc))
        return None


def _units(record: installed.Installed | None, notes: list[str]) -> list[str]:
    """Return Jarvis's units that are installed or running, from the record or the known names."""
    if record is None:
        candidates = list(UNITS)
    else:
        candidates = [unit for unit in UNITS if unit in record.units]
        notes.extend(
            said("gone_other_unit", unit=repr(other))
            for other in record.units
            if other not in UNITS
        )
    folder = services.unit_dir()
    if record is None:  # only the name says so, and somebody may have a service of that name
        others = [
            unit for unit in candidates if _exists(folder / unit) and not services.is_ours(unit)
        ]
        notes.extend(said("gone_unit_of_user", path=folder / unit) for unit in others)
        candidates = [unit for unit in candidates if unit not in others]
    return [
        unit
        for unit in candidates
        if _exists(folder / unit) or unit_state(unit) in RUNNING | {"failed"}
    ]


def _venv(record: installed.Installed | None, notes: list[str]) -> Path | None:
    """Return the environment the installer made, if it is there and is one."""
    candidate = default_checkout() / ".venv" if record is None else record.venv
    if candidate is None or not _exists(candidate):
        return None
    if (
        candidate.is_symlink()
        or candidate.name != ".venv"
        # One that cannot be looked at stays, and the record with it.
        or not (_unseen(candidate / VENV_MARK) or (candidate / VENV_MARK).is_file())
    ):
        notes.append(said("gone_no_venv", path=candidate))
        return None
    return candidate


def _raise(error: OSError) -> None:
    raise error


def _of_packages(venv: Path) -> set[str]:
    """Return the files in `venv` that its packages list as theirs, as they are named from there.

    A list that cannot be read raises `OSError` or `ValueError`.
    """
    found: set[str] = set()
    for packages in venv.glob("lib/python3*/site-packages"):
        place = packages.relative_to(venv)
        for package in packages.iterdir():  # `glob` would pass over a folder it cannot read
            listed = package / "RECORD"
            if package.name.endswith(".dist-info") and os.path.lexists(listed):
                with listed.open(encoding="utf-8", newline="") as rows:
                    names = [row[0] for row in csv.reader(rows) if row]
                found.update(os.path.normpath(place / name) for name in names)
    return found


def _is_ours(name: str, packaged: set[str]) -> bool:
    return name in packaged or name.endswith(".pyc") or UV_FILE.fullmatch(name) is not None


def _why_it_stays(venv: Path) -> str:
    """Return why the environment `venv` must not go, or "" when all that is in it is Jarvis's.

    No link in it is followed. One that nothing lists is somebody's own, too.
    """
    if (hidden := _unseen(venv / VENV_MARK)) and not venv.is_symlink():
        return said("venv_unread", why=hidden)
    if venv.is_symlink() or not (venv / VENV_MARK).is_file():
        return said("venv_changed")
    try:
        packaged = _of_packages(venv)
        for folder, folders, files in venv.walk(on_error=_raise):
            folders.sort()  # so that the same file is named each time
            for file in sorted(files):
                name = str((folder / file).relative_to(venv))
                if not _is_ours(name, packaged):
                    return said("venv_own_file", file=repr(name))
    except (OSError, ValueError, csv.Error) as exc:
        return said("venv_unread", why=exc)
    return ""


def _delete_environment(venv: Path) -> None:
    """Delete what is Jarvis's in `venv`, and then the folders that are empty.

    So a file that somebody puts there meanwhile stays, with its folder. `pyvenv.cfg` goes last, and
    only when nothing else is left: without it a second run would not know what this is.

    Raises:
        OSError: something in it is somebody's own, or cannot be deleted.
    """
    if why := _why_it_stays(venv):
        raise OSError(why)
    packaged = _of_packages(venv)
    for folder, _folders, files in venv.walk(top_down=False, on_error=_raise):
        for path in [folder / file for file in sorted(files)]:
            name = str(path.relative_to(venv))
            if name != VENV_MARK and _is_ours(name, packaged):
                path.unlink()
        if folder != venv:
            folder.rmdir()
    if [path.name for path in venv.iterdir()] != [VENV_MARK]:
        raise OSError(said("venv_filled"))
    (venv / VENV_MARK).unlink()
    venv.rmdir()


def _points_into(link: Path, folder: Path) -> bool:
    target = installed.real_place(link.parent / link.readlink())
    return folder.resolve() in target.parents


def _link(record: installed.Installed | None, notes: list[str]) -> Path | None:
    """Return the `jarvisctl` command link the installer made, if it still links into its venv."""
    if record is None or record.link is None or record.venv is None:
        found = installed.link_file()
        if found.is_symlink() and _points_into(found, default_checkout() / ".venv"):
            notes.append(said("gone_link_of_user", path=found))
        return None
    link = record.link
    if not _exists(link):
        return None
    if not link.is_symlink() or not _points_into(link, record.venv):
        notes.append(said("gone_link_elsewhere", path=link))
        return None
    return link


def _owners(cfg: config.Config | None) -> list[tuple[str, Path]]:
    """Return what is always kept and where it is: settings, data and models."""
    models = cfg.data_dir if cfg is not None else paths.default_data_dir()
    kept = (
        (said("keeps_config"), paths.config_dir()),
        (said("keeps_state"), paths.state_dir()),
        (said("keeps_models"), models.absolute()),
    )
    return [(what, path) for what, path in kept if _exists(path)]


def _read_record(notes: list[str]) -> installed.Installed | None:
    try:
        return installed.read()
    except installed.RecordError as exc:
        notes.append(said("gone_no_record", why=exc))
        return None


def build_plan() -> Plan:
    """Return what `jarvisctl uninstall` stops, removes and keeps."""
    notes: list[str] = []
    record = _read_record(notes)
    plan = Plan(recorded=record is not None, notes=notes)
    cfg = _config(notes)
    plan.units = _units(record, notes)
    unit_files = [(services.unit_dir() / unit, f"unit {unit}") for unit in plan.units]
    plan.remove = [(path, what) for path, what in unit_files if _exists(path)]
    venv = _venv(record, notes)
    if Path(sys.prefix).name == ".venv" and venv != Path(sys.prefix):
        notes.append(said("gone_runs_from", path=sys.prefix))
    if (link := _link(record, notes)) is not None and record is not None and record.venv:
        plan.link = (link, record.venv)
        plan.remove.append((link, "the jarvisctl command link"))
    plan.left = _owners(cfg)
    plan.keep = [(path, what) for what, path in plan.left]
    if cfg is not None and (workspace := workspace_path(cfg.files, Path.home())).is_dir():
        plan.keep.append((workspace, said("keeps_workspace")))
    for checkout in dict.fromkeys(p.parent for p in (venv, default_checkout() / ".venv") if p):
        if _exists(checkout / ".git"):
            plan.keep.append((checkout, said("keeps_checkout")))
    if venv is not None and (why := _why_it_stays(venv)):
        notes.append(said("gone_venv_stays", path=venv, why=why))
        return plan  # the record stays too, for a second run
    if venv is not None:
        plan.venv = venv
        plan.remove.append((venv, "Jarvis's Python environment"))
    if _exists(unfinished.file()):
        plan.remove.append((unfinished.file(), said("gone_note")))
    if _exists(installed.record_file()):
        plan.remove.append((installed.record_file(), "the install record"))
    return plan


def _answer(plan: Plan) -> dict[str, object]:
    return {
        "recorded": plan.recorded,
        "units": plan.units,
        "remove": [{"path": str(path), "what": what} for path, what in plan.remove],
        "keep": [{"path": str(path), "why": why} for path, why in plan.keep],
        "notes": plan.notes,
        "done": False,
        "stopped": [],
        "removed": [],
        "failed": [],
    }


def _print_plan(plan: Plan) -> None:
    print(said("gone_by_record" if plan.recorded else "gone_by_name"))
    if plan.units:
        print(said("gone_units"))
        for unit in plan.units:
            print(f"  {unit}")
    if plan.remove:
        print("Removes:")
        for path, what in plan.remove:
            print(f"  {path}  ({what})")
    if plan.keep:
        print("Keeps:")
        for path, why in plan.keep:
            print(f"  {path}  ({why})")
    for note in plan.notes:
        print(cliout.note(note))


def _print_left(plan: Plan) -> None:
    """Say where the settings, the data and the models are, which only a person deletes."""
    if plan.left:
        print(said("gone_left"))
    for what, path in plan.left:
        print(f"  {path}  ({what})")


def _refused(args: argparse.Namespace) -> int | None:
    """Return the exit code when the owner did not say yes, or None to go on."""
    if args.yes:
        return None
    if cliout.agent_mode(asked=getattr(args, "agent", False)) or not sys.stdin.isatty():
        print(f"jarvis: {said('gone_ask')}", file=sys.stderr)
        return 2
    try:
        typed = input(said("gone_question", word=CONFIRM))
    except EOFError:
        typed = ""
    if typed.strip().lower() != CONFIRM:
        print("Nothing was removed.")
        return 1
    return None


def _delete(path: Path, plan: Plan) -> None:
    """Delete one thing of the plan; what was put in its place since the plan was made stays.

    Raises:
        OSError: it is no longer what the plan says, or cannot be deleted.
    """
    if path == plan.venv:
        _delete_environment(path)
    elif plan.link and path == plan.link[0] and _exists(path):
        if not path.is_symlink() or not _points_into(*plan.link):
            raise OSError(said("link_changed"))
        path.unlink()
    else:
        path.unlink(missing_ok=True)


def _run(plan: Plan, answer: dict[str, object]) -> list[dict[str, str]]:
    """Stop the units, then remove what the plan lists; return what failed."""
    stopped: list[str] = []
    removed: list[str] = []
    failed: list[dict[str, str]] = []
    answer |= {"stopped": stopped, "removed": removed, "failed": failed}
    folder = services.unit_dir()
    for unit in plan.units:
        verb = ("disable", "--now") if _exists(folder / unit) else ("stop",)
        if systemctl(*verb, unit):
            failed.append({"what": unit, "why": said("gone_unstopped")})
        else:
            stopped.append(unit)
            print(cliout.check(f"stopped {unit}", ok=True))
    if failed:
        return failed
    reset_failed(*plan.units)
    for path, what in plan.remove:
        if path == installed.record_file() and failed:
            continue  # kept, so a second run knows what is left
        try:
            _delete(path, plan)
        except OSError as exc:
            failed.append({"what": str(path), "why": str(exc)})
            continue
        removed.append(str(path))
        print(cliout.check(f"removed {what}: {path}", ok=True))
    if plan.units:
        systemctl("daemon-reload")
    return failed


def cmd_uninstall(args: argparse.Namespace) -> int:
    """Remove what Jarvis installed, once the owner typed yes (or gave `--yes`)."""
    if old := [
        f"--remove-{what}" for what in OLD_OPTIONS if getattr(args, f"remove_{what}", False)
    ]:
        print(f"jarvis: {said('gone_old_option', options=' or '.join(old))}", file=sys.stderr)
        return 2
    plan = build_plan()
    answer = _answer(plan)
    args.uninstall_answer = answer
    _print_plan(plan)
    if not plan.units and not plan.remove:
        print(said("gone_nothing"))
        _print_left(plan)
        answer["done"] = True
        return 0
    if (code := _refused(args)) is not None:
        return code
    failed = _run(plan, answer)
    for item in failed:
        print(cliout.check(f"could not remove {item['what']}", item["why"], ok=False))
    answer["done"] = not failed
    if failed:
        return 1
    print("Jarvis is uninstalled.")
    _print_left(plan)
    return 0
