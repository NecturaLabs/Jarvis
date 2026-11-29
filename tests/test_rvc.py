"""Exercise offline sentence conversion with a stand-in for the RVC Python module."""

from __future__ import annotations

import sys
import threading
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from jarvis import config, paths
from jarvis.audio import Speaker
from jarvis.rvc import RvcSpeech, doctor_checks

if TYPE_CHECKING:
    from collections.abc import Callable

SOURCE_RATE = 24000
TARGET_RATE = 40000
SOURCE = b"\xe8\x03" * 240
CONVERTED = b"\xd0\x07" * 400


@pytest.fixture
def rvc_config(tmp_path: Path) -> config.RvcConfig:
    directory = tmp_path / "RVC checkout"
    cli = directory / "infer" / "cli.py"
    cli.parent.mkdir(parents=True)
    cli.write_text(
        f"""
import argparse
import sys
import time
import wave
from pathlib import Path

parser = argparse.ArgumentParser()
for name in ("model", "index", "index-rate", "pitch", "speaker-id", "f0-method", "input", "output"):
    parser.add_argument("--" + name)
args = parser.parse_args()
assert Path.cwd() == Path({str(directory)!r})
assert (args.pitch, args.f0_method, args.speaker_id) == ("-3", "pm", "1")
assert (args.index, args.index_rate) == ({str(tmp_path / "added voice.index")!r}, "0.75")
assert args.model == {str(tmp_path / "voice.pth")!r}
source = Path(args.input)
assert source.parent.stat().st_mode & 0o777 == 0o700
with wave.open(args.input, "rb") as wav:
    mode = wav.readframes(wav.getnframes())
    assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (1, 2, {SOURCE_RATE})
if mode == b"wait":
    Path("started").touch()
    time.sleep(120)
if mode == b"fail":
    sys.exit("fixture declined conversion")
if mode == b"invalid!":
    Path(args.output).write_bytes(b"broken")
    sys.exit(0)
assert mode == {SOURCE!r}
with wave.open(args.output, "wb") as wav:
    wav.setparams((1, 2, {TARGET_RATE}, 0, "NONE", "not compressed"))
    wav.writeframes({CONVERTED!r})
""",
        encoding="utf-8",
    )
    return config.RvcConfig(
        directory=directory,
        python=Path(sys.executable),
        model=tmp_path / "voice.pth",
        index=tmp_path / "added voice.index",
        pitch=-3,
        speaker_id=1,
    )


def test_speech_plays_at_the_converted_rate(rvc_config: config.RvcConfig, tmp_path: Path) -> None:
    played = tmp_path / "played.pcm"
    rates: list[int] = []

    def player(rate: int) -> list[str]:
        rates.append(rate)
        return [
            sys.executable,
            "-c",
            (
                "import sys; from pathlib import Path;"
                "Path(sys.argv[1]).write_bytes(sys.stdin.buffer.read())"
            ),
            str(played),
        ]

    speaker = Speaker(
        lambda _text: (SOURCE, SOURCE_RATE),
        player=player,
        convert=RvcSpeech(rvc_config).convert,
    )
    try:
        speaker.say("Hello")
    finally:
        speaker.stop()
    assert rates == [TARGET_RATE]
    assert played.read_bytes() == CONVERTED
    assert not list(paths.runtime_dir().glob("rvc-*"))


@pytest.mark.parametrize(
    ("pcm", "error"),
    [(b"fail", "fixture declined conversion"), (b"invalid!", "RVC conversion failed")],
)
def test_failed_conversion_uses_the_source_speech_and_cleans_up(
    rvc_config: config.RvcConfig, pcm: bytes, error: str, caplog: pytest.LogCaptureFixture
) -> None:
    assert RvcSpeech(rvc_config).convert(pcm, SOURCE_RATE, lambda: False) == (pcm, SOURCE_RATE)
    assert error in caplog.text
    assert not list(paths.runtime_dir().glob("rvc-*"))


def test_hush_cancels_conversion_before_playback(rvc_config: config.RvcConfig) -> None:
    started = rvc_config.directory / "started"
    event = threading.Event()
    rates: list[int] = []

    def convert(pcm: bytes, rate: int, stopped: Callable[[], bool]) -> tuple[bytes, int]:
        def check() -> bool:
            if started.exists():
                event.set()
            return stopped()

        return RvcSpeech(rvc_config).convert(pcm, rate, check)

    def player(rate: int) -> list[str]:
        rates.append(rate)
        return ["true"]

    speaker = Speaker(lambda _text: (b"wait", SOURCE_RATE), player=player, convert=convert)
    try:
        speaker.queue("Hello")
        assert event.wait(5)
        speaker.hush()
        speaker.wait()
    finally:
        speaker.stop()
    assert rates == []
    assert not list(paths.runtime_dir().glob("rvc-*"))


def test_rvc_doctor_checks_files_without_loading_them(
    rvc_config: config.RvcConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(rvc_config.directory))
    hubert = rvc_config.directory / "assets" / "hubert_base"
    hubert.mkdir(parents=True)
    for name in ("config.json", "preprocessor_config.json", "pytorch_model.bin"):
        (hubert / name).touch()
    rvc_config.model.touch()
    missing = [label for ok, label, _ in doctor_checks(rvc_config) if not ok]
    assert missing == ["FFmpeg for RVC", f"RVC file {rvc_config.index}"]
    ffmpeg = rvc_config.directory / "ffmpeg"
    ffmpeg.touch(mode=0o700)
    rvc_config.index.touch()
    assert all(ok for ok, _, _ in doctor_checks(rvc_config))
    assert doctor_checks(config.RvcConfig()) == []


def test_rvc_config_round_trips_in_toml(rvc_config: config.RvcConfig, tmp_path: Path) -> None:
    cfg = config.Config(audio=config.AudioConfig(rvc=rvc_config))
    target = tmp_path / "config.toml"
    config.save(cfg, target)
    assert config.load(target).audio.rvc == rvc_config


def test_an_enabled_rvc_model_needs_an_absolute_path(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match=r"audio\.rvc\.model must be an absolute path"):
        config.RvcConfig(directory=tmp_path, model=Path("voice.pth"))
