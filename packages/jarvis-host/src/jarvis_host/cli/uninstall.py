"""`jarvisctl uninstall`: stop and remove what Jarvis installed; settings, data and models stay.

What goes is what the install record lists (`jarvis_host.installed`, ADR 0019): Jarvis's user units
by name, the environment the installer synced and the `jarvisctl` command link it made. An install
from before the record falls back on the names Jarvis installs under and the installer's default
checkout, each printed before it goes.

Nothing here deletes the settings, a model, a voice or the owner's data (memory, transcripts,
recordings, the audit log, keys), whatever is asked: the end of the command says where they are, for
a person to delete by hand. Never touched either: the source checkout, the workspace and Strata.
"""

import json
import re
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from jarvis import cliout, config, paths
from jarvis_host import installed, services, update
from jarvis_host.cli.units import RUNNING, reset_failed, systemctl, unit_state
from jarvis_host.pc.workspace import workspace_path
from jarvis_host.services import JARVIS_UNIT, SPEECH_UNIT, STRATA_UNIT

if TYPE_CHECKING:
    import argparse

# Stopped in this order: the timer before the update it starts, the voice before its model server.
UNITS = (update.TIMER, update.JOB, JARVIS_UNIT, SPEECH_UNIT, STRATA_UNIT)
CONFIRM = "yes"
# What `uv` and packages make at the top of an environment. Anything else there is somebody's own.
VENV_FOLDERS = frozenset({"bin", "lib", "lib64", "include", "share", "etc"})
VENV_FILES = frozenset(
    {"pyvenv.cfg", ".gitignore", ".lock", "CACHEDIR.TAG", "CMakeLists.txt", "COPYING"}
)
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


def _exists(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _config(notes: list[str]) -> config.Config | None:
    try:
        return config.load()
    except config.ConfigError as exc:
        notes.append(f"the config cannot be read ({exc}): the default model folder is assumed")
        return None


def _units(record: installed.Installed | None, notes: list[str]) -> list[str]:
    """Return Jarvis's units that are installed or running, from the record or the known names."""
    if record is None:
        candidates = list(UNITS)
    else:
        candidates = [unit for unit in UNITS if unit in record.units]
        notes.extend(
            f"the install record names {other!r}, not a unit Jarvis writes: left alone"
            for other in record.units
            if other not in UNITS
        )
    folder = services.unit_dir()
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
        or not (candidate / "pyvenv.cfg").is_file()
    ):
        notes.append(f"{candidate} is not a Python environment the installer made: left alone")
        return None
    return candidate


def _points_into(link: Path, folder: Path) -> bool:
    target = installed.real_place(link.parent / link.readlink())
    return folder.resolve() in target.parents


def _link(record: installed.Installed | None, notes: list[str]) -> Path | None:
    """Return the `jarvisctl` command link the installer made, if it still links into its venv."""
    if record is None or record.link is None or record.venv is None:
        found = installed.link_file()
        if found.is_symlink() and _points_into(found, default_checkout() / ".venv"):
            notes.append(
                f"{found} links to Jarvis, but the installer did not make it: delete it yourself"
            )
        return None
    link = record.link
    if not _exists(link):
        return None
    if not link.is_symlink() or not _points_into(link, record.venv):
        notes.append(f"{link} no longer links to Jarvis's environment: left alone")
        return None
    return link


def _owners(cfg: config.Config | None) -> list[tuple[str, Path]]:
    """Return what is always kept and where it is: settings, data and models."""
    models = cfg.data_dir if cfg is not None else paths.default_data_dir()
    kept = (
        ("your settings and skills", paths.config_dir()),
        ("your memory, transcripts, recordings, audit log and keys", paths.state_dir()),
        ("model and voice files", models.absolute()),
    )
    return [(what, path) for what, path in kept if _exists(path)]


