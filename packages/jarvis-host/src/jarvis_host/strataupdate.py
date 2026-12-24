"""Keep the local Strata install current, through Strata's own update commands (ADR 0032).

`jarvisctl doctor` asks Strata's signed update feed whether its engine or Control is behind
(`strata update --check --json`). `jarvisctl update --apply` installs what is newer
(`strata update --yes --json`), lets Strata test-start the new engine with Jarvis's own limits, and
then removes the versions it replaced: old engines with `strata components remove`, which never
deletes the one in use, and old Control folders nothing runs from. A version with somebody's model
in it stays. Nothing here runs for a model server on another machine, or when this PC has no Strata
install.
"""

import json
import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Protocol, cast

from jarvis import contract, paths
from jarvis.audit import last_event
from jarvis.secretfile import write_private_json
from jarvis.statefile import StateFile
from jarvis_host import ramguard, services

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from jarvis.config import Config

_FACTS: Final[dict[str, Any]] = contract.UPDATES["strata"]
CHECK_S: Final[float] = _FACTS["check_s"]  # reads the feed only
UPDATE_S: Final[float] = _FACTS["update_s"]  # downloads the packages and test-starts the model
REMOVE_S: Final[float] = _FACTS["remove_s"]
UNPROVEN_VERSION = 1  # strata-unproven.json: {"version", "engines"}
# A test start that loaded the model and answered: Strata's own proof that the new engine works.
# Without it (no model fitted in memory, say) Strata keeps the previous engine to fall back to.
_PROVEN = "full"
_MODELS: Final = frozenset(f".{ending}" for ending in _FACTS["models"])
_SILENT = {"PIPEWIRE_REMOTE": "/nonexistent", "PULSE_SERVER": "unix:/nonexistent"}


def _said(name: str, **about: object) -> str:
    """Return the sentence `name` of the contract about these things."""
    words: str = contract.UPDATES["said"][name]
    return words.format(**about)


class StrataUpdateError(Exception):
    """A Strata command that did not give an answer Jarvis can use."""


class NoRoomError(StrataUpdateError):
    """The model the test start loads does not fit in the memory that is free now."""


class _Finished(Protocol):
    @property
    def returncode(self) -> int: ...
    @property
    def stdout(self) -> str: ...
    @property
    def stderr(self) -> str: ...


class Launch(Protocol):
    """Start one program and wait for it.

    It raises `jarvis_host.update.UpdateError` when the program runs past `timeout`.
    """

    def __call__(
        self,
        args: tuple[str, ...],
        *,
        cwd: Path,
        timeout: float,
        env: Mapping[str, str],
        show: bool,
    ) -> _Finished:
        """Run `args` in `cwd` with exactly `env`."""
        ...


@dataclass(frozen=True, slots=True)
class Versions:
    """What is installed and what the feed offers that is newer ("" when nothing is)."""

    engine: str
    engine_offered: str
    control: str
    control_offered: str

    @property
    def behind(self) -> bool:
        """Whether the feed offers a newer engine or Control."""
        return bool(self.engine_offered or self.control_offered)

    def describe(self) -> str:
        """Each part as `engine 0.1.66 → 0.1.69` when behind, else `engine 0.1.69`."""

        def part(name: str, have: str, offered: str) -> str:
            have = have or _said("not_installed")
            return f"{name} {have} → {offered}" if offered else f"{name} {have}"

        return ", ".join(
            (
                part("engine", self.engine, self.engine_offered),
                part("Control", self.control, self.control_offered),
            )
        )


def installed(cfg: Config) -> bool:
    """Whether this PC runs its own Strata and has one installed to keep current."""
    if cfg.strata.mode == "remote":
        return False
    return (services.strata_components(cfg) / "control" / "active.json").is_file()


def _strata(
    cfg: Config, launch: Launch, *args: str, timeout: float, show: bool = False
) -> tuple[int, str, str]:
    """Run one `strata` command against Jarvis's Strata, silently; return its exit and output."""
    env = {
        **os.environ,
        "STRATA_DATA_DIR": str(cfg.strata.home),
        "XDG_DATA_HOME": str(cfg.strata.components_parent),
        **_SILENT,
    }
    cwd = cfg.strata.home if cfg.strata.home.is_dir() else Path.home()
    done = launch((services.strata_bin(cfg), *args), cwd=cwd, timeout=timeout, env=env, show=show)
    return done.returncode, done.stdout or "", done.stderr or ""


