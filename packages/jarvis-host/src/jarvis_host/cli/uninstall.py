"""`jarvisctl uninstall`: stop and remove what Jarvis installed; your data stays unless asked.

What goes is what the install record lists (`jarvis_host.installed`, ADR 0019): Jarvis's user
units by
name, the environment the installer synced and the `jarvisctl` command link it made. An install from
before the record falls back on the names Jarvis installs under and the installer's default
checkout, each printed before it goes. The config, the state (memory, transcripts, the audit log,
keys) and the model files go only with their own flag. Never touched: the source checkout, the
workspace, Strata and its model, the speech and voice models the config names by path, and
anything else Jarvis did not make.
"""

import os
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from jarvis import cliout, config, paths
from jarvis_host import installed, services, update
from jarvis_host.cli.units import RUNNING, reset_failed, systemctl, unit_state
from jarvis_host.pc.workspace import workspace_path
from jarvis_host.plugins import PLUGINS_DIR
from jarvis_host.services import JARVIS_UNIT, SPEECH_UNIT, STRATA_UNIT, said

if TYPE_CHECKING:
    import argparse

# Stopped in this order: the timer before the update it starts, the voice before its model server.
UNITS = (update.TIMER, update.JOB, JARVIS_UNIT, SPEECH_UNIT, STRATA_UNIT)
# What Jarvis keeps in a model folder that is not its own (`data_dir` set to a shared folder):
# the wake, VAD and voice files, plugins, the Azure helper, the singer and the speech test set.
MODEL_ENTRIES = ("wake", "vad", "voices", PLUGINS_DIR, "azure-wake", "sing", "speech-test")
CONFIRM = "yes"


def default_checkout() -> Path:
    """Return the installer's default checkout (install.sh)."""
    return paths.state_dir() / "checkout"


def default_models() -> tuple[Path, ...]:
    """Return the model folders that are Jarvis's own by where they are (default, installer's)."""
    return paths.default_data_dir(), paths.state_dir() / "models"


@dataclass(slots=True)
class Plan:
    """What an uninstall stops, removes and keeps, and why."""

    recorded: bool  # the install record lists what goes; else the known names do
    clear_state: bool = False  # `--remove-data`: the state folder goes too once it is empty
    units: list[str] = field(default_factory=list[str])
    remove: list[tuple[Path, str]] = field(default_factory=list[tuple[Path, str]])
    keep: list[tuple[Path, str]] = field(default_factory=list[tuple[Path, str]])
    notes: list[str] = field(default_factory=list[str])