def _read_record(notes: list[str]) -> installed.Installed | None:
    try:
        return installed.read()
    except installed.RecordError as exc:
        notes.append(f"{exc}; the known names are used instead")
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
        notes.append(f"this command runs from {sys.prefix}, which the installer did not make: kept")
    if (link := _link(record, notes)) is not None:
        plan.remove.append((link, "the jarvisctl command link"))
    plan.left = _owners(cfg)
    plan.keep = [(path, what) for what, path in plan.left]
    if cfg is not None and (workspace := workspace_path(cfg.files, Path.home())).is_dir():
        plan.keep.append((workspace, "the workspace, your files; Jarvis never removes it"))
    for checkout in dict.fromkeys(p.parent for p in (venv, default_checkout() / ".venv") if p):
        if (checkout / ".git").exists():
            plan.keep.append(
                (checkout, "the source checkout; delete it yourself when done with it")
            )
    if venv is not None and (why := _may_hold_own_files(venv, cfg)):
        notes.append(f"{venv} stays: {why}")
        return plan  # the record stays too, for a second run
    if venv is not None:
        plan.remove.append((venv, "Jarvis's Python environment"))
    if _exists(installed.record_file()):
        plan.remove.append((installed.record_file(), "the install record"))
    return plan


def _may_hold_own_files(venv: Path, cfg: config.Config | None) -> str:
    """Return why the owner's files may be in the environment, or "" when nothing says so."""
    if cfg is None:
        return "the config cannot be read, and it may name files in there"
    if why := _named_in(venv.resolve(), cfg):
        return why
    try:
        parts = sorted(venv.iterdir())
    except OSError as exc:
        return str(exc)
    for path in parts:
        usual = VENV_FOLDERS if path.is_dir() else VENV_FILES
        if not path.is_symlink() and path.name not in usual:
            return f"{path.name} in it is not of a Python environment"
    return ""


def _named_in(place: Path, cfg: config.Config) -> str:
    """Return why the settings or a run config may name something in `place`, or ""."""
    kept = (
        cfg.data_dir,
        workspace_path(cfg.files, Path.home()),
        paths.config_dir(),
        paths.state_dir(),
    )
    if any(path.resolve().is_relative_to(place) for path in kept):
        return "your files are in it"
    named: list[object] = [cfg.model_dump(mode="json")]
    for run in (cfg.strata.run_config, cfg.strata.coding_run_config):
        if run == Path():
            continue
        try:
            named.append(json.loads(run.read_text(encoding="utf-8")))
        except OSError, ValueError, RecursionError:
            return f"{run} cannot be read, and it may name files in there"
    if any(_names_a_part_of(place, value) for value in named):
        return "your files are in it"
    return ""


def _names_a_part_of(place: Path, value: object) -> bool:
    """Whether a text in `value`, settings or a run config, has the path of something in `place`."""
    return any(
        Path(part).resolve().is_relative_to(place)
        for text in services.texts_in(value)
        for part in (text, *re.split(r"[,=]", text))  # `--mmproj=/a`, `/a:0.5,/b:1`
        if part.startswith("/") and "\0" not in part
    )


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
    print(
        "Going by Jarvis's install record."
        if plan.recorded
        else "No install record (an older install): going by the names Jarvis installs under."
    )
    if plan.units:
        print("Stops and disables these user units:")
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
        print("Uninstalling never deletes these. Delete them by hand when you no longer want them:")
    for what, path in plan.left:
        print(f"  {path}  ({what})")


def _refused(args: argparse.Namespace) -> int | None:
    """Return the exit code when the owner did not say yes, or None to go on."""
    if args.yes:
        return None
    if cliout.agent_mode(asked=getattr(args, "agent", False)) or not sys.stdin.isatty():
        print(
            "jarvis: uninstall asks for a typed yes at a terminal; add --yes to go on without it",
            file=sys.stderr,
        )
        return 2
    try:
        typed = input(f'Type "{CONFIRM}" to uninstall: ')
    except EOFError:
        typed = ""
    if typed.strip().lower() != CONFIRM:
        print("Nothing was removed.")
        return 1
    return None


def _delete(path: Path) -> None:
    if path.is_symlink() or not path.is_dir():
        path.unlink(missing_ok=True)
    else:
        shutil.rmtree(path)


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
            failed.append({"what": unit, "why": "systemd could not stop it; nothing was removed"})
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
            _delete(path)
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
        print(
            f"jarvis: there is no {' or '.join(old)} any more: uninstalling never deletes your "
            "settings, data or models, so delete them by hand. Nothing was removed.",
            file=sys.stderr,
        )
        return 2
    plan = build_plan()
    answer = _answer(plan)
    args.uninstall_answer = answer
    _print_plan(plan)
    if not plan.units and not plan.remove:
        print("Nothing of Jarvis is installed here; nothing was removed.")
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