def _answer(code: int, out: str, err: str, what: str) -> dict[str, object]:
    """Return the JSON object a `--json` command printed, or raise saying what went wrong.

    Raises:
        StrataUpdateError: it printed no JSON object, or one that says it failed.
    """
    try:
        loaded: object = json.loads(out.strip().splitlines()[-1]) if out.strip() else None
    except ValueError:
        loaded = None
    if not isinstance(loaded, dict):
        last = (err.strip().splitlines() or [_said("exit", code=code)])[-1]
        msg = _said("strata_silent", what=what, why=last)
        raise StrataUpdateError(msg)
    data = cast("dict[str, object]", loaded)
    if code or data.get("ok") is False:
        why = data.get("error") or data.get("message") or _said("exit", code=code)
        msg = _said("strata_failed", what=what, why=why)
        raise StrataUpdateError(msg)
    return data


def _section(data: dict[str, object], key: str) -> dict[str, object]:
    value = data.get(key)
    return cast("dict[str, object]", value) if isinstance(value, dict) else {}


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def parse_check(data: dict[str, object]) -> Versions:
    """Read `strata update --check --json`: engine `available` or `install`, Control `available`."""
    engine, control = _section(data, "engine"), _section(data, "control")
    have = _text(_section(engine, "installed").get("version"))
    offered = _text(_section(engine, "offered").get("version"))
    newer_engine = offered if engine.get("status") in {"available", "install"} else ""
    newer_control = _text(control.get("offered")) if control.get("status") == "available" else ""
    return Versions(have, newer_engine, _text(control.get("installed")), newer_control)


def check(cfg: Config, launch: Launch) -> Versions:
    """Ask Strata's update feed what is newer (downloads nothing but the feed).

    A `StrataUpdateError` says Strata could not read its feed or gave no answer.
    """
    code, out, err = _strata(cfg, launch, "update", "--check", "--json", timeout=CHECK_S)
    return parse_check(_answer(code, out, err, "update --check"))


def doctor_notes(cfg: Config, launch: Launch, is_off: Callable[[], bool]) -> list[str]:
    """Say whether Strata is current, for `jarvisctl doctor`; a check that fails is a note.

    `is_off` says whether the model server is off now: the next update waits for it. The
    launcher's timeout (`jarvis_host.update.UpdateError`) is the caller's to turn into a note.
    """
    if not installed(cfg):
        return []
    try:
        versions = check(cfg, launch)
    except (StrataUpdateError, OSError) as exc:
        return [_said("strata_unread", why=exc)]
    if versions.behind:
        why = ""
        if is_off():
            why = _said("strata_server_off")
        elif (last_event(paths.audit_file(), "strata-update") or {}).get("result") == "waiting":
            why = _said("strata_waited")
        return [_said("strata_behind", versions=versions.describe(), waited=why)]
    return [_said("strata_current", versions=versions.describe())]


