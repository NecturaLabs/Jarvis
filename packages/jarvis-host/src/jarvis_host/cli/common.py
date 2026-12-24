"""What the commands in Python share: the config and the files of the models."""

import sys
from pathlib import Path
from typing import TYPE_CHECKING, Final

from jarvis import config, contract
from jarvis_host.choices import WAKE_SUFFIX

if TYPE_CHECKING:
    from jarvis.model import ModelStatus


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


def speech_model_file(audio: config.AudioConfig) -> Path | None:
    """Return the file Voxtype reads the speech model from; None when Jarvis cannot tell.

    None too with `audio.speech_server` set: Voxtype then transcribes nothing for Jarvis.
    """
    if audio.speech_server:
        return None
    from jarvis_host.audio import model_file  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need

    return model_file(audio.transcribe_engine, audio.transcribe_model)


def probe_fields(probe: ModelStatus, name: str) -> dict[str, object]:
    """Return a probe as a status answer's model fields; `name` when the server gave none."""
    return {
        "model": (probe.state or "unknown") if probe.reachable else "unreachable",
        "model_name": probe.name or name,
        "model_latency_ms": probe.latency_ms,
        "model_reachable": probe.reachable,
        "model_issue": probe.issue,
    }