def _exists(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _within(folder: Path, protected: list[Path]) -> list[Path]:
    """Return what to remove for `folder`: itself, or what in it holds nothing `protected`."""
    if not _exists(folder):
        return []
    # Reached through a link, it holds files that are protected by their real path. Where it is a
    # link itself, only the link would go.
    names = (folder, folder.parent.resolve() / folder.name)
    inside = [p for p in protected if any(p == name or name in p.parents for name in names)]
    if not inside:
        return [folder]
    if any(name in inside for name in names) or folder.is_symlink() or not folder.is_dir():
        return []
    return [found for child in sorted(folder.iterdir()) for found in _within(child, inside)]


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
        notes.append(said("gone_no_venv", path=candidate))
        return None
    return candidate


def _points_into(link: Path, folder: Path) -> bool:
    target = Path(os.path.normpath(link.parent / link.readlink()))
    return folder in target.parents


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


def _served_files(cfg: config.Config, notes: list[str]) -> list[Path] | None:
    """Return all that both run configs name, or None, with a note, when one cannot be read.

    A model is more than one file (its pack, its picture model), and coding mode may have its own.
    A run config of a model that another computer serves now still names files of the owner.
    """
    named: list[Path] = []
    unread = False
    for path in dict.fromkeys((cfg.strata.run_config, cfg.strata.coding_run_config)):
        if path == Path():
            continue
        strata = cfg.strata.model_copy(update={"mode": "local", "run_config": path})
        try:
            run = services.read_run_config(cfg.model_copy(update={"strata": strata}))
        except services.StrataSetupError as exc:
            notes.append(str(exc))
            unread = True
        else:
            named += map(Path, sorted(services.paths_in(run.data)))
    return None if unread else named


def _owner_files(cfg: config.Config | None) -> list[Path]:
    """Return what the config names that Jarvis never made: Strata and the owner's models."""
    if cfg is None:
        return []
    named = [
        workspace_path(cfg.files, Path.home()),
        cfg.strata.home,
        cfg.strata.run_config,
        cfg.strata.coding_run_config,
        Path(cfg.audio.transcribe_model),
        Path(cfg.audio.azure_keyword_model),
        *(path for voice in cfg.audio.rvc.voices.values() for path in (voice.model, voice.index)),
    ]
    return [path for path in named if path.is_absolute()]


def _both_ways(paths_: list[Path]) -> list[Path]:
    """Return the paths as written and with links followed."""
    return list(dict.fromkeys([*(p.absolute() for p in paths_), *(p.resolve() for p in paths_)]))


def _protected(
    cfg: config.Config | None, record: installed.Installed | None, served: list[Path]
) -> list[Path]:
    """Return what no removal reaches: `served` are the files of the models."""
    found = [installed.record_file(), default_checkout(), *_owner_files(cfg), *served]
    if record is not None and record.venv is not None:
        found.append(record.venv.parent)
    if Path(sys.prefix).name == ".venv":
        found.append(Path(sys.prefix).parent)  # the checkout this command runs from
    return _both_ways(found)


@dataclass(frozen=True, slots=True)
class _Folder:
    """A folder of the owner's data, removed only with its flag."""

    flag: bool
    path: Path
    what: str
    kept: str  # why it stays without the flag


def _folders(args: argparse.Namespace, cfg: config.Config | None) -> tuple[_Folder, ...]:
    data_dir = cfg.data_dir if cfg is not None else paths.default_data_dir()
    return (
        _Folder(
            args.remove_config,
            paths.config_dir(),
            "config",
            said("keeps_config"),
        ),
        _Folder(
            args.remove_data,
            paths.state_dir(),
            "state",
            said("keeps_state"),
        ),
        _Folder(
            args.remove_models,
            data_dir,
            "models",
            said("keeps_models"),
        ),
    )


def _parts(folder: _Folder, record: installed.Installed | None, notes: list[str]) -> list[Path]:
    """Return the folder, or only Jarvis's own folders in a model folder of the owner's."""
    own = folder.path in default_models() or (record is not None and folder.path in record.folders)
    if folder.what != "models" or own:
        return [folder.path]
    notes.append(said("gone_shared_models", path=folder.path))
    return [folder.path / entry for entry in MODEL_ENTRIES]


def _owner_data(
    plan: Plan,
    folders: tuple[_Folder, ...],
    record: installed.Installed | None,
    protected: list[Path],
    *,
    known: bool,
) -> None:
    """Add the owner's data each flag removes to the plan, and what stays to its keep list.

    Unless it is `known` which models are the owner's, every folder with models stays.
    """
    keep = {folder.path: folder.kept for folder in folders if not folder.flag}
    if not known:
        models = [folder.path for folder in folders if folder.what == "models"]
        for path in (*models, *default_models()):
            keep.setdefault(path, said("keeps_unknown"))
    plan.keep += [(path, why) for path, why in keep.items() if _exists(path)]
    protected += _both_ways([path for path, _ in plan.keep])
    for folder in folders:
        if folder.flag and folder.path not in keep:
            parts = _parts(folder, record, plan.notes)
            plan.remove.extend(
                (path, folder.what) for part in parts for path in _within(part, protected)
            )


def _read_record(notes: list[str]) -> installed.Installed | None:
    try:
        return installed.read()
    except installed.RecordError as exc:
        notes.append(said("gone_no_record", why=exc))
        return None


def build_plan(args: argparse.Namespace) -> Plan:
    """Return what `jarvisctl uninstall` with these flags stops, removes and keeps."""
    notes: list[str] = []
    record = _read_record(notes)
    plan = Plan(recorded=record is not None, clear_state=args.remove_data, notes=notes)
    cfg = _config(notes)
    plan.units = _units(record, notes)
    unit_files = [(services.unit_dir() / unit, f"unit {unit}") for unit in plan.units]
    plan.remove = [(path, what) for path, what in unit_files if _exists(path)]
    venv = _venv(record, notes)
    if Path(sys.prefix).name == ".venv" and venv != Path(sys.prefix):
        notes.append(said("gone_runs_from", path=sys.prefix))
    if (link := _link(record, notes)) is not None:
        plan.remove.append((link, "the jarvisctl command link"))
    served: list[Path] | None = []
    if args.remove_models or args.remove_data or args.remove_config:
        served = _served_files(cfg, notes) if cfg is not None else None
    protected = _protected(cfg, record, served or [])
    _owner_data(plan, _folders(args, cfg), record, protected, known=served is not None)
    if cfg is not None and (workspace := workspace_path(cfg.files, Path.home())).is_dir():
        plan.keep.append((workspace, said("keeps_workspace")))
    for checkout in dict.fromkeys(p.parent for p in (venv, default_checkout() / ".venv") if p):
        if (checkout / ".git").exists():
            plan.keep.append((checkout, said("keeps_checkout")))
    if venv is not None:
        plan.remove.append((venv, "Jarvis's Python environment"))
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
            _delete(path)
        except OSError as exc:
            failed.append({"what": str(path), "why": str(exc)})
            continue
        removed.append(str(path))
        print(cliout.check(f"removed {what}: {path}", ok=True))
    if plan.units:
        systemctl("daemon-reload")
    state = paths.state_dir()
    if plan.clear_state and not failed and state.is_dir() and not any(state.iterdir()):
        state.rmdir()
    return failed


def cmd_uninstall(args: argparse.Namespace) -> int:
    """Remove what Jarvis installed, once the owner typed yes (or gave `--yes`)."""
    plan = build_plan(args)
    answer = _answer(plan)
    args.uninstall_answer = answer
    _print_plan(plan)
    if not plan.units and not plan.remove:
        print(said("gone_nothing"))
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
    return 0
