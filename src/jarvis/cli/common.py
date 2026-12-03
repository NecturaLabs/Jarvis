"""What the `jarvis` commands share: the config, logging, the model server's client, model files."""

import logging
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from jarvis import config, logfiles, paths, services
from jarvis.app import strata_model
from jarvis.model import ModelStatus

if TYPE_CHECKING:
    from jarvis.model import StrataModel

log = logging.getLogger(__name__)


MIB = 1 << 20
WAKE_DIR = "wake"
WAKE_SUFFIX = ".onnx"
VAD_MODEL = "vad/silero_vad.onnx"
AZURE_PYTHON = "azure-wake/venv/bin/python"


def azure_files(cfg: config.Config) -> tuple[Path, Path]:
    """Return the Azure keyword model file and the Python that runs its helper."""
    model = Path(cfg.audio.azure_keyword_model).expanduser()
    python = (
        Path(cfg.audio.azure_python).expanduser()
        if cfg.audio.azure_python
        else cfg.data_dir / AZURE_PYTHON
    )
    return model, python


def wake_files(cfg: config.Config) -> list[Path]:
    """Return the model file of each wake word `audio.wake_words` turns on."""
    folder = cfg.data_dir / WAKE_DIR
    return [folder / f"{name}{WAKE_SUFFIX}" for name in cfg.audio.wake_words]


# Libraries that log routine work at INFO: a line for every HTTP request (each model call and
# readiness check) and for every wake-word model load. Their warnings and errors still show.
QUIET_LIBRARIES = ("httpx", "livekit")


def _log_settings() -> logfiles.LoggingConfig:
    """Return the config's `[logging]`; the defaults when the config cannot be read."""
    try:
        return config.load().logging
    except config.ConfigError:
        return logfiles.LoggingConfig()


def setup_logging(
    process: str = "", *, stderr: Literal["level", "warnings", "none"] = "level"
) -> None:
    """Log to standard error (the journal for the services) and, for `process`, to the log files.

    The level is the config's `logging.level`, or `JARVIS_LOG_LEVEL`; INFO by default. Measurements
    and timings are DEBUG. With a `process` name (`run`, `chat`, `acp`, `ask`), every record at that
    level also goes to a JSON line in `<state>/logs/<local date>/` (`jarvis.logfiles`), labelled
    with the request it was made in. `stderr` says what reaches standard error: the records at the
    level, only the warnings (`jarvis ask` keeps its terminal quiet) or none (the chat window draws
    on the terminal).
    """
    settings = _log_settings()
    name = os.environ.get("JARVIS_LOG_LEVEL", "").strip().upper()
    named = logging.getLevelNamesMapping()
    level = named.get(name) or named[settings.level.upper()]
    if stderr != "none":
        logging.basicConfig(format="%(levelname)s %(name)s: %(message)s")
        if stderr == "warnings":
            for handler in logging.getLogger().handlers:
                if type(handler) is logging.StreamHandler:
                    handler.setLevel(max(level, logging.WARNING))
    logging.getLogger().setLevel(level)
    if name and name not in named:
        log.warning("JARVIS_LOG_LEVEL=%s is not a log level; logging at the configured level", name)
    for library in QUIET_LIBRARIES:
        logging.getLogger(library).setLevel(logging.WARNING)
    if process:
        logfiles.install(
            paths.logs_dir(),
            process,
            level=level,
            max_bytes=settings.max_file_mb * MIB,
            keep_days=settings.keep_days,
        )


def load_config() -> config.Config:
    """Return the config.

    Raises:
        SystemExit: it cannot be read; the reason is printed and the command ends with 2.
    """
    try:
        return config.load()
    except config.ConfigError as exc:
        print(f"jarvis: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc


def pinned_bytes(audio: config.AudioConfig) -> int:
    """Return how much speech model `audio.transcribe_pin` holds in memory: 0 when none."""
    path = speech_model_file(audio) if audio.transcribe_pin else None
    try:
        return path.stat().st_size if path is not None else 0
    except OSError:
        return 0


def speech_model_file(audio: config.AudioConfig) -> Path | None:
    """Return the file Voxtype reads the speech model from, or None when Jarvis cannot tell.

    A Parakeet, Cohere or GGUF model is the file the config names. A Whisper model is that too, or
    the file Voxtype downloaded for its name into its data folder, which Jarvis reads and never
    writes. Other engines keep their models in their own forms.
    """
    from jarvis.audio import FILE_ENGINES  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need

    engine, model = audio.transcribe_engine, audio.transcribe_model
    whisper = engine in {"", "whisper"}
    if not model or not (whisper or engine in FILE_ENGINES):
        return None
    if model.startswith("/"):
        return Path(model)
    return paths.xdg_data_home() / "voxtype" / "models" / f"ggml-{model}.bin" if whisper else None


def strata_client(cfg: config.Config) -> StrataModel:
    """Return the model server's client, with the key this config names."""
    return strata_model(cfg, services.read_key(cfg) or "")


def probe_strata(cfg: config.Config) -> ModelStatus:
    """Return the model server's state; unreachable, with why, when its key cannot be used."""
    try:
        key = services.read_key(cfg)
    except OSError, ValueError:
        return ModelStatus(reachable=False, latency_ms=0, issue="key could not be read")
    if not key:
        return ModelStatus(reachable=False, latency_ms=0, issue="key missing for this endpoint")
    return strata_model(cfg, key).probe()


def probe_fields(probe: ModelStatus, name: str) -> dict[str, object]:
    """Return a probe as a status answer's model fields; `name` when the server gave none."""
    return {
        "model": (probe.state or "unknown") if probe.reachable else "unreachable",
        "model_name": probe.name or name,
        "model_latency_ms": probe.latency_ms,
        "model_reachable": probe.reachable,
        "model_issue": probe.issue,
    }
