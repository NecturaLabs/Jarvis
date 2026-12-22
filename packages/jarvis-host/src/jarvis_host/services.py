"""The Strata profile and the systemd user units Jarvis runs under.

`jarvis-strata.service` runs `strata serve` in the foreground with lazy loading: it starts without
the model, and `jarvis.service`, the voice loop, loads it when it starts. Strata's own notes and
per-request timings (no request text) go to the journal.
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
from typing import TYPE_CHECKING, cast

from jarvis import efforts, paths
from jarvis.config import ConfigError
from jarvis.files import write_atomic, write_atomic_bytes
from jarvis.jsonutil import obj
from jarvis.pictures import PICTURE_TOKENS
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
SPEECH_UNIT = "jarvis-speech.service"  # with `audio.speech_process`
WEBCHAT_UNIT = "jarvis-webchat.service"  # written by whoever serves the web chat, not by Jarvis

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_NEEDS_QUOTES = re.compile(r"""[\s"'\\;]""")
# A quantisation tag ending a model's name, as GGUF files and Strata write it (`-iq2_xs`, `-q8_0`,
# `-ud-q4_k_xl`, `-sq-15`, `-nvfp4-qad`), with any `-v31` revision after it.
_QUANT_TAG = re.compile(r"-(?:ud-)?(?:i?q\d\w*|sq-\d+|nvfp4(?:-[a-z]+)*)(?:-v\d+)?$", re.IGNORECASE)
_TITLE_CHARS = 26  # longer, a model list cuts the name or what follows it (80 columns)
# The memory check runs as an `ExecCondition=`, where any exit of 1 to 254 skips the start. This
# wrapper lets only the check's own refusal (`RAM_SHORT_EXIT`) through: a check that is missing,
# will not run or crashes (a moved venv exits 203) must not keep the model server from starting.
_SHELL = "/bin/sh"
_RM = "/bin/rm"
RAM_SHORT_EXIT = 75  # the unit's memory check exits with this (1 to 254 skips the start)
_FAIL_OPEN = f'"$@"; [ $? -eq {RAM_SHORT_EXIT} ] && exit {RAM_SHORT_EXIT}; exit 0'
_SETUP_ERROR = 2  # `jarvisctl run` exits with this when setup is missing; restarting cannot fix it


def _checked(value: str, what: str) -> str:
    """Return `value` when it is safe to write into a unit line.

    Raises:
        ConfigError: it holds a control character (a newline would add a directive) or ends in a
            backslash (which would continue the line).
    """
    if _CONTROL.search(value):
        msg = f"{what} holds a control character and cannot be written into a systemd unit"
        raise ConfigError(msg)
    if value.endswith("\\"):
        msg = f"{what} ends in a backslash and cannot be written into a systemd unit"
        raise ConfigError(msg)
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
        msg = f"{what} must be an absolute path, not {value!r}"
        raise ConfigError(msg)
    return exec_word(value, what)


_SIZE = re.compile(r"(\d+)([KMGT]?)")
_SIZE_UNITS = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}
MEMORY_MAX_PERCENT = 110  # `MemoryMax` is this share of `MemoryHigh`


