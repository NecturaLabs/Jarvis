"""The speech process as the voice service, songs, `say` and the commands around it use it."""

import argparse
import ast
import contextlib
import os
import signal
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast

import numpy as np
import pytest
from waiting import settle, wait_until

import jarvis_host
from jarvis import config, paths
from jarvis.config import Config, StrataConfig
from jarvis_host import installed, services
from jarvis_host.audio import make_synthesizer
from jarvis_host.cli import doctor, lifecycle, main, uninstall
from jarvis_host.cli import run as cli_run
from jarvis_host.cli import setup as cli_setup
from jarvis_host.sing.engines import speech_singer
from jarvis_host.speechproc import client as client_module
from jarvis_host.speechproc import remote, wire
from jarvis_host.speechproc.client import SpeechClient, SpeechProcessError
from jarvis_host.speechproc.server import serving
from jarvis_host.voice.acklines import Acknowledgements

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator

    from numpy.typing import NDArray

    from jarvis_host.kokoro import Timed

SAMPLE_RATE = 24_000

pytestmark = pytest.mark.usefixtures("host_namespace")


class _Kokoro:
    """Says each word as a tone of its own length."""

    made: list[tuple[str, float]] = []  # ruff: ignore[mutable-class-default]
    speaking = threading.Event()
    free = threading.Event()

    def __init__(self, model: Path, pack: Path, voice: str, **settings: object) -> None:
        del model, pack
        if voice == "bf_emma":
            msg = "no such voice in the pack"
            raise FileNotFoundError(msg)
        self.made.append((voice, cast("float", settings.get("speed", 1.0))))

    def pieces(
        self, text: str, between: Callable[[], object] = lambda: None
    ) -> Iterator[NDArray[np.int16]]:
        for word in text.split():
            between()
            self.speaking.set()
            assert self.free.wait(10)
            yield np.full(len(word) * 10, len(word), dtype=np.int16)

    def synthesize(self, text: str) -> NDArray[np.int16]:
        return np.concatenate([np.zeros(0, np.int16), *self.pieces(text)])

    @staticmethod
    def timed(
        text: str, *, speed: float = 1.0, between: Callable[[], object] = lambda: None
    ) -> list[Timed]:
        from jarvis_host.kokoro import Timed

        between()
        rng = np.random.default_rng(len(text))
        frames = np.array([3, 4], dtype=np.int64)
        audio = rng.standard_normal(400_000, np.float32) * np.float32(speed)  # over one message
        return [Timed(audio, ("a", "b"), frames, 600), Timed(audio[:7], ("c", "d"), frames, 0)]

    @staticmethod
    def symbols(text: str) -> tuple[str, ...]:
        return tuple(text)


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - none of these may load the real voice
def kokoro(monkeypatch: pytest.MonkeyPatch) -> type[_Kokoro]:
    _Kokoro.made = []
    _Kokoro.speaking.clear()
    _Kokoro.free.set()
    monkeypatch.setattr("jarvis_host.kokoro.Kokoro", _Kokoro)
    return _Kokoro


def _config(tmp_path: Path, **audio: object) -> Config:
    cfg = Config.model_validate({"data_dir": tmp_path / "models", "audio": audio})
    folder = cfg.data_dir / "voices" / "kokoro"
    folder.mkdir(parents=True, exist_ok=True)
    for name in ("kokoro-v1.0.onnx", "voices-v1.0.bin"):
        (folder / name).touch()
    return cfg


@pytest.fixture
def cfg(tmp_path: Path) -> Iterator[Config]:
    cfg = _config(tmp_path)
    yield cfg
    for lane in ("voice", "tool"):
        remote.shared(cfg, lane).close()


# --- the voice service --------------------------------------------------------------------------


def test_a_sentence_sounds_the_same_in_place_and_from_the_process(cfg: Config) -> None:
    here = make_synthesizer(cfg.data_dir, cfg.audio.synth_voice, cfg.audio.speech_speed)
    with serving(wire.socket_path()):
        there = cli_run.speech_synthesizer(cfg)
        for text in ("Good morning to you.", ""):
            assert there(text) == here(text)
    assert here("Good morning")[1] == SAMPLE_RATE


