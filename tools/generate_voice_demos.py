#!/usr/bin/env python3
# SPDX-FileCopyrightText: NecturaLabs and the Jarvis contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Generate static MP3 demo clips for every catalogued Kokoro voice in Jarvis Web.

Run with `uv run python tools/generate_voice_demos.py` (uses `jarvisctl say` and `ffmpeg`;
makes no sound). Writes `webchat-ui/public/voice-demos/<voice_id>.mp3`.
"""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from jarvis_host import voices

PREVIEW_LINE = "Hi, I'm Jarvis. This is how this voice sounds."
SAMPLE_RATE = 24_000
OUT_DIR = Path(__file__).resolve().parents[1] / "webchat-ui" / "public" / "voice-demos"


def _silent_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PIPEWIRE_REMOTE"] = "/nonexistent"
    env["PULSE_SERVER"] = "unix:/nonexistent"
    return env


def main() -> None:
    """Synthesize via `jarvisctl say` and encode one MP3 clip for each catalogued Kokoro voice.

    Raises:
        SystemExit: `ffmpeg` or `jarvisctl` is not available.
    """
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        msg = "ffmpeg is required to encode voice demo clips"
        raise SystemExit(msg)
    jarvis_bin = Path(sys.executable).parent / "jarvisctl"
    jarvis_cmd = str(jarvis_bin) if jarvis_bin.is_file() else shutil.which("jarvisctl")
    if jarvis_cmd is None:
        msg = "jarvisctl is required to speak the voice clips"
        raise SystemExit(msg)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    env = _silent_env()
    total_bytes = 0

    with tempfile.TemporaryDirectory(prefix="jarvis-voice-demos-") as tmp:
        tmp_dir = Path(tmp)
        for voice in voices.VOICES:
            if voice.prefix != voices.KOKORO:
                continue
            wav_path = tmp_dir / f"{voice.id}.wav"
            target = OUT_DIR / f"{voice.id}.mp3"
            subprocess.run(
                [
                    jarvis_cmd,
                    "say",
                    "--agent",
                    "--voice",
                    voice.id,
                    "--speed",
                    "1.0",
                    "--wav",
                    str(wav_path),
                    "--force",
                    PREVIEW_LINE,
                ],
                env=env,
                check=True,
                stdout=subprocess.DEVNULL,
            )
            subprocess.run(
                [
                    ffmpeg,
                    "-y",
                    "-loglevel",
                    "error",
                    "-i",
                    str(wav_path),
                    "-ac",
                    "1",
                    "-ar",
                    str(SAMPLE_RATE),
                    "-c:a",
                    "libmp3lame",
                    "-b:a",
                    "48k",
                    str(target),
                ],
                check=True,
            )
            wav_path.unlink(missing_ok=True)
            total_bytes += target.stat().st_size

    count = sum(1 for v in voices.VOICES if v.prefix == voices.KOKORO)
    print(f"Wrote {count} voice demos to {OUT_DIR} ({total_bytes / 1024:.1f} KiB total)")


if __name__ == "__main__":
    main()
