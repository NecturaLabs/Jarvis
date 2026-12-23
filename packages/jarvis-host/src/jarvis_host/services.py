"""The Strata profile and the systemd user units Jarvis runs under.

`jarvis-strata.service` runs `strata serve` in the foreground with lazy loading: it starts without
the model, and `jarvis.service`, the voice loop, loads it when it starts. Strata's own notes and
per-request timings (no request text) go to the journal.

`contracts/services.json` holds the lines of each unit and the words of each refusal, for this and
for `host-rs/services`, which says why the units are as they are.
"""

import contextlib
import json
import logging
import os
import re
import shutil
import stat
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal, cast

from jarvis import contract, efforts, paths
from jarvis.config import ConfigError
from jarvis.files import write_atomic, write_atomic_bytes
from jarvis.jsonutil import obj
from jarvis.secretfile import (
    ensure_private_file,
    private_folder,
    read_api_key,
    read_private,
    remote_key,
    write_private_json,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from jarvis.config import Config, StrataConfig

STRATA_UNIT = "jarvis-strata.service"
JARVIS_UNIT = "jarvis.service"
SPEECH_UNIT = "jarvis-speech.service"  # wherever Jarvis listens or serves its web chat
UPDATE_TIMER, UPDATE_UNIT = "jarvis-update.timer", "jarvis-update.service"
UPDATE_UV_ENV = "JARVIS_UPDATE_UV"
WEBCHAT_UNIT = "jarvis-webchat.service"  # written by whoever serves the web chat, not by Jarvis

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_NEEDS_QUOTES = re.compile(r"""[\s"'\\;]""")
# A quantisation tag ending a model's name, as GGUF files and Strata write it (`-iq2_xs`, `-q8_0`,
# `-ud-q4_k_xl`, `-sq-15`, `-nvfp4-qad`), with any `-v31` revision after it.
_QUANT_TAG = re.compile(r"-(?:ud-)?(?:i?q\d\w*|sq-\d+|nvfp4(?:-[a-z]+)*)(?:-v\d+)?$", re.IGNORECASE)
_PROFILE: Final[dict[str, Any]] = contract.SERVICES["profile"]
_TITLE_CHARS: Final = _PROFILE["title_characters"]
# The memory check runs as an `ExecCondition=`, where any exit of 1 to 254 skips the start. This
# wrapper lets only the check's own refusal (`RAM_SHORT_EXIT`) through: a check that is missing,
# will not run or crashes (a moved venv exits 203) must not keep the model server from starting.
RAM_SHORT_EXIT: Final[int] = contract.SERVICES["memory_check"]["exit"]
DEEPEST: Final = 127  # lists in lists that a run config may have, as other readers of JSON allow
_FAIL_OPEN: Final[str] = contract.SERVICES["memory_check"]["only_if_short"]


def said(name: str, /, **about: object) -> str:
    """Return the sentence `name` of the contract about these things."""
    words: str = contract.SERVICES["said"][name]
    return words.format(**about)


def _unit(name: str, blocks: dict[str, list[str]], **values: str) -> str:
    """Return the unit `name` of the contract, filled in.

    A line that is only `{name}` stands for a block of lines: one of `blocks`, else the contract's.
    """
    known: dict[str, list[str]] = contract.SERVICES["blocks"] | blocks
    lines: list[str] = []
    for line in contract.SERVICES["units"][name]:
        block = known.get(line[1:-1]) if line[:1] == "{" else None
        lines.extend([line.format(**values)] if block is None else block)
    return "\n".join(lines) + "\n"


def _checked(value: str, what: str) -> str:
    """Return `value` when it is safe to write into a unit line.

    Raises:
        ConfigError: it holds a control character (a newline would add a directive) or ends in a
            backslash (which would continue the line).
    """
    if _CONTROL.search(value):
        raise ConfigError(said("control", what=what))
    if value.endswith("\\"):
        raise ConfigError(said("backslash", what=what))
    return value


def _quoted(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def exec_word(value: str, what: str = "value") -> str:
    """Return `value` as one word of an `ExecStart=` line (systemd.service(5), "Command lines").

    Specifiers (`%`) and environment references (`$`) are doubled so they stay literal; a word with
    whitespace, quotes, a backslash or a semicolon is double-quoted.
    """
    word = _checked(value, what).replace("%", "%%").replace("$", "$$")
    return _quoted(word) if _NEEDS_QUOTES.search(word) or not word else word


def exec_program(value: str, what: str = "program") -> str:
    """Return `value` as the program word that starts an `ExecStart=` line.

    systemd reads a leading `-`, `@`, `+`, `!` or `:` there as a prefix that changes how the
    command runs, so only an absolute path is accepted.

    Raises:
        ConfigError: `value` is not an absolute path, or cannot be written into a unit.
    """
    if not value.startswith("/"):
        raise ConfigError(said("not_absolute", what=what, value=repr(value)))
    return exec_word(value, what)


_SIZE = re.compile(r"(\d+)([KMGT]?)")
_SIZE_UNITS = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}
# `MemoryMax` is this share of `MemoryHigh`.
MEMORY_MAX_PERCENT: Final[int] = contract.SERVICES["memory_max_percent"]


def memory_limit(memory_high: str) -> str:
    """Return the `MemoryMax` that sits a tenth above `memory_high` (a size such as `40G`).

    The result is in the largest unit that holds it exactly, else in bytes rounded up.

    Raises:
        ConfigError: `memory_high` is not a number with an optional `K`, `M`, `G` or `T`.
    """
    found = _SIZE.fullmatch(memory_high)
    if found is None:
        raise ConfigError(said("not_a_size", value=repr(memory_high)))
    amount = int(found[1]) * _SIZE_UNITS[found[2]]
    limit = -(-amount * MEMORY_MAX_PERCENT // 100)
    for unit in ("T", "G", "M", "K"):
        if limit and limit % _SIZE_UNITS[unit] == 0:
            return f"{limit // _SIZE_UNITS[unit]}{unit}"
    return str(limit)


def environment_line(name: str, value: str) -> str:
    """Return an `Environment=` line (specifiers doubled; `$` is literal there)."""
    assignment = f"{name}={_checked(value, name).replace('%', '%%')}"
    return f"Environment={_quoted(assignment) if _NEEDS_QUOTES.search(assignment) else assignment}"


def _folders() -> list[str]:
    """Keep settings, state and model paths consistent between the terminal and user units."""
    values = {
        "XDG_CONFIG_HOME": paths.xdg_config_home(),
        "XDG_DATA_HOME": paths.xdg_data_home(),
        "XDG_STATE_HOME": paths.xdg_state_home(),
    }
    return [environment_line(name, str(value)) for name, value in values.items()]


def _path(value: object, what: str) -> str:
    """Return a path-valued setting: the rest of the line, so spaces need no quotes."""
    return _checked(str(value), what).replace("%", "%%")


def strata_profile_file() -> Path:
    """Return the generated Strata run config."""
    return paths.config_dir() / "strata-profile.json"


def key_file(config: Config) -> Path:
    """Return the credential file for the active Strata mode."""
    match config.strata.mode:
        case "remote":
            return paths.remote_strata_key_file()
        case "backend":
            return paths.backend_strata_key_file()
        case _:
            return paths.strata_key_file()


def read_key(config: Config) -> str | None:
    """Read the mode's bearer key from private state."""
    path = key_file(config)
    if config.strata.mode == "remote":
        credentials = obj(json.loads(read_private(path) or "{}"))
        key = credentials.get("key")
        if credentials.get("url") == config.model_base_url() and isinstance(key, str):
            return remote_key(key)
        return None
    return read_api_key(path)


def write_remote_key(config: Config, key: str) -> None:
    """Bind the key to its endpoint so a changed config cannot send it to another server."""
    write_private_json(key_file(config), {"url": config.model_base_url(), "key": key})


def expert_profile_file(config: Config) -> Path:
    """Return where the engine keeps what it learned about the experts Jarvis's requests use.

    One file per model, so a profile learned on one model never starts another.
    """
    name = re.sub(r"[^A-Za-z0-9._-]", "_", read_run_config(config).name) or "model"
    return paths.state_dir() / f"strata-expert-profile-{name}.bin"


def strata_ready_file() -> Path:
    """Return where the Strata service writes its instance record."""
    return paths.state_dir() / "strata-ready.json"


log = logging.getLogger(__name__)

# Strata's picture reader on the processor, in each engine folder, and on an AMD card, beside it.
READER: Final[str] = _PROFILE["reader"]
GPU_READER: Final[str] = _PROFILE["gpu_reader"]


class StrataSetupError(ConfigError):
    """Something the Strata profile needs is missing from the Strata install."""


def strata_components(config: Config) -> Path:
    """Return Strata's component folder: its engines, its Control and other models' engines."""
    return config.strata.components_parent / "strata" / "components"


def version_key(name: str) -> tuple[int, ...]:
    """Order Strata versions and version folders (`0.1.69-linux-x86_64-hip-rx7900`) by number."""
    return tuple(int(n) if n.isdigit() else -1 for n in name.split("-", 1)[0].split("."))


def control_folder(config: Config) -> str:
    """Return the folder of the Strata Control in use (`control/active.json`), "" when unknown."""
    try:
        loaded: object = json.loads(
            (strata_components(config) / "control" / "active.json").read_text(encoding="utf-8")
        )
    except OSError, ValueError:
        return ""
    folder = cast("dict[str, object]", loaded).get("folder") if isinstance(loaded, dict) else None
    return folder if isinstance(folder, str) and "/" not in folder else ""


_SHAPE_ENGINE_PARTS = 3  # shapes/<shape>/engine, then the version folder


def _split_scale(part: str) -> tuple[str, str]:
    """Return a `FILE:SCALE` part as the file and `:SCALE`, or the part and "" without a scale."""
    name, colon, scale = part.rpartition(":")
    try:
        float(scale)
    except ValueError:
        return part, ""
    return (name, colon + scale) if colon else (part, "")


def _current_path(config: Config, value: str, gone: Path | None = None) -> str:
    """Return `value` moved to the version in use; each file of a `FILE:SCALE,...` value moves.

    `gone` is a version folder about to be removed, treated as already gone.
    """
    parts = [_split_scale(part) for part in value.split(",")]
    if len(parts) == 1 and not parts[0][1]:
        return _moved_path(config, value, gone)
    return ",".join(_moved_path(config, name, gone) + scale for name, scale in parts)


def _moved_path(config: Config, value: str, gone: Path | None = None) -> str:
    """Return `value` moved to the version in use when it names a Strata version that is gone.

    A run config `strata launch` wrote names files inside the Control and engine of its day
    (`control/0.1.66/data/...`); once an update has removed that version, the same file of the
    Control in use, or of the newest engine of the same build, stands in for it. A path whose
    version is still installed, or whose file the newer version lacks, is left as it is. A version
    folder `gone` counts as removed already, to tell before a removal what would still name it.
    """
    root = strata_components(config)
    prefix = f"{root}/"
    if not value.startswith(prefix):
        return value
    parts = value[len(prefix) :].split("/")
    if parts[0] in {"control", "engine"}:
        at = 1
    elif parts[0] == "shapes" and parts[2:3] == ["engine"]:
        at = _SHAPE_ENGINE_PARTS
    else:
        return value
    if len(parts) <= at:
        return value
    parent = root.joinpath(*parts[:at])
    if (parent / parts[at]).exists() and parent / parts[at] != gone:
        return value
    if parts[0] == "control":
        current = control_folder(config)
    else:
        build = parts[at].partition("-")[2]
        same = (
            [d.name for d in parent.glob(f"*-{build}") if d.is_dir() and d != gone] if build else []
        )
        current = max(same, key=version_key, default="")
    moved = parent.joinpath(current, *parts[at + 1 :]) if current else None
    return str(moved) if moved is not None and moved.exists() else value


def texts_in(value: object) -> Iterator[str]:
    """Yield every text in a loaded JSON value."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in cast("list[object]", value):
            yield from texts_in(item)
    elif isinstance(value, dict):
        for item in cast("dict[str, object]", value).values():
            yield from texts_in(item)


def stranded_files(config: Config, gone: Path) -> list[str]:
    """Return what the run configs still name inside `gone`, a Strata version folder to remove.

    It reads the run configs of both modes (`strata.run_config` and `strata.coding_run_config`)
    as `strata launch` wrote them. A text that `_moved_path` would move to the version in use is no
    problem; one it could not (the file is not in the version in use) would be a missing file after
    the removal, so the folder has to stay.
    """
    stranded: list[str] = []
    configs = {config.strata.run_config, config.strata.coding_run_config} - {Path()}
    for path in sorted(configs, key=str):  # so that the same one is named each time
        try:
            loaded: object = json.loads(path.read_text(encoding="utf-8"))
        except OSError, ValueError, RecursionError:
            continue
        for text in texts_in(loaded):
            if str(gone) in text:
                moved = _current_path(config, text, gone)
                if moved == str(gone) or f"{gone}/" in moved:
                    stranded.append(text)
    return stranded


def _current_paths(config: Config, value: object) -> object:
    """Return `value` (a run config, or part of one) with `_current_path` applied to each text."""
    if isinstance(value, str):
        return _current_path(config, value)
    if isinstance(value, list):
        return [_current_paths(config, item) for item in cast("list[object]", value)]
    if isinstance(value, dict):
        items = cast("dict[str, object]", value).items()
        return {key: _current_paths(config, item) for key, item in items}
    return value


def _reader(config: Config, declared: object = None) -> Path:
    """Return the picture reader of the newest matching Strata engine folder.

    Shape-specific engines (`components/shapes/<shape>/engine/<ver>/strata-vision`) use their own
    newest reader when the run config names one; other models use `components/engine/*`.

    Raises:
        StrataSetupError: no engine folder carries the reader.
    """
    root = strata_components(config)
    if isinstance(declared, str) and declared:
        declared_path = Path(declared)
        if declared_path.name in {READER, GPU_READER}:
            try:
                rel = declared_path.relative_to(root).parts
            except ValueError:
                rel = ()
            if len(rel) > _SHAPE_ENGINE_PARTS and rel[0] == "shapes" and rel[2] == "engine":
                folder = root / "shapes" / rel[1] / "engine"
                if folder.is_dir():
                    shaped = sorted(
                        folder.glob(f"*/{READER}"), key=lambda f: version_key(f.parent.name)
                    )
                    if shaped:
                        return shaped[-1]
    engines = root / "engine"
    found = (
        sorted(engines.glob(f"*/{READER}"), key=lambda f: version_key(f.parent.name))
        if engines.is_dir()
        else []
    )
    if not found:
        raise StrataSetupError(said("no_reader", reader=READER, engines=engines))
    return found[-1]


def _one_line(text: str) -> str:
    """Return `text` on one line: no unprintable characters, single spaces."""
    return " ".join("".join(c if c.isprintable() else " " for c in text).split())


@dataclass(frozen=True, slots=True)
class RunConfig:
    """Strata's own run config for a model (`strata-<model>.json`, written by `strata launch`).

    Everything model-specific comes from it: the engine, its arguments, the tokenizer, the
    architecture and the picture reader. Jarvis only sets its own limits on top (`strata_profile`).
    """

    path: Path
    data: dict[str, object]
    args: tuple[str, ...]

    def value_of(self, flag: str) -> str | None:
        """Return the value after `flag`, or None when the flag is absent or takes no value."""
        if flag not in self.args:
            return None
        at = self.args.index(flag) + 1
        value = self.args[at] if at < len(self.args) else ""
        return None if not value or value.startswith("--") else value

    @property
    def user_args(self) -> tuple[str, ...]:
        """The engine options set by hand, which Strata applies on top of `args` at every start."""
        raw = self.data.get("user_args")
        return tuple(str(a) for a in cast("list[object]", raw)) if isinstance(raw, list) else ()

    @property
    def model(self) -> Path:
        """The model file the engine loads (`--native`)."""
        native = self.value_of("--native")
        return Path(native) if native else Path()

    @property
    def tokenizer(self) -> Path | None:
        """The model's tokenizer folder, or None when the run config names none."""
        value = self.data.get("tokenizer")
        return Path(value) if isinstance(value, str) and value else None

    @property
    def expert_profile(self) -> Path | None:
        """The routing profile the engine starts from (`--expert-profile`), if it takes one."""
        value = self.value_of("--expert-profile")
        return Path(value) if value else None

    @property
    def name(self) -> str:
        """The model's name in Strata, as one clean line ("" when it names none)."""
        raw = self.data.get("model_name")
        return _one_line(raw) if isinstance(raw, str) else ""

    @property
    def picture_reader(self) -> Path | None:
        """The picture reader's file, or None when the model is set up without one.

        One engine runs a reader beside it (`"vision"` with its `mmproj`); another reads pictures
        itself (`--vision FILE`).
        """
        vision = self.data.get("vision")
        if isinstance(vision, dict):
            mmproj = cast("dict[str, object]", vision).get("mmproj")
            return Path(str(mmproj)) if mmproj else None
        value = self.value_of("--vision")
        return Path(value) if value else None


def _check_plain(data: object) -> None:
    """Refuse what Python reads as JSON and other programs do not: Jarvis writes it out again.

    Raises:
        ValueError: it holds `NaN`, a number beyond all others or half a letter, or is nested
            deeper than `DEEPEST`.
    """
    level = [data] if isinstance(data, dict | list) else []
    for _ in range(DEEPEST):
        inner = (list(one.values()) if isinstance(one, dict) else one for one in level)
        level = [one for ones in inner for one in ones if isinstance(one, dict | list)]
    if level:
        msg = f"it is nested deeper than {DEEPEST}"
        raise ValueError(msg)
    json.dumps(data, allow_nan=False, ensure_ascii=False).encode()


def read_run_config(config: Config) -> RunConfig:
    """Read `strata.run_config`, without checking that the files it names are there.

    A model drive that is not mounted yet still gives its model's path (`missing_files` checks).

    Raises:
        StrataSetupError: the config is unset or unreadable, belongs on the backend, is not a
            Strata run config, names its model by a relative path, or picks its own listen address
            or port.
    """
    if config.strata.mode == "remote":
        raise StrataSetupError(said("on_the_backend"))
    path = config.strata.run_config
    if path == Path():
        raise StrataSetupError(said("no_run_config"))
    try:
        loaded: object = json.loads(path.read_text(encoding="utf-8"))
        _check_plain(loaded)
    except (OSError, ValueError, RecursionError) as exc:  # the last: nested too deeply
        raise StrataSetupError(said("unread", path=path, why=exc)) from exc
    written = cast("dict[str, object]", loaded) if isinstance(loaded, dict) else {}
    data = cast("dict[str, object]", _current_paths(config, written))
    exe, raw = data.get("exe"), data.get("args")
    if not (isinstance(exe, str) and exe.startswith("component:strata-") and isinstance(raw, list)):
        raise StrataSetupError(said("not_a_run_config", path=path))
    run = RunConfig(path, data, tuple(str(a) for a in cast("list[object]", raw)))
    if run.model != Path() and not run.model.is_absolute():
        # A relative path would mean one place to the unit, the RAM guard and the doctor, and
        # another to the engine; no single folder is the right one to resolve it against.
        raise StrataSetupError(said("relative_model", path=path, model=run.model))
    for flag in ("--host", "--port"):
        if any(a == flag or a.startswith(f"{flag}=") for a in run.args):
            raise StrataSetupError(said("own_address", path=path, flag=flag))
    return run


def routing_of(config: Config) -> efforts.Routing:
    """Return the thinking-effort routing for the model `config`'s Strata run config serves."""
    strata = config.strata
    if strata.mode == "remote" and strata.run_config != Path():
        config = config.model_copy(update={"strata": strata.model_copy(update={"mode": "local"})})
    try:
        tokenizer = read_run_config(config).tokenizer
    except StrataSetupError as exc:
        log.debug("thinking efforts: Jarvis's own words, no run config to read: %s", exc)
        return efforts.CLASSIC
    return efforts.routing_in(tokenizer)


def fills_the_card(run: RunConfig) -> bool:
    """Whether the engine's expert cache takes all free VRAM (`--expert-cache auto`)."""
    return run.value_of("--expert-cache") == "auto"


def _scaled_files(value: str) -> list[str]:
    """Return the files of a `--control-vector-scaled` value, `FILE:SCALE[,FILE:SCALE...]`."""
    return [_split_scale(part)[0] for part in value.split(",")]


def missing_files(run: RunConfig) -> list[str]:
    """Return the files the run config names that are not there (a drive not mounted, a move)."""
    named = [str(f) for f in (run.picture_reader,) if f is not None]
    after_scaled = False
    for arg in run.args:
        named.extend(_scaled_files(arg) if after_scaled else [arg])
        after_scaled = arg == "--control-vector-scaled"
    return sorted({a for a in named if a.startswith("/") and not Path(a).exists()})


def _require_files(run: RunConfig) -> None:
    """Raise `StrataSetupError` when a file the run config names is missing.

    Raises:
        StrataSetupError: naming the missing files.
    """
    missing = missing_files(run)
    if missing:
        raise StrataSetupError(said("missing_files", path=run.path, files=", ".join(missing)))


def reads_pictures(config: Config) -> bool:
    """Whether Jarvis serves its model with a picture reader (`strata.pictures` and one set up)."""
    if config.strata.mode == "remote":
        return config.strata.remote_pictures
    if not config.strata.pictures:
        return False
    try:
        return read_run_config(config).picture_reader is not None
    except StrataSetupError:
        return False


def model_name(config: Config) -> str:
    """Return the served model's name, or what is wrong with its run config."""
    if config.strata.mode == "remote":
        return config.model.model
    try:
        return read_run_config(config).name or "unnamed model"
    except StrataSetupError as exc:
        return f"no model ({exc})"


def model_title(config: Config) -> str | None:
    """Return the served model's name as a model list shows it, short enough not to be cut off.

    The quantisation tag goes and each word is capitalised (`some-model-iq2_xs` is `Some Model`);
    past `_TITLE_CHARS` the name ends in an ellipsis. A model with no name is "Unnamed model".
    None when the run config cannot be used (`model_name` says why).
    """
    if config.strata.mode == "remote":
        name = _one_line(config.model.model)
    else:
        try:
            name = read_run_config(config).name
        except StrataSetupError:
            return None
    words = re.split(r"[-\s]+", _QUANT_TAG.sub("", name))
    title = " ".join(w[:1].upper() + w[1:] for w in words if w) or "Unnamed model"
    if len(title) <= _TITLE_CHARS:
        return title
    return title[: _TITLE_CHARS - 1].rstrip() + "\N{HORIZONTAL ELLIPSIS}"


def learns_experts(config: Config, run: RunConfig) -> bool:
    """Whether the engine learns Jarvis's experts: `learn_experts`, and a profile to start from."""
    return config.strata.learn_experts and run.expert_profile is not None


def _with(args: list[str], flag: str, value: str) -> list[str]:
    """Return `args` with `flag` set to `value`, replacing its old value or adding both."""
    if flag in args:
        at = args.index(flag)
        return [*args[: at + 1], value, *args[at + 2 :]]
    return [*args, flag, value]


def _without(args: list[str], flag: str) -> list[str]:
    """Return `args` without `flag` and its value, if it has one."""
    if flag not in args:
        return args
    at = args.index(flag)
    valued = at + 1 < len(args) and not args[at + 1].startswith("--")
    return [*args[:at], *args[at + (2 if valued else 1) :]]


# The control-vector options Strata keeps together (its `USER_KEPT_FLAGS`): the experimental speed
# projection, which Strata ships for some models, is loaded through them.
PROJECTION_FLAGS: Final[tuple[str, ...]] = tuple(_PROFILE["projection_flags"])


def _without_projection(args: list[str] | tuple[str, ...]) -> list[str]:
    """Return `args` without the control-vector options and every value after each."""
    kept: list[str] = []
    dropping = False
    for arg in args:
        if arg.startswith("--"):
            dropping = arg in PROJECTION_FLAGS
        if not dropping:
            kept.append(arg)
    return kept


def _resident(s: StrataConfig, run: RunConfig, args: list[str]) -> list[str]:
    """Return `args` in Strata's resident mode, leaving Jarvis's RAM margin free.

    Raises:
        StrataSetupError: the engine has no expert cache to keep the other experts beside.
    """
    if not fills_the_card(run):
        raise StrataSetupError(said("resident_needs_a_cache", path=run.path))
    if "--resident-experts" not in args:
        args = [*args, "--resident-experts"]
    if s.min_free_ram_mib:
        args = _with(args, "--ram-keep-gib", f"{s.min_free_ram_mib / 1024:.3g}")
    return args


def _sizes(s: StrataConfig, args: list[str]) -> list[str]:
    """Return the arguments with each size Jarvis's config sets; a size of 0 passes nothing."""
    for flag, name in _PROFILE["sizes"].items():
        if size := getattr(s, name):
            args = _with(args, flag, str(size))
    return args


def _tuned_args(config: Config, run: RunConfig) -> list[str]:
    """Return the run config's arguments with Jarvis's context and VRAM limits.

    A limit is set through whichever flag the model's engine takes, as Strata's setup wrote it:
    `--expert-vram` or `--vram-experts-gb` take `expert_vram_gib` (the experts kept on the card,
    the rest go to RAM); an engine whose expert cache fills the card (`--expert-cache`) is held back
    by `vram_reserve_mib`, the VRAM it leaves free. An engine that starts from a routing profile
    learns Jarvis's own (`learn_experts`, `expert_profile_file`). A conversation cache budget,
    slot count or shortest parked prompt (`conversation_cache_*`) replaces the engine's own.
    Without `strata.pictures`, or without a reader set up, `--vision` is dropped.

    Raises:
        StrataSetupError: the engine's expert cache would fill the card and no reserve is set.
    """
    s = config.strata
    if s.mode == "local" and fills_the_card(run) and not s.vram_reserve_mib:
        raise StrataSetupError(said("needs_a_reserve"))
    args = _with(list(run.args), "--max-context", str(s.context))
    for flag in ("--expert-vram", "--vram-experts-gb"):
        if flag in args:
            args = _with(args, flag, f"{s.expert_vram_gib:g}")
    args = _without(args, "--ram-experts-gb")  # the planner puts what the card does not hold in RAM
    args = _sizes(s, args)
    if s.resident_experts:
        args = _resident(s, run, args)
    if learns_experts(config, run):
        learned = str(expert_profile_file(config))  # `write_strata_profile` starts it from Strata's
        args = _with(_with(args, "--expert-profile", learned), "--expert-profile-save", learned)
    if not s.pictures or run.picture_reader is None:
        args = _without(args, "--vision")
    if not s.speed_projection:
        args = _without_projection(args)
    return args


def _vision(config: Config, run: RunConfig) -> dict[str, object] | None:
    """Return the profile's picture reader beside the engine, on demand, at Jarvis's budget.

    By default it runs on the processor, in RAM, not in the VRAM that games and the model's
    experts use; `picture_reader = "gpu"` runs it on the card when the engine folder has the GPU
    reader, with the processor's as Strata's fallback. Either way it runs only from the first
    picture until `vision_idle_s` without one ("elastic"), and makes at most `picture_tokens` of a
    picture, the number Jarvis counts each one as. None: no reader beside the engine.
    """
    vision = run.data.get("vision")
    if not config.strata.pictures or not isinstance(vision, dict):
        return None
    threads = max(1, min((os.cpu_count() or 8) // 2, _PROFILE["most_reader_threads"]))
    cpu = _reader(config, vision.get("exe") or vision.get("cpu_exe"))
    gpu = cpu.with_name(GPU_READER)
    on_card = config.strata.picture_reader == "gpu" and gpu.is_file()
    profile: dict[str, object] = {
        **cast("dict[str, object]", vision),
        "exe": str(gpu if on_card else cpu),
        "gpu": on_card,
        "threads": threads,
        "max_tokens": _PROFILE["picture_tokens"],
        "elastic": True,
        "elastic_idle_s": config.strata.vision_idle_s,
    }
    if on_card:
        profile["cpu_exe"] = str(cpu)  # Strata reads on the processor when the card has no room
    else:
        profile.pop("cpu_exe", None)
    return profile


# Keys of Strata's run config that describe one launch, not the model; Jarvis sets its own.
_LAUNCH_KEYS: Final = frozenset(_PROFILE["launch_keys"])


def strata_profile(config: Config) -> dict[str, object]:
    """Return the Strata run config Jarvis serves: the model's own, with Jarvis's limits on top.

    Jarvis's part: one request at a time on 127.0.0.1, lazy load, idle unload, the reasoning cap,
    its log, and the context and VRAM limits (`_tuned_args`). `StrataSetupError` comes from a run
    config that cannot be used (`read_run_config`) and from a missing picture reader (`_reader`).
    """
    s = config.strata
    run = read_run_config(config)
    _require_files(run)
    args = _tuned_args(config, run)
    profile: dict[str, object] = {
        **{key: value for key, value in run.data.items() if key not in _LAUNCH_KEYS},
        "args": args,
        "args_written": args,
        # The folder Strata's run config names (its control release), else its terminal's.
        "cwd": str(run.data.get("cwd") or s.home / "terminal" / "current"),
        "log": str(paths.strata_log_file()),
        "port": s.port,
        "host": s.listen,
        "open_browser": False,
        "parallel": 1,
        "lazy_load": True,
        "idle_unload_s": s.idle_unload_s,
        "reasoning_budget_tokens": s.reasoning_budget_tokens,
    }
    if s.effort_position:
        profile["effort_position"] = s.effort_position
    if not s.speed_projection and run.user_args:
        profile["user_args"] = _without_projection(run.user_args)
    vision = _vision(config, run)
    if vision is not None:
        profile["vision"] = vision
    return profile


def parse_systemd_time(text: str) -> float | None:
    """Return a `systemctl show --timestamp=us+utc` time as Unix time, or None when unset."""
    stamp = text.strip()
    if not stamp.endswith(" UTC"):
        return None
    try:
        when = datetime.strptime(
            stamp.removesuffix(" UTC") + " +0000", "%a %Y-%m-%d %H:%M:%S.%f %z"
        )
    except ValueError:
        return None
    return when.timestamp()


def strata_changed_since(started: float) -> bool:
    """Return whether Strata's profile or unit was rewritten after it started."""
    files = (strata_profile_file(), unit_dir() / STRATA_UNIT)
    return any(path.exists() and path.stat().st_mtime > started for path in files)


def _write_if_changed(path: Path, text: str, mode: int = 0o644) -> None:
    """Write `text` atomically, with `mode`, unless the file already holds it.

    `jarvisctl restart` restarts Strata when its profile or unit is newer than the running server,
    so a file rewritten with the same text must keep its old time. A file that holds the text
    but is open to more than `mode` allows is narrowed to it, which leaves its time alone.
    """
    with contextlib.suppress(OSError, ValueError):  # missing or unreadable: write it
        if path.read_text(encoding="utf-8") == text:
            current = stat.S_IMODE(path.stat().st_mode)
            if current & ~mode:
                path.chmod(current & mode)
            return
    write_atomic(path, text, mode)


def due_expert_seed(config: Config) -> tuple[Path, Path] | None:
    """Return the routing profile to copy and the learned file to start with it, if one is due.

    None when the engine does not learn Jarvis's experts (`learns_experts`) or has its learned
    file already.

    Raises:
        StrataSetupError: the run config cannot be used, or the routing profile to copy is not an
            absolute file.
    """
    run = read_run_config(config)
    seed = run.expert_profile
    if seed is None or not learns_experts(config, run):
        return None
    learned = expert_profile_file(config)
    if learned.is_file():
        return None
    if not (seed.is_absolute() and seed.is_file()):
        raise StrataSetupError(said("no_expert_profile", seed=seed))
    return seed, learned


def seed_expert_profile(config: Config) -> None:
    """Start the learned expert profile from a copy of the run config's own, if that is due.

    With the copy in place the Strata profile never has to change once the engine has learned.

    Raises:
        StrataSetupError: as `due_expert_seed`, or the copy cannot be made.
    """
    due = due_expert_seed(config)
    if due is None:
        return
    seed, learned = due
    try:
        write_atomic_bytes(learned, seed.read_bytes())
    except OSError as exc:
        why = said("expert_profile_not_started", learned=learned, seed=seed, why=exc)
        raise StrataSetupError(why) from exc


def write_strata_profile(config: Config) -> Path:
    """Write the Strata run config (no secrets: the key comes from the unit's environment).

    A run config it cannot use raises as `strata_profile` and `seed_expert_profile` do.
    """
    path = strata_profile_file()
    profile = strata_profile(config)
    seed_expert_profile(config)
    private_folder(path.parent)
    _write_if_changed(path, json.dumps(profile, indent=1) + "\n", 0o600)
    _private_log(paths.strata_log_file())
    return path


def _private_log(log_file: Path) -> None:
    """Make the model's log private, one made before this was 0644; a log that cannot be is said.

    A log that is a link, or a file that cannot be opened, was served before it was made private:
    setup goes on and says so.
    """
    try:
        private_folder(log_file.parent)
        ensure_private_file(log_file)
    except OSError as exc:
        log.warning("the model log could not be made private: %s", exc)


def strata_bin(config: Config) -> str:
    """Return Jarvis's `strata` command: its Strata terminal's, else the one on PATH."""
    candidate = config.strata.home / "terminal" / "current" / "bin" / "strata"
    return str(candidate) if candidate.exists() else (shutil.which("strata") or str(candidate))


def strata_unit(config: Config, key_file: Path) -> str:
    """Return the `jarvis-strata.service` unit text.

    A value that cannot be written safely into a unit is a ConfigError.

    Raises:
        StrataSetupError: a remote client has no local Strata unit.
    """
    s = config.strata
    if s.mode == "remote":
        raise StrataSetupError(said("no_unit"))
    model = read_run_config(config).model if s.run_config != Path() else Path()
    condition = [f"ConditionPathExists={_path(model, 'model file')}"] if model != Path() else []
    desktop = s.mode != "backend"
    strata = exec_program(strata_bin(config), "strata executable")
    profile = exec_word(str(strata_profile_file()), "profile file")
    memory = _path(s.memory_max, "memory_max")
    return _unit(
        STRATA_UNIT,
        {
            "condition": condition,
            "folders": [
                environment_line("STRATA_DATA_DIR", str(s.home)),
                environment_line("XDG_DATA_HOME", str(s.components_parent)),
            ],
            **({} if desktop else {"session": []}),
            **({} if s.keep_in_ram else {"keep_in_ram": []}),
        },
        strata=strata,
        profile=profile,
        ready=exec_word(str(strata_ready_file()), "ready file"),
        only_if_short=exec_word(_FAIL_OPEN, "memory check wrapper"),
        python=exec_program(sys.executable, "python executable"),
        config=exec_word(str(paths.config_file()), "config file"),
        memory_high=memory,
        memory_max=memory_limit(memory),
        key_file=_path(key_file, "key file"),
        target="graphical-session.target" if desktop else "default.target",
    )


def _jarvisctl() -> str:
    return exec_program(str(Path(sys.executable).parent / "jarvisctl"), "jarvisctl executable")


def jarvis_unit(*, remote: bool = False, pinned: int = 0) -> str:
    """Return the `jarvis.service` unit text (the voice loop).

    With `pinned` bytes of speech model held in memory (`audio.transcribe_pin`), the unit may
    lock memory, and its cap grows by the model's size: locked pages count against it.
    """
    gib: int = contract.SERVICES["voice_memory_gib"]
    return _unit(
        JARVIS_UNIT,
        {
            "folders": _folders(),
            "wants_server": [] if remote else [f"Wants={STRATA_UNIT}"],
            **({} if pinned > 0 else {"pinned": []}),
        },
        jarvisctl=_jarvisctl(),
        after_server="" if remote else f" {STRATA_UNIT}",
        memory_gib=str(gib + (-(-pinned // (1 << 30)) if pinned > 0 else 0)),
    )


def speech_unit() -> str:
    """Return the `jarvis-speech.service` unit text (the speech process)."""
    return _unit(SPEECH_UNIT, {"folders": _folders()}, jarvisctl=_jarvisctl())


def update_units(checkout: Path, uv: str) -> dict[str, str]:
    """Return the texts of the daily update's timer and of its job, by unit.

    The job names the `uv` to use, for the `PATH` of a user unit may lack it.
    """
    program = exec_program(str(checkout / ".venv" / "bin" / "jarvisctl"))
    values = {"jarvisctl": program, "uv": environment_line(UPDATE_UV_ENV, uv)}
    return {
        UPDATE_UNIT: _unit(UPDATE_UNIT, {"folders": _folders()}, **values),
        UPDATE_TIMER: _unit(UPDATE_TIMER, {}),
    }


def is_ours(unit: str) -> bool:
    """Whether the file of `unit` describes itself as Jarvis's does, and did in every version."""
    lines: list[str] = contract.SERVICES["units"][unit]
    about = next(line for line in lines if line.startswith("Description="))
    try:
        return about in (unit_dir() / unit).read_text(encoding="utf-8")
    except OSError, ValueError:
        return False


def require_ours(*units: str) -> None:
    """Refuse when one of these units is there and somebody else wrote it.

    Raises:
        StrataSetupError: it names the file.
    """
    for unit in units:
        path = unit_dir() / unit
        if os.path.lexists(path) and not is_ours(unit):
            raise StrataSetupError(said("unit_of_user", path=path))


def write_speech_unit() -> Path:
    """Write `jarvis-speech.service` and return its path."""
    require_ours(SPEECH_UNIT)
    path = unit_dir() / SPEECH_UNIT
    _write_if_changed(path, speech_unit())
    return path


def voice_job(verb: Literal["start", "restart"], *, model_runs: bool) -> tuple[str, ...]:
    """Return what `systemctl` is told to start or restart the voice service and nothing more.

    Its unit wants the model server, so a plain start or restart would load a model that is off.
    Without what the unit wants, a start has to name its speech process: in the same call, for it
    stops at once while nobody needs it. A restart finds that process running and leaves it.
    """
    if model_runs:
        return (verb, JARVIS_UNIT)
    speech = verb == "start" and (unit_dir() / SPEECH_UNIT).is_file()
    units = (JARVIS_UNIT, SPEECH_UNIT) if speech else (JARVIS_UNIT,)
    return (verb, *units, "--job-mode=ignore-requirements")


def unit_dir() -> Path:
    """Return the user unit directory."""
    return paths.xdg_config_home() / "systemd" / "user"


def write_strata_unit(config: Config, key_file: Path) -> Path:
    """Write `jarvis-strata.service` alone and return its path; a ConfigError writes nothing."""
    require_ours(STRATA_UNIT)
    path = unit_dir() / STRATA_UNIT
    _write_if_changed(path, strata_unit(config, key_file))
    return path


def write_voice_unit() -> Path:
    """Install the remote client's voice unit without a local server dependency."""
    require_ours(JARVIS_UNIT)
    path = unit_dir() / JARVIS_UNIT
    _write_if_changed(path, jarvis_unit(remote=True))
    return path


def write_units(config: Config, key_file: Path, pinned: int = 0) -> list[Path]:
    """Write both unit files and return their paths; `pinned` as `jarvis_unit` takes it.

    Both texts are rendered, and so checked, before the first file is written: a ConfigError leaves
    the existing units untouched.
    """
    texts = (
        (STRATA_UNIT, strata_unit(config, key_file)),
        (JARVIS_UNIT, jarvis_unit(pinned=pinned)),
    )
    require_ours(STRATA_UNIT, JARVIS_UNIT)
    directory = unit_dir()
    written: list[Path] = []
    for name, text in texts:
        path = directory / name
        _write_if_changed(path, text)
        written.append(path)
    return written
