"""What the `jarvisctl` commands share: the config, the model server's client, model files."""

import sys
from pathlib import Path
from typing import TYPE_CHECKING, Final

from jarvis import config, contract
from jarvis.model import ModelStatus
from jarvis_host import services
from jarvis_host.app import strata_model
from jarvis_host.choices import WAKE_SUFFIX

if TYPE_CHECKING:
    from jarvis.model import StrataModel


WAKE_DIR: Final[str] = contract.jarvisctl()["shown"]["wake_folder"]
VAD_MODEL = "vad/silero_vad.onnx"
AZURE_PYTHON: Final[str] = contract.doctor()["azure_python"]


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
    """Return the file Voxtype reads the speech model from; None when Jarvis cannot tell.

    None too with `audio.speech_server` set: Voxtype then transcribes nothing for Jarvis.
    """
    if audio.speech_server:
        return None
    from jarvis_host.audio import model_file  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need

    return model_file(audio.transcribe_engine, audio.transcribe_model)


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