def _test_data(profile: Path) -> dict[str, object] | None:
    """Return the run config Strata test-starts a new engine with: Jarvis's served profile.

    It carries Jarvis's own limits (the VRAM left free for games above all), so the test start
    does not take what a running game holds. The learned expert profile is left unwritten: a
    one-token test is no use to learn from. None when Jarvis has written no profile yet.
    """
    try:
        loaded: object = json.loads(profile.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    if not isinstance(loaded, dict):
        return None
    data = cast("dict[str, object]", loaded)
    raw = data.get("args")
    args = [str(a) for a in cast("list[object]", raw)] if isinstance(raw, list) else []
    if "--expert-profile-save" in args:
        at = args.index("--expert-profile-save")
        del args[at : at + 2]
    return {
        **data,
        "args": args,
        "args_written": args,
        "log": str(paths.state_dir() / "strata-update-test.log"),
    }


def _test_config(profile: Path) -> Path | None:
    """Write the run config of `_test_data`; None when Jarvis has written no profile yet."""
    test = _test_data(profile)
    if test is None:
        return None
    path = paths.state_dir() / "strata-update-test.json"
    write_private_json(path, test)
    return path


def require_room(cfg: Config, where: str) -> None:
    """Refuse while the model the test start loads would not fit beside what runs (ADR 0029).

    The test start loads the model from a copy of the served profile, outside the unit's own
    memory check. The memory the running server holds counts as free, since it is stopped first.
    The refusal is audited as `ram_refused` from `where`.

    Raises:
        NoRoomError: the model does not fit, and `strata.allow_low_ram` is off.
    """
    profile = services.strata_profile_file()
    data = _test_data(profile)
    if data is None:
        model, resident = ramguard.served_model(cfg), cfg.strata.resident_experts
    else:
        model, resident = ramguard.run_model(profile, data)
    credit = ramguard.held_by_unit(services.STRATA_UNIT)
    verdict = ramguard.check(model, cfg.strata, credit=credit, resident=resident)
    why = ramguard.refusal(where, verdict)
    if why:
        raise NoRoomError(why)


@dataclass(frozen=True, slots=True)
class Result:
    """What `strata update` changed; `unproven` names engines it installed without a full test."""

    engine: str
    control: str
    unproven: frozenset[str]

    @property
    def changed(self) -> bool:
        """Whether the engine or Control moved to a new version."""
        return bool(self.engine or self.control)


def parse_update(data: dict[str, object]) -> Result:
    """Read `strata update --yes --json`: each part `updated`, and the engine's test start."""
    engine = control = ""
    unproven: set[str] = set()
    raw = data.get("results")
    for item in cast("list[object]", raw) if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        result = cast("dict[str, object]", item)
        if result.get("status") != "updated":
            continue
        after = _text(_section(result, "installed_after").get("version"))
        if result.get("component") == "engine":
            engine = after or _said("new_version")
            if _section(result, "test_start").get("mode") != _PROVEN:
                unproven.add(_text(_section(result, "installed_after").get("folder")))
        elif result.get("component") == "control":
            control = after or _text(result.get("installed_after")) or _said("new_version")
    return Result(engine, control, frozenset(unproven - {""}))


def _unproven_file() -> Path:
    return paths.state_dir() / "strata-unproven.json"


def _unproven() -> StateFile:
    """Return the unproven engines' file (version 1; none before it)."""
    return StateFile(_unproven_file(), UNPROVEN_VERSION, "the list of unproven Strata engines")


def unproven_engines() -> frozenset[str]:
    """Return the engines installed without a full test start that no run has proven since."""
    raw = (_unproven().read() or {}).get("engines")
    names = cast("list[object]", raw) if isinstance(raw, list) else []
    return frozenset(n for n in names if isinstance(n, str) and n)


def _remember(folders: frozenset[str]) -> None:
    if folders:
        _unproven().write({"engines": sorted(folders)}, indent=1, sort_keys=True)
    else:
        _unproven().remove()


def update(cfg: Config, launch: Launch) -> Result:
    """Install the newer engine and Control; Strata test-starts the engine before switching.

    A `StrataUpdateError` says Strata refused or failed; it then keeps what it had.
    """
    args = ["update", "--yes", "--json"]
    test = _test_config(services.strata_profile_file())
    if test is not None:
        args += ["--model-config", str(test)]
    try:
        code, out, err = _strata(cfg, launch, *args, timeout=UPDATE_S)
    finally:
        if test is not None:
            test.unlink(missing_ok=True)
    done = parse_update(_answer(code, out, err, "update"))
    _remember(unproven_engines() | done.unproven)  # the next apply must still keep its fallback
    return done


def _engines(cfg: Config, launch: Launch) -> list[dict[str, object]]:
    code, out, err = _strata(cfg, launch, "components", "engines", "--json", timeout=REMOVE_S)
    found: list[dict[str, object]] = []
    raw = _answer(code, out, err, "components engines").get("families")
    for family in cast("list[object]", raw) if isinstance(raw, list) else []:
        row = cast("dict[str, object]", family) if isinstance(family, dict) else {}
        engines = row.get("engines")
        found.extend(
            cast("dict[str, object]", e)
            for e in (cast("list[object]", engines) if isinstance(engines, list) else [])
            if isinstance(e, dict)
        )
    return found


def _in_use(folder: Path) -> bool:
    """Whether a running program was started from `folder` or works in it (`/proc`)."""
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        for link in ("exe", "cwd"):
            try:
                target = (proc / link).readlink()
            except OSError:
                continue
            if target == folder or folder in target.parents:
                return True
    return False


def _old_controls(cfg: Config) -> list[Path]:
    """Return the Control folders other than the one in use that no program runs from."""
    root = services.strata_components(cfg) / "control"
    active = services.control_folder(cfg)
    if not active:
        return []
    return [
        folder
        for folder in sorted(root.iterdir(), key=lambda p: services.version_key(p.name))
        if folder.is_dir()
        and not folder.is_symlink()  # somebody's own, which `rmtree` refuses
        and folder.name != active
        and folder.name[:1].isdigit()
        and not _in_use(folder)
    ]


def _keeps(folder: Path, why: str) -> None:
    what = f"{folder.parent.name} {folder.name}"
    print(f"jarvis: {_said('kept', what=what, why=why)}", file=sys.stderr)


def _needed(cfg: Config, folder: Path) -> bool:
    """Whether a run config still names a file in `folder` that the version in use does not have.

    It says so on stderr; the folder then stays.
    """
    stranded = services.stranded_files(cfg, folder)
    if stranded:
        _keeps(folder, _said("still_named", path=stranded[0]))
    return bool(stranded)


def _raise(error: OSError) -> None:
    raise error


def _model_in(folder: Path, current: Path | None) -> Path | None:
    """Return a model file in `folder`, by its path in there, that did not come with Strata.

    Control comes with a few small ones; those are also in `current`, the version in use.
    An OSError says that a part of the folder cannot be read.
    """
    if not folder.is_dir():
        return None
    for at, folders, files in folder.walk(on_error=_raise):
        folders.sort()
        for name in sorted(files):
            place = (at / name).relative_to(folder)
            if place.suffix.lower() in _MODELS and not (current and (current / place).is_file()):
                return place
    return None


def _holds_model(folder: Path, current: Path | None = None) -> bool:
    """Whether somebody's model may lie in `folder`; it says so on stderr, and the folder stays."""
    try:
        model = _model_in(folder, current)
    except OSError as exc:
        why = _said("not_read", why=exc.strerror or exc)
    else:
        if model is None:
            return False
        why = _said("holds_model", path=model)
    _keeps(folder, why)
    return True


def remove_old(cfg: Config, launch: Launch, keep: frozenset[str] = frozenset()) -> list[str]:
    """Remove the engines and Control versions that are not in use; return what went.

    Engines go through `strata components remove`, which refuses the one in use, a running one and
    a pinned choice. An engine installed without a full test start stays unproven, and so does the
    engine before it, which Strata falls back to if the new one fails its first start. `keep`
    names the ones this apply installed; earlier ones are remembered until they have run. A
    version a run config of either mode still names a file in, which the version in use lacks,
    stays too, and so does one with somebody's model in it, named or not. A `StrataUpdateError`
    says Strata could not list its engines.
    """
    removed: list[str] = []
    engines = _engines(cfg, launch)
    present = {_text(e.get("folder")) for e in engines}
    ran = {_text(e.get("folder")) for e in engines if e.get("running")}
    earlier = {f for f in unproven_engines() - keep if f in present and f not in ran}
    unproven = keep | earlier
    _remember(frozenset(unproven))
    cautious = {_text(e.get("family")) for e in engines if e.get("folder") in unproven}
    root = services.strata_components(cfg)
    for engine in engines:
        folder = _text(engine.get("folder"))
        if not folder or not engine.get("can_delete") or engine.get("newest"):
            continue
        if engine.get("active") or engine.get("running") or engine.get("pinned"):
            continue
        family = _text(engine.get("family"))
        # An engine made for one kind of model is in a folder of that kind.
        at = Path(_text(engine.get("path")) or root / "engine" / folder)
        if family in cautious or _needed(cfg, at) or _holds_model(at):
            continue
        # Two families may have a folder of this name, and Strata takes the name of only some.
        named = () if ":" in family else ("--family", family)
        code, out, err = _strata(
            cfg, launch, "components", "remove", folder, *named, "--json", timeout=REMOVE_S
        )
        try:
            _answer(code, out, err, f"components remove {folder}")
        except StrataUpdateError as exc:
            print(f"jarvis: {exc}", file=sys.stderr)
            continue
        removed.append(f"engine {folder}")
    in_use = root / "control" / services.control_folder(cfg)
    for folder in _old_controls(cfg):
        if _needed(cfg, folder) or _holds_model(folder, in_use):
            continue
        shutil.rmtree(folder)
        removed.append(f"Control {folder.name}")
    return removed
