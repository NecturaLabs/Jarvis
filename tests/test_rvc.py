"""RVC voices: the kept worker, the protocol, failures, cancellation, the config and the catalogue.

The worker (`jarvis_host.rvc_worker`) runs for real, in this Python, over a stand-in RVC
checkout whose
`infer` package converts without PyTorch: a sentence's first bytes say what the stand-in does.
"""

import os
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError
from waiting import settle, wait_until

from jarvis import config, paths
from jarvis.operations import request_scope, validate_args
from jarvis_host import rvc, voices
from jarvis_host.audio import Speaker
from jarvis_host.rvc import RvcError, RvcSpeech

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

SOURCE_RATE = 24000
TARGET_RATE = 40000
SOURCE = b"\xe8\x03" * 2400  # 0.1 s
CONVERTED = b"\xd0\x07" * 4000  # 0.1 s at the target rate
SLOW = b"\x10\x27" * 4000

STAND_IN_CLI = """
import os
from pathlib import Path

def resolve_model(value):
    return Path(value)

def load_model_metadata(model):
    return 2, []

def select_speaker(count, speakers, requested):
    return 0 if requested is None else requested

def resolve_index(value, name, speaker, rate):
    return value if rate else ""

def create_config():
    return "config"
"""

STAND_IN_VC = """
import os
import signal
import time
import wave
from pathlib import Path

import numpy as np


HERE = Path(__file__).resolve().parents[2]
if (HERE / "broken").exists():
    raise RuntimeError("the stand-in model is broken")


class VC:
    def __init__(self, config):
        with (HERE / "loads").open("a") as log:
            log.write(" ".join([
                os.environ.get("TORCH_FORCE_WEIGHTS_ONLY_LOAD", "-"),
                str(Path.cwd() == HERE),
            ]) + "\\n")

    def get_vc(self, name):
        self.name = name

    def vc_single(self, sid, path, pitch, f0, index, rate, resample, rms, protect):
        with (HERE / "calls").open("a") as log:
            log.write(f"{self.name} {sid} {pitch} {f0} {Path(index).name} {rate}\\n")
        with wave.open(path, "rb") as wav:
            pcm = wav.readframes(wav.getnframes())
        if pcm.startswith(b"fail"):
            return "Status: failed\\nthe stand-in declined", (None, None)
        if pcm.startswith(b"wait"):
            (HERE / "started").touch()
            signal.pause()  # until the worker is stopped
        if pcm.startswith(b"slow"):
            time.sleep(0.5)  # a conversion that really takes longer than the owner waits
            return "ok", (40000, np.frombuffer(b"\\x10\\x27" * 4000, dtype=np.int16))
        if pcm.startswith(b"late"):
            time.sleep(0.5)  # a conversion that really outlasts its sentence's deadline
            return "ok", (40000, np.zeros(40000 * 5, dtype=np.int16))
        if pcm.startswith(b"long"):
            return "ok", (40000, np.zeros(40000 * 5, dtype=np.int16))
        return "ok", (40000, np.frombuffer(b"\\xd0\\x07" * 4000, dtype=np.int16))
"""


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    directory = tmp_path / "RVC checkout"
    (directory / "infer" / "vc").mkdir(parents=True)
    (directory / "infer" / "__init__.py").touch()
    (directory / "infer" / "vc" / "__init__.py").touch()
    (directory / "infer" / "cli.py").write_text(STAND_IN_CLI, encoding="utf-8")
    (directory / "infer" / "vc" / "modules.py").write_text(STAND_IN_VC, encoding="utf-8")
    return directory


def _voice(tmp_path: Path, **changes: object) -> config.RvcVoiceConfig:
    fields: dict[str, object] = {
        "model": tmp_path / "voice.pth",
        "index": tmp_path / "added voice.index",
        "pitch": -3,
        "speaker_id": 1,
        "about": "a test voice",
    }
    return config.RvcVoiceConfig.model_validate(fields | changes)