def memory_limit(memory_high: str) -> str:
    """Return the `MemoryMax` that sits a tenth above `memory_high` (a size such as `40G`).

    The result is in the largest unit that holds it exactly, else in bytes rounded up.

    Raises:
        ConfigError: `memory_high` is not a number with an optional `K`, `M`, `G` or `T`.
    """
    found = _SIZE.fullmatch(memory_high)
    if found is None:
        msg = f"memory_max must be a number with an optional K, M, G or T, not {memory_high!r}"
        raise ConfigError(msg)
    amount = int(found[1]) * _SIZE_UNITS[found[2]]
    limit = -(-amount * MEMORY_MAX_PERCENT // 100)
    for unit in ("T", "G", "M", "K"):
        if limit and limit % _SIZE_UNITS[unit] == 0:
            return f"{limit // _SIZE_UNITS[unit]}{unit}"
    return str(limit)


# Sandboxing both units take. Left out on purpose, with why: `RestrictNamespaces` (the Azure helper
# runs under `unshare --map-current-user --net`), `MemoryDenyWriteExecute` (onnxruntime and
# Strata's HIP path may JIT), `ProtectHome` and `ProtectSystem` (config, state and models live under
# home and on other disks), `PrivateNetwork` and `IPAddressDeny` (Spotify, Open-Meteo, web reads),
# `RestrictRealtime` (not shown safe for `pw-record` and `pw-play`), and on the voice service
# `ProtectKernelModules` and `ProtectKernelLogs` (in a user unit they put the service in a private
# user namespace, which every program it starts inherits, Spotify included) and `UMask=0077` (a file
# the file tools write for the owner keeps the mode it asks for).
_HARDENING = """\
NoNewPrivileges=yes
LockPersonality=yes
RestrictSUIDSGID=yes
"""
# Strata and the speech process write nothing for the owner: whatever they create is private.
_HARDENING_PRIVATE = """\
UMask=0077
"""
# What only the voice service takes: it runs no model engine, whose GPU runtime is not shown to
# keep to this CPU's own system calls.
_HARDENING_VOICE = """\
SystemCallArchitectures=native
"""
# A game beside the units wins the processor: the weight is half the default (100).
_CPU_WEIGHT = 50
# `strata.keep_in_ram`: the unit's memory is never swapped, and the engine may lock its model in RAM
# (it asks for that limit itself). A user unit gets a limit only up to its user manager's hard
# one, 8 MiB unless that was raised (docs/configuration.md), and starts with that; the swap
# setting holds either way.
_KEEP_IN_RAM = """\
LimitMEMLOCK=infinity
MemorySwapMax=0
"""
# A unit that fails five times in 15 minutes stays `failed` (`jarvisctl start` resets it) instead of
# restarting for ever; for Strata every round would read the model again.
_START_LIMIT = """\
StartLimitIntervalSec=15min
StartLimitBurst=5
"""


def environment_line(name: str, value: str) -> str:
    """Return an `Environment=` line (specifiers doubled; `$` is literal there)."""
    assignment = f"{name}={_checked(value, name).replace('%', '%%')}"
    return f"Environment={_quoted(assignment) if _NEEDS_QUOTES.search(assignment) else assignment}"


def xdg_environment() -> str:
    """Keep settings, state and model paths consistent between the terminal and user units."""
    values = {
        "XDG_CONFIG_HOME": paths.xdg_config_home(),
        "XDG_DATA_HOME": paths.xdg_data_home(),
        "XDG_STATE_HOME": paths.xdg_state_home(),
    }
    return "".join(f"{environment_line(name, str(value))}\n" for name, value in values.items())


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

READER = "strata-vision"  # Strata's picture reader on the processor, in each engine folder
GPU_READER = "strata-vision-hip"  # the same reader on an AMD card, beside it
READER_THREADS_CAP = 16


class StrataSetupError(ConfigError):
    """Something the Strata profile needs is missing from the Strata install."""

    wordless = True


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


def _texts(value: object) -> Iterator[str]:
    """Yield every text in a loaded JSON value."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in cast("list[object]", value):
            yield from _texts(item)
    elif isinstance(value, dict):
        for item in cast("dict[str, object]", value).values():
            yield from _texts(item)


def stranded_files(config: Config, gone: Path) -> list[str]:
    """Return what the run configs still name inside `gone`, a Strata version folder to remove.

    It reads the run configs of both modes (`strata.run_config` and `strata.coding_run_config`)
    as `strata launch` wrote them. A text that `_moved_path` would move to the version in use is no
    problem; one it could not (the file is not in the version in use) would be a missing file after
    the removal, so the folder has to stay.
    """
    stranded: list[str] = []
    for path in {config.strata.run_config, config.strata.coding_run_config} - {Path()}:
        try:
            loaded: object = json.loads(path.read_text(encoding="utf-8"))
        except OSError, ValueError, RecursionError:
            continue
        for text in _texts(loaded):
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
        msg = f"no picture reader ({READER}) in {engines}; install the Strata engine first"
        raise StrataSetupError(msg)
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


def read_run_config(config: Config) -> RunConfig:
    """Read `strata.run_config`, without checking that the files it names are there.

    A model drive that is not mounted yet still gives its model's path (`missing_files` checks).

    Raises:
        StrataSetupError: the config is unset or unreadable, belongs on the backend, is not a
            Strata run config, names its model by a relative path, or picks its own listen address
            or port.
    """
    if config.strata.mode == "remote":
        msg = "the Strata run config is on the backend"
        raise StrataSetupError(msg)
    path = config.strata.run_config
    if path == Path():
        msg = (
            "strata.run_config is not set: run `strata launch` for the model, then "
            "`jarvisctl setup --run-config <its strata-<model>.json>`"
        )
        raise StrataSetupError(msg)
    try:
        loaded: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:  # the last: nested too deeply
        msg = f"cannot read the Strata run config {path}: {exc}"
        raise StrataSetupError(msg) from exc
    written = cast("dict[str, object]", loaded) if isinstance(loaded, dict) else {}
    data = cast("dict[str, object]", _current_paths(config, written))
    exe, raw = data.get("exe"), data.get("args")
    if not (isinstance(exe, str) and exe.startswith("component:strata-") and isinstance(raw, list)):
        msg = f"{path} is not a Strata run config (no Strata engine and arguments in it)"
        raise StrataSetupError(msg)
    run = RunConfig(path, data, tuple(str(a) for a in cast("list[object]", raw)))
    if run.model != Path() and not run.model.is_absolute():
        # A relative path would mean one place to the unit, the RAM guard and the doctor, and
        # another to the engine; no single folder is the right one to resolve it against.
        msg = (
            f"{path} names its model by a relative path ({run.model}); run `strata launch` "
            "for the model again, so the run config names it by its full path"
        )
        raise StrataSetupError(msg)
    for flag in ("--host", "--port"):
        if any(a == flag or a.startswith(f"{flag}=") for a in run.args):
            msg = f"{path} sets its own {flag}; Jarvis serves on 127.0.0.1 at strata.port"
            raise StrataSetupError(msg)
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
        msg = (
            f"the Strata run config {run.path} names files that are missing: {', '.join(missing)}; "
            "mount the model's drive, or run `strata launch` for the model again, then "
            "`jarvisctl setup`"
        )
        raise StrataSetupError(msg)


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
PROJECTION_FLAGS = (
    "--control-vector",
    "--control-vector-scaled",
    "--control-vector-layer-range",
    "--cvec-mode",
    "--cvec-dir",
)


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
        msg = (
            "strata.resident_experts needs an engine whose expert cache fills the card "
            f"(--expert-cache auto), which {run.path} does not use: turn it off for this model"
        )
        raise StrataSetupError(msg)
    if "--resident-experts" not in args:
        args = [*args, "--resident-experts"]
    if s.min_free_ram_mib:
        args = _with(args, "--ram-keep-gib", f"{s.min_free_ram_mib / 1024:.3g}")
    return args


def _sizes(s: StrataConfig, args: list[str]) -> list[str]:
    """Return the arguments with each size Jarvis's config sets; a size of 0 passes nothing."""
    sizes = (
        ("--vram-reserve-mib", s.vram_reserve_mib),
        ("--kv-resident", s.kv_resident),
        ("--conversation-cache-mib", s.conversation_cache_mib),
        ("--conversation-cache-slots", s.conversation_cache_slots),
        ("--conversation-cache-min-tokens", s.conversation_cache_min_tokens),
    )
    for flag, size in sizes:
        if size:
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
        msg = (
            "this model's engine fills the card with its expert cache (--expert-cache), which "
            "leaves no VRAM for a game: set strata.vram_reserve_mib (12000 holds "
            "Qwen3.8-Flash-Next at about 8 GiB on a 20 GB card, see docs/models.md)"
        )
        raise StrataSetupError(msg)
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
    picture until `vision_idle_s` without one ("elastic"), and makes at most `PICTURE_TOKENS` of a
    picture, the number Jarvis counts each one as. None: no reader beside the engine.
    """
    vision = run.data.get("vision")
    if not config.strata.pictures or not isinstance(vision, dict):
        return None
    threads = max(1, min((os.cpu_count() or 8) // 2, READER_THREADS_CAP))
    cpu = _reader(config, vision.get("exe") or vision.get("cpu_exe"))
    gpu = cpu.with_name(GPU_READER)
    on_card = config.strata.picture_reader == "gpu" and gpu.is_file()
    profile: dict[str, object] = {
        **cast("dict[str, object]", vision),
        "exe": str(gpu if on_card else cpu),
        "gpu": on_card,
        "threads": threads,
        "max_tokens": PICTURE_TOKENS,
        "elastic": True,
        "elastic_idle_s": config.strata.vision_idle_s,
    }
    if on_card:
        profile["cpu_exe"] = str(cpu)  # Strata reads on the processor when the card has no room
    else:
        profile.pop("cpu_exe", None)
    return profile


# Keys of Strata's run config that describe one launch, not the model; Jarvis sets its own.
_LAUNCH_KEYS = ("args_written", "args_derived", "engine_ready_s", "vision")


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
        msg = f"the run config's --expert-profile {seed} is not a file Jarvis can start from"
        raise StrataSetupError(msg)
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
        msg = f"cannot start the learned expert profile {learned} from {seed}: {exc}"
        raise StrataSetupError(msg) from exc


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
        log.warning("the model log %s could not be made private: %s", log_file, exc)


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
        msg = "the remote client has no Strata unit"
        raise StrataSetupError(msg)
    model = read_run_config(config).model if s.run_config != Path() else Path()
    condition = f"ConditionPathExists={_path(model, 'model file')}\n" if model != Path() else ""
    start = " ".join(
        [
            exec_program(strata_bin(config), "strata executable"),
            "serve --profile",
            exec_word(str(strata_profile_file()), "profile file"),
            "\\\n  --ready-file",
            exec_word(str(strata_ready_file()), "ready file"),
        ]
    )
    check = " ".join(
        [
            exec_program(_SHELL, "shell"),
            "-c",
            exec_word(_FAIL_OPEN, "memory check wrapper"),
            "sh",
            exec_program(sys.executable, "python executable"),
            "-I -m jarvis_host.ramguard --config",
            exec_word(str(paths.config_file()), "config file"),
            "--profile",
            exec_word(str(strata_profile_file()), "profile file"),
        ]
    )
    # A server killed outright (systemd-oomd sends SIGKILL) leaves its ready file, and `strata
    # serve` refuses to start beside one. Only this unit's own server writes it, and systemd runs
    # one at a time, so before a start it is always stale. `-`: a missing file is no failure.
    clear = f"-{exec_program(_RM, 'rm')} -f -- {exec_word(str(strata_ready_file()), 'ready file')}"
    memory = _path(s.memory_max, "memory_max")
    limit = memory_limit(memory)
    in_ram = _KEEP_IN_RAM if s.keep_in_ram else ""
    session = (
        ""
        if s.mode == "backend"
        else ("PartOf=graphical-session.target\nAfter=graphical-session.target\n")
    )
    target = "default.target" if s.mode == "backend" else "graphical-session.target"
    # `background.slice`, not `app.slice`: loading the model page-locks tens of GiB, and the
    # reclaim that takes counted as the apps' memory pressure there, so systemd-oomd (which
    # watches `app.slice` on Omarchy) killed the app reclaiming hardest beside it. The slice's
    # CPUWeight of 30 also leaves a game the bigger share of a CPU contest.
    return f"""[Unit]
Description=Strata model server for Jarvis
{session}{_START_LIMIT}{condition}
[Service]
Type=exec
{environment_line("STRATA_DATA_DIR", str(s.home))}
{environment_line("XDG_DATA_HOME", str(s.components_parent))}
Environment=PIPEWIRE_REMOTE=/nonexistent
Environment=PULSE_SERVER=unix:/nonexistent
EnvironmentFile={_path(key_file, "key file")}
ExecCondition={check}
ExecStartPre={clear}
ExecStart={start}
Restart=on-failure
RestartSec=5
RestartSteps=5
RestartMaxDelaySec=120
MemoryHigh={memory}
MemoryMax={limit}
{in_ram}CPUWeight={_CPU_WEIGHT}
Slice=background.slice
TimeoutStopSec=45
{_HARDENING}{_HARDENING_PRIVATE}
[Install]
WantedBy={target}
"""


VOICE_MEMORY_GIB = 4  # the voice service's own memory cap, without a pinned speech model


def jarvis_unit(*, remote: bool = False, pinned: int = 0) -> str:
    """Return the `jarvis.service` unit text (the voice loop).

    With `pinned` bytes of speech model held in memory (`audio.transcribe_pin`), the unit may
    lock memory, and its cap grows by the model's size: locked pages count against it.
    """
    gib = VOICE_MEMORY_GIB + (-(-pinned // (1 << 30)) if pinned > 0 else 0)
    lock = "LimitMEMLOCK=infinity\n" if pinned > 0 else ""
    exe = exec_program(str(Path(sys.executable).parent / "jarvisctl"), "jarvisctl executable")
    dependency = "\n" if remote else f" {STRATA_UNIT}\nWants={STRATA_UNIT}\n"
    return f"""[Unit]
Description=Jarvis voice agent
PartOf=graphical-session.target
After=graphical-session.target pipewire.service wireplumber.service{dependency}{_START_LIMIT}
[Service]
Type=exec
{xdg_environment()}ExecStart={exe} run
Restart=on-failure
RestartPreventExitStatus={_SETUP_ERROR}
RestartSec=5
RestartSteps=5
RestartMaxDelaySec=120
MemoryMax={gib}G
{lock}CPUWeight={_CPU_WEIGHT}
TimeoutStopSec=15
{_HARDENING}{_HARDENING_VOICE}
[Install]
WantedBy=graphical-session.target
"""


SPEECH_MEMORY_GIB = 8  # the speech process's cap: the voices, and Voxtype for the web's requests


def speech_unit() -> str:
    """Return the `jarvis-speech.service` unit text (the speech process).

    The voice service and the web chat's each bring it up and it ends with the last of them. A web
    server run in any other way wants it too (`webchat.sandbox.speech_wanted`). They go on without
    it: a crash restarts it for as long as it takes, soon at first. It plays nothing, so it has no
    way to PipeWire.
    """
    exe = exec_program(str(Path(sys.executable).parent / "jarvisctl"), "jarvisctl executable")
    users = f"{JARVIS_UNIT} {WEBCHAT_UNIT}"
    return f"""[Unit]
Description=Jarvis speech models
Before={users}
StopWhenUnneeded=yes
StartLimitIntervalSec=0

[Service]
Type=exec
{xdg_environment()}{environment_line("PIPEWIRE_REMOTE", "/nonexistent")}
{environment_line("PULSE_SERVER", "unix:/nonexistent")}
ExecStart={exe} speech
Restart=on-failure
RestartPreventExitStatus={_SETUP_ERROR}
RestartSec=1
RestartSteps=5
RestartMaxDelaySec=30
MemoryMax={SPEECH_MEMORY_GIB}G
CPUWeight={_CPU_WEIGHT}
TimeoutStopSec=15
{_HARDENING}{_HARDENING_PRIVATE}{_HARDENING_VOICE}
[Install]
WantedBy={users}
"""


def write_speech_unit() -> Path:
    """Write `jarvis-speech.service` and return its path."""
    path = unit_dir() / SPEECH_UNIT
    _write_if_changed(path, speech_unit())
    return path


def unit_dir() -> Path:
    """Return the user unit directory."""
    return paths.xdg_config_home() / "systemd" / "user"


def write_strata_unit(config: Config, key_file: Path) -> Path:
    """Write `jarvis-strata.service` alone and return its path; a ConfigError writes nothing."""
    path = unit_dir() / STRATA_UNIT
    _write_if_changed(path, strata_unit(config, key_file))
    return path


def write_voice_unit() -> Path:
    """Install the remote client's voice unit without a local server dependency."""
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
    directory = unit_dir()
    written: list[Path] = []
    for name, text in texts:
        path = directory / name
        _write_if_changed(path, text)
        written.append(path)
    return written
