"""What the voice service asks of the model server's setup: its units, run config, key and mode.

`jarvis-ctl` writes the units and the Strata profile (`host-rs/services`, which says why they are as
they are). `contracts/services.json` holds the words of each refusal, for this and for that.
"""

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, cast

from jarvis import contract, efforts, paths
from jarvis.config import ConfigError
from jarvis.jsonutil import obj
from jarvis.secretfile import (
    read_api_key,
    read_private,
    remote_key,
)

if TYPE_CHECKING:
    from jarvis.config import Config

STRATA_UNIT = "jarvis-strata.service"
JARVIS_UNIT = "jarvis.service"
SPEECH_UNIT = "jarvis-speech.service"  # wherever Jarvis listens or serves its web chat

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


def said(name: str, /, **about: object) -> str:
    """Return the sentence `name` of the contract about these things."""
    words: str = contract.SERVICES["said"][name]
    return words.format(**about)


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


log = logging.getLogger(__name__)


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


def _current_path(config: Config, value: str) -> str:
    """Return `value` moved to the version in use; each file of a `FILE:SCALE,...` value moves."""
    parts = [_split_scale(part) for part in value.split(",")]
    if len(parts) == 1 and not parts[0][1]:
        return _moved_path(config, value)
    return ",".join(_moved_path(config, name) + scale for name, scale in parts)


def _moved_path(config: Config, value: str) -> str:
    """Return `value` moved to the version in use when it names a Strata version that is gone.

    A run config `strata launch` wrote names files inside the Control and engine of its day
    (`control/0.1.66/data/...`); once an update has removed that version, the same file of the
    Control in use, or of the newest engine of the same build, stands in for it. A path whose
    version is still installed, or whose file the newer version lacks, is left as it is.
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
    if (parent / parts[at]).exists():
        return value
    if parts[0] == "control":
        current = control_folder(config)
    else:
        build = parts[at].partition("-")[2]
        same = [d.name for d in parent.glob(f"*-{build}") if d.is_dir()] if build else []
        current = max(same, key=version_key, default="")
    moved = parent.joinpath(current, *parts[at + 1 :]) if current else None
    return str(moved) if moved is not None and moved.exists() else value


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


def voice_restart(*, model_runs: bool) -> tuple[str, ...]:
    """Return what `systemctl` is told to restart the voice service and nothing more.

    Its unit wants the model server, so a plain restart would load a model that is off.
    """
    return ("restart", JARVIS_UNIT, *(() if model_runs else ("--job-mode=ignore-requirements",)))


def unit_dir() -> Path:
    """Return the user unit directory."""
    return paths.xdg_config_home() / "systemd" / "user"
