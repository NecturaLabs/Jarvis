"""Keep one RVC model loaded and convert speech sent over a pipe (run by `jarvis_host.rvc`).

This file runs in the RVC WebUI's own Python (3.12 or newer), never in Jarvis's: Jarvis starts
it with `python -I rvc_worker.py <checkout> <model> …`, so nothing from Jarvis's package or the
user's site directory is importable here. It imports only the standard library, NumPy and the
checkout's own `infer` package.

The protocol is binary frames on stdin and stdout. A request is `HEADER` (magic, sample rate,
byte count) and then that many bytes of mono 16-bit PCM. A reply is `REPLY` (magic, status,
sample rate, byte count) and then the converted PCM, or a short UTF-8 error. The first reply,
sent once the model is loaded and has converted a moment of hum, is `READY`. Everything RVC
prints goes to stderr, so it cannot break a frame.
"""

import argparse
import importlib
import os
import struct
import sys
import wave
from pathlib import Path
from typing import Any, BinaryIO

import numpy as np

MAGIC = b"RVC1"
HEADER = struct.Struct("<4sII")  # magic, sample rate, PCM byte count
REPLY = struct.Struct("<4sBII")  # magic, status, sample rate, byte count
OK, FAILED, READY = 0, 1, 2
MAX_PCM_BYTES = 64 * 1024 * 1024  # about 20 minutes at 24 kHz: no sentence is that long
PCM_WIDTH = 2
WARM_UP_S = 0.5  # the hum converted before READY, so the first sentence loads nothing
WARM_UP_HZ = 150.0  # a speaking pitch: silence has no pitch, and RVC fails on it
WARM_UP_RATE = 16000


def parse(argv: list[str]) -> argparse.Namespace:
    """Read the checkout, the model and its settings from the command line."""
    parser = argparse.ArgumentParser(prog="rvc_worker")
    parser.add_argument("directory", type=Path)
    parser.add_argument("model", type=Path)
    parser.add_argument("--index", default="")
    parser.add_argument("--index-rate", type=float, default=0.75)
    parser.add_argument("--pitch", type=int, default=0)
    parser.add_argument("--f0-method", choices=["pm", "rmvpe"], default="rmvpe")
    parser.add_argument("--speaker-id", type=int)
    parser.add_argument("--work", type=Path, required=True)  # where its temporary files go
    return parser.parse_args(argv)


def _read(stream: BinaryIO, size: int) -> bytes | None:
    """Return exactly `size` bytes, or None at the end of the stream."""
    data = bytearray()
    while len(data) < size:
        chunk = stream.read(size - len(data))
        if not chunk:
            return None
        data += chunk
    return bytes(data)


def _reply(out: BinaryIO, status: int, rate: int, payload: bytes) -> None:
    out.write(REPLY.pack(MAGIC, status, rate, len(payload)) + payload)
    out.flush()


class Converter:
    """The loaded model, which converts one WAV file at a time."""

    def __init__(self, args: argparse.Namespace) -> None:
        """Load the model from the checkout `args.directory`."""
        super().__init__()
        cli: Any = importlib.import_module("infer.cli")
        modules: Any = importlib.import_module("infer.vc.modules")
        model = cli.resolve_model(str(args.model))
        os.environ["weight_root"] = str(model.parent)  # ruff: ignore[uncapitalized-environment-variables] - RVC's own name
        count, speakers = cli.load_model_metadata(model)
        self._speaker = cli.select_speaker(count, speakers, args.speaker_id)
        self._index = cli.resolve_index(args.index, model.name, self._speaker, args.index_rate)
        self._args = args
        self._vc = modules.VC(cli.create_config())
        self._vc.get_vc(model.name)

    def convert(self, source: Path) -> tuple[int, bytes]:
        """Return the sample rate and mono 16-bit PCM of `source` in the model's voice.

        Raises:
            RuntimeError: RVC returned no audio.
        """
        status, result = self._vc.vc_single(
            self._speaker,
            str(source),
            self._args.pitch,
            self._args.f0_method,
            self._index,
            self._args.index_rate,
            0,  # no resampling: the model's own rate
            1.0,  # RVC's default loudness envelope
            0.33,  # RVC's default protection of breaths and voiceless sounds
        )
        if not result or result[0] is None or result[1] is None:
            last = str(status).strip().splitlines()[-1:] or ["no audio"]
            raise RuntimeError(last[0])
        audio = np.asarray(result[1])
        if audio.dtype != np.int16:
            audio = (np.clip(audio, -1.0, 1.0) * 32767).astype(np.int16)
        return int(result[0]), audio.reshape(-1).tobytes()


def _write_wav(path: Path, pcm: bytes, rate: int) -> None:
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, PCM_WIDTH, rate, 0, "NONE", "not compressed"))
        wav.writeframes(pcm)


def _convert(converter: Converter, wav: Path, pcm: bytes, rate: int) -> tuple[int, bytes]:
    try:
        _write_wav(wav, pcm, rate)
        return converter.convert(wav)
    finally:
        wav.unlink(missing_ok=True)


def serve(converter: Converter, source: BinaryIO, out: BinaryIO, work: Path) -> None:
    """Answer requests on `source` until it ends."""
    wav = work / "source.wav"
    t = np.arange(int(WARM_UP_RATE * WARM_UP_S)) / WARM_UP_RATE
    hum = (0.3 * np.sin(2 * np.pi * WARM_UP_HZ * t) * 32767).astype(np.int16)
    _convert(converter, wav, hum.tobytes(), WARM_UP_RATE)
    _reply(out, READY, 0, b"")
    while (head := _read(source, HEADER.size)) is not None:
        magic, rate, size = HEADER.unpack(head)
        if magic != MAGIC or size > MAX_PCM_BYTES or size % PCM_WIDTH:
            _reply(out, FAILED, 0, b"malformed request")
            return
        pcm = _read(source, size)
        if pcm is None:
            return
        try:
            converted_rate, converted = _convert(converter, wav, pcm, rate)
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - one sentence's failure is reported, not fatal
            _reply(out, FAILED, 0, str(exc)[:500].encode("utf-8", errors="replace"))
            continue
        _reply(out, OK, converted_rate, converted)


def main(argv: list[str]) -> int:
    """Load the model, then convert speech until stdin closes."""
    args = parse(argv)
    out = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)  # RVC's own prints go to stderr
    os.environ["TORCH_FORCE_WEIGHTS_ONLY_LOAD"] = "1"  # a model file cannot run code when loaded
    os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
    directory = args.directory.resolve()
    sys.path.insert(0, str(directory))
    os.chdir(directory)
    sys.argv = [sys.argv[0]]  # RVC's config reads the command line
    converter = Converter(args)
    serve(converter, sys.stdin.buffer, out, args.work)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