def _rvc(checkout: Path, voice: config.RvcVoiceConfig, **changes: object) -> config.RvcConfig:
    fields: dict[str, object] = {
        "directory": checkout,
        "python": Path(sys.executable),
        "timeout_s": 5.0,
        "voices": {"test": voice},
    }
    return config.RvcConfig.model_validate(fields | changes)


@pytest.fixture
def speech(checkout: Path, tmp_path: Path) -> Iterator[RvcSpeech]:
    converter = RvcSpeech(_rvc(checkout, _voice(tmp_path)), _voice(tmp_path))
    yield converter
    converter.close()


def _never() -> bool:
    return False


def _gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def test_the_model_loads_once_and_converts_every_sentence(
    speech: RvcSpeech, checkout: Path
) -> None:
    first = speech.convert(SOURCE, SOURCE_RATE, _never)
    second = speech.convert(SOURCE, SOURCE_RATE, _never)

    assert first == second == (CONVERTED, TARGET_RATE)
    # one load, with model files limited to weights, run from the checkout
    assert (checkout / "loads").read_text(encoding="utf-8").splitlines() == ["1 True"]
    calls = (checkout / "calls").read_text(encoding="utf-8").splitlines()
    # the warm-up, then the two sentences, each with the voice's settings
    assert calls == ["voice.pth 1 -3 rmvpe added voice.index 0.75"] * 3


def test_a_voice_without_an_index_converts_without_one(checkout: Path, tmp_path: Path) -> None:
    voice = _voice(tmp_path, index=Path(), speaker_id=None, pitch=0)
    converter = RvcSpeech(_rvc(checkout, voice, f0_method="pm"), voice)
    try:
        assert converter.convert(SOURCE, SOURCE_RATE, _never) == (CONVERTED, TARGET_RATE)
    finally:
        converter.close()

    assert (checkout / "calls").read_text(encoding="utf-8").splitlines()[
        -1
    ] == "voice.pth 0 0 pm  0.0"


def test_the_speaker_plays_the_converted_sentence_at_its_rate(
    speech: RvcSpeech, tmp_path: Path
) -> None:
    played = tmp_path / "played.pcm"
    rates: list[int] = []

    def player(rate: int) -> list[str]:
        rates.append(rate)
        script = (
            "import sys, pathlib; pathlib.Path(sys.argv[1]).write_bytes(sys.stdin.buffer.read())"
        )
        return [sys.executable, "-c", script, str(played)]

    speaker = Speaker(lambda _text: (SOURCE, SOURCE_RATE), player=player, converter=speech)
    try:
        speaker.say("Hello")
    finally:
        speaker.stop()

    assert rates == [TARGET_RATE]
    assert played.read_bytes() == CONVERTED