def test_the_voice_service_starts_without_the_process_and_speaks_once_it_is_there(
    cfg: Config, kokoro: type[_Kokoro], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_module, "BACKOFF_S", (0.01, 0.05))
    began = time.monotonic()
    speak = cli_run.speech_synthesizer(cfg, starting=True)
    assert time.monotonic() - began < 1
    settle(0.05)
    with serving(wire.socket_path()):
        assert wait_until(lambda: kokoro.made == [("af_heart", 1.0)])  # before a word is said
        assert speak("Hello")[0]
    assert kokoro.made == [("af_heart", 1.0)]


@pytest.mark.usefixtures("cfg")
def test_a_voice_that_cannot_be_loaded_is_not_switched_to(tmp_path: Path) -> None:
    with serving(wire.socket_path()), pytest.raises(OSError, match="no such voice"):
        cli_run.speech_synthesizer(_config(tmp_path, voice="kokoro:bf_emma"))


def test_a_sentence_cut_by_the_processs_end_is_said_whole_by_the_next(
    cfg: Config, kokoro: type[_Kokoro]
) -> None:
    said: list[bytes] = []
    with serving(wire.socket_path()) as first:
        speak = cli_run.speech_synthesizer(cfg)
        kokoro.free.clear()
        thread = threading.Thread(target=lambda: said.append(speak("one three")[0]))
        thread.start()
        assert kokoro.speaking.wait(5)
        first.close()
        kokoro.free.set()
        with serving(wire.socket_path()):
            thread.join(5)
    assert said == [np.array([3] * 30 + [5] * 50, dtype=np.int16).tobytes()]


