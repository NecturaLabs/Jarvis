"""Convert Jarvis's synthesized speech with the upstream offline RVC CLI."""

import logging
import os
import shutil
import tempfile
import wave
from pathlib import Path
from typing import TYPE_CHECKING

from jarvis import paths
from jarvis.audio import AudioError, AudioProgramStoppedError, run_audio_program

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.config import RvcConfig

log = logging.getLogger(__name__)

PCM_WIDTH = 2
MIN_RATE = 8000
MAX_RATE = 192000
OUTPUT_SLACK_S = 1


def _python(cfg: RvcConfig) -> Path:
    # Keep the venv interpreter's symlink path so Python finds its pyvenv.cfg.
    return cfg.directory / ".venv/bin/python" if cfg.python == Path() else cfg.python


def doctor_checks(cfg: RvcConfig) -> list[tuple[bool, str, str]]:
    """Check local RVC files without loading weights or running the installation."""
    if cfg.model == Path():
        return []
    python = _python(cfg)
    hubert = cfg.directory / "assets" / "hubert_base"
    files = [
        cfg.directory / "infer/cli.py",
        hubert / "config.json",
        hubert / "preprocessor_config.json",
        cfg.model,
    ]
    if cfg.f0_method == "rmvpe":
        files.append(cfg.directory / "assets/rmvpe/rmvpe.pt")
    if cfg.index != Path() and cfg.index_rate > 0:
        files.append(cfg.index)
    fix = "see docs/models.md#rvc-voice-conversion"
    return [
        (python.is_file() and os.access(python, os.X_OK), f"RVC Python {python}", fix),
        (shutil.which("ffmpeg") is not None, "FFmpeg for RVC", fix),
        *((path.is_file(), f"RVC file {path}", fix) for path in files),
        (
            any((hubert / name).is_file() for name in ("model.safetensors", "pytorch_model.bin")),
            f"RVC HuBERT weights in {hubert}",
            fix,
        ),
    ]


class RvcSpeech:
    """Apply the configured RVC model to one synthesized sentence at a time."""

    def __init__(self, cfg: RvcConfig) -> None:
        """Use the owner's prepared RVC checkout and Python environment."""
        super().__init__()
        self._cfg = cfg
        self._args = [
            str(_python(cfg)),
            "-E",
            "-m",
            "infer.cli",
            "--model",
            str(cfg.model),
            "--pitch",
            str(cfg.pitch),
            "--f0-method",
            cfg.f0_method,
            "--index-rate",
            str(cfg.index_rate if cfg.index != Path() else 0),
        ]
        if cfg.index != Path() and cfg.index_rate > 0:
            self._args += ["--index", str(cfg.index)]
        if cfg.speaker_id is not None:
            self._args += ["--speaker-id", str(cfg.speaker_id)]

    def convert(self, pcm: bytes, rate: int, stopped: Callable[[], bool]) -> tuple[bytes, int]:
        """Return converted PCM at the model's rate, or the source speech on failure."""
        if stopped():
            return pcm, rate
        try:
            return self._convert(pcm, rate, stopped)
        except AudioProgramStoppedError:
            return pcm, rate
        except (AudioError, OSError, ValueError, EOFError, wave.Error) as exc:
            log.warning("RVC conversion failed, using the source voice: %s", exc)
            return pcm, rate

    def _convert(self, pcm: bytes, rate: int, stopped: Callable[[], bool]) -> tuple[bytes, int]:
        runtime = paths.runtime_dir()
        runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="rvc-", dir=runtime) as tmp:
            source, target = Path(tmp) / "source.wav", Path(tmp) / "converted.wav"
            with wave.open(str(source), "wb") as wav:
                wav.setparams((1, PCM_WIDTH, rate, 0, "NONE", "not compressed"))
                wav.writeframes(pcm)
            code, errors = run_audio_program(
                [*self._args, "--input", str(source), "--output", str(target)],
                self._cfg.timeout_s,
                stopped,
                cwd=self._cfg.directory,
            )
            if code != 0:
                # Upstream's log can include the sentence's file paths and checkpoint metadata.
                # The final line is enough to diagnose CLI errors without logging the whole trace.
                detail = errors.strip().splitlines()[-1:] or ["no diagnostic"]
                msg = f"RVC CLI exited with status {code}: {detail[0]}"
                raise AudioError(msg)
            return _converted_pcm(target, len(pcm) / (rate * PCM_WIDTH))


def _converted_pcm(path: Path, source_s: float) -> tuple[bytes, int]:
    with wave.open(str(path), "rb") as wav:
        rate, frames = wav.getframerate(), wav.getnframes()
        if (
            wav.getnchannels() != 1
            or wav.getsampwidth() != PCM_WIDTH
            or not MIN_RATE <= rate <= MAX_RATE
            or not 0 < frames <= (source_s + OUTPUT_SLACK_S) * rate
        ):
            msg = "RVC returned an invalid mono PCM WAV"
            raise AudioError(msg)
        pcm = wav.readframes(frames)
    if len(pcm) != frames * PCM_WIDTH:
        msg = "RVC returned a truncated WAV"
        raise AudioError(msg)
    return pcm, rate