def test_a_failed_sentence_uses_base_speech_until_the_worker_restarts(
    checkout: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    now = [100.0]
    voice = _voice(tmp_path)
    speech = RvcSpeech(_rvc(checkout, voice), voice, clock=lambda: now[0])
    failing = b"fail" + SOURCE
    try:
        assert speech.convert(failing, SOURCE_RATE, _never) == (failing, SOURCE_RATE)
        assert "the stand-in declined" in caplog.text
        now[0] += rvc.RETRY_S
        assert speech.convert(SOURCE, SOURCE_RATE, _never) == (CONVERTED, TARGET_RATE)
    finally:
        speech.close()
    assert len((checkout / "loads").read_text(encoding="utf-8").splitlines()) == 2


def test_audio_that_does_not_fit_the_sentence_is_refused_and_the_voice_rests(
    checkout: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    now = [100.0]
    voice = _voice(tmp_path)
    converter = RvcSpeech(_rvc(checkout, voice), voice, clock=lambda: now[0])
    long = b"long" + SOURCE
    try:
        assert converter.convert(long, SOURCE_RATE, _never) == (long, SOURCE_RATE)
        assert "does not fit the sentence" in caplog.text
        now[0] += rvc.RETRY_S - 1
        assert converter.convert(SOURCE, SOURCE_RATE, _never) == (SOURCE, SOURCE_RATE)
        assert len((checkout / "loads").read_text(encoding="utf-8").splitlines()) == 1
        now[0] += 2
        assert converter.convert(SOURCE, SOURCE_RATE, _never) == (CONVERTED, TARGET_RATE)
    finally:
        converter.close()


def test_a_cancelled_sentence_returns_at_once_and_its_late_reply_is_not_used(
    speech: RvcSpeech,
) -> None:
    speech.start()
    stop = threading.Event()
    threading.Timer(0.1, stop.set).start()
    started = time.monotonic()

    slow = b"slow" + SOURCE
    assert speech.convert(slow, SOURCE_RATE, stop.is_set) == (slow, SOURCE_RATE)
    assert time.monotonic() - started < 0.4

    # The abandoned sentence's audio (SLOW) is read and dropped; this sentence gets its own.
    assert speech.convert(SOURCE, SOURCE_RATE, _never) == (CONVERTED, TARGET_RATE)


def test_a_late_reply_bigger_than_the_pipe_is_read_after_its_deadline_passed(
    checkout: Path, tmp_path: Path
) -> None:
    now = [100.0]
    voice = _voice(tmp_path)
    speech = RvcSpeech(_rvc(checkout, voice), voice, clock=lambda: now[0])
    try:
        speech.start()
        pid = speech.worker_pid
        stop = threading.Event()
        threading.Timer(0.1, stop.set).start()
        late = b"late" + SOURCE
        assert speech.convert(late, SOURCE_RATE, stop.is_set) == (late, SOURCE_RATE)
        # The worker writes its 400 kB reply, far more than a pipe holds, while the owner is
        # quiet for longer than a sentence may take.
        settle(1.0)
        now[0] += 60  # well past the 5 s `_rvc` allows a sentence

        assert speech.convert(SOURCE, SOURCE_RATE, _never) == (CONVERTED, TARGET_RATE)
        assert speech.worker_pid == pid
    finally:
        speech.close()


def test_hush_ends_a_conversion_before_anything_plays(speech: RvcSpeech, checkout: Path) -> None:
    rates: list[int] = []

    def player(rate: int) -> list[str]:
        rates.append(rate)
        return ["true"]

    speaker = Speaker(
        lambda _text: (b"wait" + SOURCE, SOURCE_RATE), player=player, converter=speech
    )
    try:
        speaker.queue("Hello")
        assert wait_until((checkout / "started").exists, 10)
        speaker.hush()
        speaker.wait()
    finally:
        speaker.stop()

    assert rates == []


def test_a_worker_that_runs_too_long_is_ended_and_the_base_voice_speaks(
    checkout: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    voice = _voice(tmp_path)
    converter = RvcSpeech(_rvc(checkout, voice, timeout_s=0.5), voice)
    converter.start()
    pid = converter.worker_pid
    assert pid is not None
    waiting = b"wait" + SOURCE
    try:
        assert converter.convert(waiting, SOURCE_RATE, _never) == (waiting, SOURCE_RATE)
    finally:
        converter.close()

    assert "took longer than 0.5 s" in caplog.text
    assert _gone(pid)
    assert not list(paths.runtime_dir().glob("rvc-*/source.wav"))


def test_a_model_that_cannot_load_fails_the_start_with_the_workers_last_words(
    checkout: Path, tmp_path: Path
) -> None:
    (checkout / "broken").touch()
    voice = _voice(tmp_path)
    converter = RvcSpeech(_rvc(checkout, voice), voice)

    with pytest.raises(RvcError, match="the stand-in model is broken"):
        converter.start()
    assert converter.convert(SOURCE, SOURCE_RATE, _never) == (SOURCE, SOURCE_RATE)


def test_close_ends_the_worker_and_converts_nothing_after(speech: RvcSpeech) -> None:
    speech.start()
    pid = speech.worker_pid
    assert pid is not None

    speech.close()

    assert _gone(pid)
    assert speech.convert(SOURCE, SOURCE_RATE, _never) == (SOURCE, SOURCE_RATE)


def test_a_new_voice_closes_the_converter_it_replaces() -> None:
    closed: list[str] = []

    class Converter:
        def __init__(self, name: str) -> None:
            super().__init__()
            self.name = name

        @staticmethod
        def convert(pcm: bytes, rate: int, stopped: Callable[[], bool]) -> tuple[bytes, int]:
            del stopped
            return pcm, rate

        def close(self) -> None:
            closed.append(self.name)

    speaker = Speaker(
        lambda _text: (b"", SOURCE_RATE), player=lambda _rate: ["true"], converter=Converter("old")
    )
    speaker.set_synthesizer(lambda _text: (b"", SOURCE_RATE), Converter("new"))
    assert closed == ["old"]
    speaker.stop()
    assert closed == ["old", "new"]


def test_the_worker_imports_nothing_from_jarvis_or_the_environment(tmp_path: Path) -> None:
    voice = _voice(tmp_path)
    cmd = rvc.worker_command(_rvc(tmp_path, voice), voice, tmp_path / "work")

    assert cmd[1] == "-I"
    assert cmd[2] == str(Path(rvc.__file__).with_name("rvc_worker.py"))
    assert "--index" in cmd
    assert "import jarvis" not in rvc.WORKER.read_text(encoding="utf-8")
    assert "from jarvis" not in rvc.WORKER.read_text(encoding="utf-8")


def test_the_doctor_checks_the_speaking_rvc_voice_without_loading_it(
    checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(checkout))
    voice = _voice(tmp_path)
    audio = config.AudioConfig(voice="rvc:test", rvc=_rvc(checkout, voice))
    hubert = checkout / "assets" / "hubert_base"
    hubert.mkdir(parents=True)
    for name in ("config.json", "preprocessor_config.json", "pytorch_model.bin"):
        (hubert / name).touch()
    voice.model.touch()

    missing = [label for ok, label, _ in rvc.doctor_checks(audio) if not ok]
    assert missing == [
        "FFmpeg for RVC",
        f"RVC file {checkout / 'assets/rmvpe/rmvpe.pt'}",
        f"RVC file {voice.index}",
    ]
    (checkout / "ffmpeg").touch(mode=0o700)
    (checkout / "assets/rmvpe").mkdir()
    (checkout / "assets/rmvpe/rmvpe.pt").touch()
    voice.index.touch()
    assert all(ok for ok, _, _ in rvc.doctor_checks(audio))
    assert rvc.doctor_checks(config.AudioConfig(rvc=audio.rvc)) == []


def test_rvc_voices_round_trip_in_the_config_file(checkout: Path, tmp_path: Path) -> None:
    audio = config.AudioConfig(voice="rvc:test", rvc=_rvc(checkout, _voice(tmp_path)))
    target = tmp_path / "config.toml"

    config.save(config.Config(audio=audio), target)

    loaded = config.load(target).audio
    assert loaded == audio
    assert loaded.synth_voice == "kokoro:am_michael"
    assert loaded.rvc_voice == _voice(tmp_path)


def test_the_voice_must_name_a_declared_rvc_voice(checkout: Path, tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="names no voice"):
        config.AudioConfig(voice="rvc:other", rvc=_rvc(checkout, _voice(tmp_path)))


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"model": Path("voice.pth")}, "absolute path of a .pth"),
        ({"model": Path("/models/voice.onnx")}, "absolute path of a .pth"),
        ({"index": Path("/models/voice.faiss")}, "absolute path of an .index"),
        ({"base": "rvc:test"}, "Kokoro or Piper"),
    ],
)
def test_an_rvc_voice_needs_a_model_file_and_a_spoken_base(
    tmp_path: Path, changes: dict[str, object], error: str
) -> None:
    with pytest.raises(ValidationError, match=error):
        _voice(tmp_path, **changes)