def test_sentences_made_together_keep_their_own_sample_rates(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    halfway, done = threading.Event(), threading.Event()
    rates = {"slow": SAMPLE_RATE, "quick": 44_100}

    def spoken(_self: SpeechClient, text: str, *_: object, **__: object) -> Iterator[object]:
        if text in rates:
            yield text.encode(), rates[text]
        if text == "slow":
            halfway.set()
            assert done.wait(5)

    monkeypatch.setattr(SpeechClient, "spoken", spoken)
    monkeypatch.setattr(SpeechClient, "keep", lambda _self: None)
    speak = cli_run.speech_synthesizer(cfg, starting=True)
    said: list[tuple[bytes, int]] = []
    thread = threading.Thread(target=lambda: said.append(speak("slow")))
    thread.start()
    assert halfway.wait(5)
    assert speak("quick") == (b"quick", 44_100)
    done.set()
    thread.join(5)
    assert said == [(b"slow", SAMPLE_RATE)]
    assert speak("nothing") == (b"", SAMPLE_RATE)  # as the last one that had sound


def test_without_the_process_speaking_fails_at_once_as_a_missing_voice_does(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_module, "RECENT_S", 0.0)
    speak = cli_run.speech_synthesizer(cfg, starting=True)
    with pytest.raises(SpeechProcessError, match="not running"):
        speak("Hello")


def test_the_spoken_acknowledgements_are_made_once_the_voice_is_back() -> None:
    there = threading.Event()

    def render(text: str) -> tuple[bytes, int]:
        if not there.is_set():
            raise SpeechProcessError
        return text.encode(), SAMPLE_RATE

    lines = Acknowledgements(render, lambda *_: None, voice=int, name=str)
    assert not lines.wait_until_ready()
    there.set()
    assert not lines.wait_until_ready()  # the same voice is not tried again by itself
    lines.retry()
    assert lines.wait_until_ready()


def test_a_recording_is_cleaned_by_the_process_and_goes_as_it_is_without_it(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jarvis_host.speechproc.engine.for_hearing", lambda _folder: lambda s: s // 2
    )
    samples = np.arange(-30_000, 30_000, dtype=np.int16)
    clean = remote.cleaner(remote.shared(cfg, "voice"))
    with serving(wire.socket_path()):
        assert (clean(samples) == samples // 2).all()
        assert len(clean(samples[:0])) == 0
    assert (clean(samples) == samples).all()


# --- songs and `jarvisctl say` ------------------------------------------------------------------


def test_timed_speech_is_the_same_in_place_and_from_the_process(cfg: Config) -> None:
    voice = remote.RemoteKokoro(remote.shared(cfg, "tool"), "kokoro:af_heart")
    here = _Kokoro(Path(), Path(), "af_heart")
    with serving(wire.socket_path()):
        there = voice.timed("la la", speed=0.8)
        assert voice.symbols("hé") == ("h", "é")
    for one, other in zip(there, here.timed("la la", speed=0.8), strict=True):
        assert one.audio.dtype == other.audio.dtype
        assert (one.audio == other.audio).all()
        assert (one.frames == other.frames).all()
        assert (one.symbols, one.lead) == (other.symbols, other.lead)


def test_a_song_needs_no_voice_model_of_its_own(cfg: Config, kokoro: type[_Kokoro]) -> None:
    assert speech_singer(cfg, "voice").name == "speech"
    assert kokoro.made == []


@pytest.mark.parametrize("running", [True, False])
def test_say_speaks_with_the_process_when_it_runs_and_by_itself_when_not(
    tmp_path: Path, cfg: Config, monkeypatch: pytest.MonkeyPatch, *, running: bool
) -> None:
    config.save(cfg)
    asked: list[str] = []
    ask = SpeechClient.request

    def request(self: SpeechClient, does: str, *args: object, **kwargs: object) -> object:
        asked.append(does)
        return ask(self, does, *args, **kwargs)  # ty: ignore[invalid-argument-type] - as given

    monkeypatch.setattr(SpeechClient, "request", request)
    wav = tmp_path / "out.wav"
    with serving(wire.socket_path()) if running else contextlib.nullcontext():
        assert main(["say", "ab", "--wav", str(wav)]) == 0
    assert asked == (["load", "timed", "symbols"] if running else [])
    with wave.open(str(wav)) as spoken:
        assert spoken.getnframes() > 0


def test_say_tells_why_the_process_could_not_speak(
    tmp_path: Path, cfg: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config.save(cfg)

    def broken(*_: object, **__: object) -> None:
        msg = "the voice broke"
        raise ValueError(msg)

    monkeypatch.setattr(_Kokoro, "timed", broken)
    with serving(wire.socket_path()):
        assert main(["say", "ab", "--wav", str(tmp_path / "out.wav")]) == 1
    assert "the voice broke" in capsys.readouterr().err


# --- the process itself -------------------------------------------------------------------------


COMMAND = [
    sys.executable,
    "-c",
    "import sys; from jarvis_host.cli import main; sys.exit(main(['speech']))",
]


@contextlib.contextmanager
def _started() -> Generator[subprocess.Popen[str]]:
    with subprocess.Popen(COMMAND, stderr=subprocess.PIPE, text=True) as process:
        try:
            assert wait_until(wire.socket_path().exists, 20)
            yield process
        finally:
            process.kill()


def test_the_command_serves_until_it_is_told_to_stop(cfg: Config) -> None:
    config.save(cfg)
    with _started() as process, contextlib.closing(SpeechClient(cfg, "web")) as client:
        assert client.ask("status")["done"] is True
        second = subprocess.run(
            COMMAND,
            capture_output=True,
            text=True,
            check=False,
        )
        assert second.returncode == 2  # systemd does not start it again and again
        assert "already serving" in second.stderr
        process.send_signal(signal.SIGTERM)
        assert process.wait(10) == 0
        assert not wire.socket_path().exists()


def test_a_killed_process_leaves_a_socket_the_next_one_takes(cfg: Config) -> None:
    config.save(cfg)
    with contextlib.closing(SpeechClient(cfg, "web")) as client:
        with _started() as process, client.request("listen", {"request": False}) as asked:
            process.kill()
            process.wait(10)
            with pytest.raises(OSError, match="ended during"):
                asked.answer()
        assert wire.socket_path().exists()
        with serving(wire.socket_path()):
            assert client.ask("status")["done"] is True


def test_the_process_reports_no_usage_of_the_inference_library() -> None:
    code = "import jarvis_host.speechproc.server, os; print(os.environ['ORT_DISABLE_TELEMETRY'])"
    environment = {k: v for k, v in os.environ.items() if k != "ORT_DISABLE_TELEMETRY"}
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, env=environment
    )
    assert done.stdout.strip() == "1"


# --- its unit -----------------------------------------------------------------------------------


def _lines(text: str) -> list[str]:
    return text.splitlines()


def test_the_unit_lives_and_ends_with_its_users() -> None:
    lines = _lines(services.speech_unit())
    users = "jarvis.service jarvis-webchat.service"
    assert f"WantedBy={users}" in lines
    assert f"Before={users}" in lines
    assert "StopWhenUnneeded=yes" in lines
    assert not [line for line in lines if line.startswith("Requires=")]


def test_the_unit_has_the_voice_services_limits_and_comes_back_after_a_crash() -> None:
    lines, voice = _lines(services.speech_unit()), _lines(services.jarvis_unit())
    for name in ("CPUWeight", "NoNewPrivileges", "LockPersonality", "RestrictSUIDSGID"):
        (line,) = [one for one in voice if one.startswith(f"{name}=")]
        assert line in lines
    assert "SystemCallArchitectures=native" in lines
    assert "StartLimitIntervalSec=0" in lines
    assert "Restart=on-failure" in lines
    assert "RestartPreventExitStatus=2 127" in lines
    assert "Environment=PIPEWIRE_REMOTE=/nonexistent" in lines
    assert "UMask=0077" in lines  # it writes nothing for the owner, unlike the voice service


def test_the_voice_unit_does_not_name_the_process() -> None:
    assert services.SPEECH_UNIT not in services.jarvis_unit()


@pytest.fixture
def systemctl(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    calls: list[tuple[str, ...]] = []

    def run(*args: str) -> int:
        calls.append(args)
        return 0

    for module in (cli_setup, lifecycle):
        monkeypatch.setattr(module, "systemctl", run)
    monkeypatch.setattr(lifecycle, "unit_state", lambda _unit: "active")
    monkeypatch.setattr(lifecycle, "reset_failed", lambda *_units: None)
    return calls


def _served(mode: Literal["local", "backend"]) -> Config:
    return Config(strata=StrataConfig(mode=mode))


def test_setup_writes_the_unit_and_takes_it_away_where_only_the_model_is_served(
    systemctl: list[tuple[str, ...]],
) -> None:
    unit = services.unit_dir() / services.SPEECH_UNIT
    on, off = _served("local"), _served("backend")
    installed.record(units=(services.JARVIS_UNIT, services.SPEECH_UNIT))
    assert cli_setup.speech_unit(off) == ({}, 0)
    assert systemctl == []
    assert cli_setup.speech_unit(on) == ({services.SPEECH_UNIT: unit}, 0)
    assert unit.read_text(encoding="utf-8") == services.speech_unit()
    assert cli_setup.speech_unit(off) == ({}, 0)
    assert not unit.exists()
    record = installed.read()
    assert record is not None
    assert record.units == (services.JARVIS_UNIT,)
    assert systemctl == [
        ("enable", services.SPEECH_UNIT),
        ("disable", "--now", services.SPEECH_UNIT),
    ]


def _refuses(*_args: str) -> int:
    return 1


def _unreachable(*_args: str) -> int:
    raise FileNotFoundError


@pytest.mark.parametrize("systemctl", [_refuses, _unreachable])
def test_setup_says_when_systemd_does_not_take_the_unit(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    systemctl: Callable[..., int],
) -> None:
    unit = services.unit_dir() / services.SPEECH_UNIT
    installed.record(units=(services.SPEECH_UNIT,))
    monkeypatch.setattr(cli_setup, "systemctl", systemctl)
    on, off = _served("local"), _served("backend")
    assert cli_setup.speech_unit(on) == ({services.SPEECH_UNIT: unit}, 1)
    assert "could not enable" in capsys.readouterr().err
    assert cli_setup.speech_unit(off) == ({}, 1)
    assert "could not stop" in capsys.readouterr().err
    assert unit.is_file()  # it may still run: uninstall and the next setup find it
    record = installed.read()
    assert record is not None
    assert services.SPEECH_UNIT in record.units


def test_uninstall_stops_the_process_after_the_voice_and_before_the_model_server() -> None:
    units = list(uninstall.UNITS)
    at = units.index(services.SPEECH_UNIT)
    assert units.index(services.JARVIS_UNIT) < at < units.index(services.STRATA_UNIT)


@pytest.mark.parametrize("user", [services.JARVIS_UNIT, services.WEBCHAT_UNIT])
def test_the_doctor_checks_the_process_while_the_voice_or_the_web_chat_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, user: str
) -> None:
    running = [user]
    monkeypatch.setattr(
        doctor, "unit_state", lambda unit: "active" if unit in running else "inactive"
    )
    assert doctor.speech_process_checks(_served("backend"), no_service=False) == []
    on = _config(tmp_path)
    checks = doctor.speech_process_checks(on, no_service=False)
    assert [ok for ok, _, _ in checks] == [False, False]
    # A restart of the voice service would also start a model server that is off.
    assert checks[1][2] == f"systemctl --user restart {services.SPEECH_UNIT}, then jarvisctl logs"
    services.write_speech_unit()
    with serving(wire.socket_path()):
        checks = doctor.speech_process_checks(on, no_service=False)
    assert [ok for ok, _, _ in checks] == [True, True]
    assert len(doctor.speech_process_checks(on, no_service=True)) == 1
    running.clear()  # with both off it is rightly off
    assert [ok for ok, _, _ in doctor.speech_process_checks(on, no_service=False)] == [True]


def test_a_restart_of_jarvis_restarts_the_process_that_runs(
    systemctl: list[tuple[str, ...]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(paths, "profile", lambda: paths.SANDBOX)
    assert lifecycle.cmd_restart(argparse.Namespace()) == 0
    assert systemctl == [("restart", services.JARVIS_UNIT)]
    systemctl.clear()
    services.write_speech_unit()
    assert lifecycle.cmd_restart(argparse.Namespace()) == 0
    assert systemctl == [("try-restart", services.SPEECH_UNIT), ("restart", services.JARVIS_UNIT)]


# --- who may load what --------------------------------------------------------------------------

STACK = (
    "numpy",
    "onnxruntime",
    "piper_tts",
    "jarvis_host.audio",
    "jarvis_host.voice",
    "jarvis_host.kokoro",
    "jarvis_host.bluetts",
    "jarvis_host.pockettts",
    "jarvis_host.rvc",
    "jarvis_host.speechproc.engine",
    "jarvis_host.speechproc.bank",
    "jarvis_host.speechproc.dictation",
    "jarvis_host.speechproc.remote",
    "jarvis_host.speechproc.server",
)


def _imports(tree: ast.AST) -> Iterator[str]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            yield node.module
            yield from (f"{node.module}.{alias.name}" for alias in node.names)


def test_the_web_chat_imports_no_part_of_the_speech_stack() -> None:
    folder = Path(jarvis_host.__file__).parent / "webchat"
    files = sorted(folder.rglob("*.py"))
    assert files
    for file in files:
        for name in _imports(ast.parse(file.read_text(encoding="utf-8"))):
            assert not any(name == part or name.startswith(f"{part}.") for part in STACK), (
                f"{file.name} imports {name}: ask `speechproc.backend` for it"
            )