def test_rvc_voices_need_an_absolute_checkout_and_a_plain_name(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="directory must be an absolute path"):
        _rvc(Path("rvc"), _voice(tmp_path))
    with pytest.raises(ValidationError, match="String should match pattern"):
        config.RvcConfig(directory=tmp_path, voices={"Bad Name": _voice(tmp_path)})


def test_the_catalogue_lists_rvc_voices_and_set_voice_offers_them(
    checkout: Path, tmp_path: Path
) -> None:
    rvc_cfg = _rvc(checkout, _voice(tmp_path))
    listed = voices.catalogue(rvc_cfg)

    base = voices.VOICES + voices.BLUETTS_VOICES
    assert listed[: len(base)] == base
    (added,) = listed[len(base) :]
    assert (added.setting, added.choice, added.summary) == (
        "rvc:test",
        "rvc:test",
        "a test voice (RVC)",
    )
    assert voices.find("rvc:test", rvc_cfg) == voices.find("TEST", rvc_cfg) == added
    assert voices.find("kokoro:test", rvc_cfg) is None
    assert voices.find("rvc:test") is None

    chosen: list[voices.Voice] = []
    op = voices.VoiceControl("kokoro:bm_george", chosen.append, rvc_cfg).operation()
    assert "rvc:test (test): a test voice (RVC)" in op.description
    with request_scope(foreign=False, words="Use the test voice"):
        assert op.run(validate_args(op, {"voice": "rvc:test"})).ok
    assert chosen == [added]


def test_a_kokoro_voice_wins_over_an_rvc_voice_of_the_same_name(
    checkout: Path, tmp_path: Path
) -> None:
    rvc_cfg = config.RvcConfig(directory=checkout, voices={"bf_emma": _voice(tmp_path)})

    assert voices.find("bf_emma", rvc_cfg) == voices.find("bf_emma")
    found = voices.find("rvc:bf_emma", rvc_cfg)
    assert found is not None
    assert found.setting == "rvc:bf_emma"


def test_an_rvc_voice_sings_with_its_base_kokoro_voice(checkout: Path, tmp_path: Path) -> None:
    from jarvis_host.sing.engines import kokoro_voice  # ruff: ignore[import-outside-top-level] - loads the singing modules

    voice = _voice(tmp_path, base="kokoro:bf_emma")
    cfg = config.Config(audio=config.AudioConfig(voice="rvc:test", rvc=_rvc(checkout, voice)))

    assert kokoro_voice(cfg) == "bf_emma"


def test_the_worker_writes_its_temporary_files_in_jarvis_runtime_folder(speech: RvcSpeech) -> None:
    speech.start()

    assert not list(paths.runtime_dir().glob("rvc-*/source.wav"))
    assert paths.runtime_dir().stat().st_mode & 0o777 == 0o700


def test_idle_time_does_not_expire_an_already_warm_worker(checkout: Path, tmp_path: Path) -> None:
    now = [100.0]
    voice = _voice(tmp_path)
    speech = RvcSpeech(_rvc(checkout, voice), voice, clock=lambda: now[0])
    try:
        speech.warm()
        pid = speech.worker_pid
        assert pid is not None
        assert wait_until(
            lambda: (
                (checkout / "calls").exists()
                and not list(paths.runtime_dir().glob("rvc-*/source.wav"))
            ),
            10,
        )
        now[0] += rvc.START_TIMEOUT_S + 1

        assert speech.convert(SOURCE, SOURCE_RATE, _never) == (CONVERTED, TARGET_RATE)
        assert speech.worker_pid == pid
    finally:
        speech.close()
