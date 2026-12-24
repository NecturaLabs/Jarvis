"""The `jarvis` command, run against a throw-away home: never the owner's config or services."""

import io
import json
import logging
import os
import signal
import stat
import subprocess
import sys
import threading
import tomllib
import types
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import TYPE_CHECKING, Self

import numpy as np
import pytest
from python_commands import main as python_main
from python_commands import spoken

from jarvis import (
    config,
    paths,
)
from jarvis.agent import Hooks, Progress
from jarvis.audit import AuditLog
from jarvis.operations import OperationError, request_scope, validate_args
from jarvis_host import audio as audio_module
from jarvis_host import (
    control,
    logsetup,
    models,
    mutes,
    voices,
)
from jarvis_host import paths as host_paths
from jarvis_host import voice as voice_module
from jarvis_host.cli import common as cli_common
from jarvis_host.cli import frontends as cli_frontends
from jarvis_host.cli import run as cli_run
from jarvis_host.cli import speech as cli_speech
from jarvis_host.cli import units as cli_units
from jarvis_host.pc.hearing import Listening
from jarvis_host.speechproc import remote
from jarvis_host.voice import PcListener
from jarvis_host.wakeclips import WakeClips

if TYPE_CHECKING:
    from pathlib import Path

    from numpy.typing import NDArray

    from jarvis_host.audio import Converter


real_systemctl = cli_units.systemctl


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point every XDG folder at `tmp_path` and stand in for systemd."""
    host_paths.activate()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))

    def inactive(_unit: str) -> str:
        return "inactive"

    def systemctl(*_args: str) -> int:
        return 0

    monkeypatch.setattr(cli_units, "unit_state", inactive)
    monkeypatch.setattr(cli_units, "systemctl", systemctl)
    return tmp_path


pytestmark = pytest.mark.usefixtures("home")


@pytest.fixture
def logger_levels() -> Iterator[None]:
    """Put back the levels `setup_logging` sets, for the tests after this one."""
    names = ("", *logsetup.QUIET_LIBRARIES)
    before = {name: logging.getLogger(name).level for name in names}
    yield
    for name, level in before.items():
        logging.getLogger(name).setLevel(level)


@pytest.mark.usefixtures("logger_levels")
def test_the_service_logs_at_info_and_hides_library_request_traces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("JARVIS_LOG_LEVEL", raising=False)

    logsetup.setup_logging()

    assert logging.getLogger().level == logging.INFO
    assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)
    assert not logging.getLogger("livekit.wakeword.model").isEnabledFor(logging.INFO)
    assert logging.getLogger("httpx").isEnabledFor(logging.WARNING)
    assert logging.getLogger("jarvis_host.voice").isEnabledFor(logging.INFO)
    assert not logging.getLogger("jarvis_host.voice").isEnabledFor(logging.DEBUG)


@pytest.mark.usefixtures("logger_levels")
@pytest.mark.parametrize(
    ("value", "level"),
    [("debug", logging.DEBUG), ("WARNING", logging.WARNING), ("loud", logging.INFO)],
)
def test_jarvis_log_level_sets_the_service_s_level_and_a_wrong_one_keeps_info(
    monkeypatch: pytest.MonkeyPatch, value: str, level: int
) -> None:
    monkeypatch.setenv("JARVIS_LOG_LEVEL", value)

    logsetup.setup_logging()

    assert logging.getLogger().level == level
    assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)


@pytest.mark.parametrize(
    ("sha256", "licence"),
    [
        ("71f3cbc1f7cc0f30d09d41cfa924c0060827ebc33bf15ace7e86661e856f0160", "Apache-2.0"),
        (
            "b1a82259702816a5330d7bd7607cd9676b11780e79ff7348c21103ff3ce49bd0",
            "LicenseRef-Qwen-Community-License-1.0",
        ),
        ("6589eff47f9c20bc3a032faa3d449f10bf4f04a84cc6b2ee8a44d51d2b6fc677", "Apache-2.0"),
    ],
)
def test_each_picture_reader_pin_is_the_release_strata_names(sha256: str, licence: str) -> None:
    (pin,) = [m for m in models.KNOWN_MODELS if m.role == "vision" and m.sha256 == sha256]
    assert pin.licence == licence


def test_the_default_speech_model_is_whisper_large_v3_turbo() -> None:
    audio = config.AudioConfig()

    assert (audio.transcribe_engine, audio.transcribe_model) == ("whisper", "large-v3-turbo")


def test_a_config_command_clears_a_failed_state_before_restarting_jarvis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The start limit counts restarts too: five config changes in 15 minutes must not leave the
    # voice service stopped.
    calls: list[tuple[str, ...]] = []

    def systemctl(*args: str) -> int:
        calls.append(args)
        return 0

    monkeypatch.setattr(cli_units, "systemctl", systemctl)

    def active(_unit: str) -> str:
        return "active"

    monkeypatch.setattr(cli_units, "unit_state", active)

    cli_units.restart_if_running()

    assert calls == [("reset-failed", "jarvis.service"), ("restart", "jarvis.service")]


def _transcribed(monkeypatch: pytest.MonkeyPatch, text: str) -> list[tuple[str, Path | None]]:
    heard: list[tuple[str, Path | None]] = []

    def transcribe(
        _samples: object,
        _engine: str,
        _model: str,
        hint: str,
        *,
        settings: Path | None = None,
        hide_card: bool = False,
    ) -> str:
        del hide_card
        heard.append((hint, settings))
        return text

    monkeypatch.setattr(audio_module, "transcribe", transcribe)
    return heard


SAMPLES = np.zeros(1600, dtype=np.int16)


def test_requests_are_transcribed_with_the_hint_and_answers_without(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    heard = _transcribed(monkeypatch, "pause")
    request, answer = cli_run.transcribers(config.Config(), lambda: "Jarvis. play, pause.")

    assert request(SAMPLES) == "pause"
    assert answer(SAMPLES) == "pause"

    settings = paths.config_dir() / "voxtype.toml"
    assert [hint for hint, _ in heard] == ["Jarvis. play, pause.", ""]
    assert {used for _, used in heard} == {settings}
    assert settings.read_text() == audio_module.voxtype_settings(
        8, short_window=True, languages=["en"]
    )


@pytest.mark.parametrize("card", [True, False])
def test_a_request_is_heard_in_the_full_window_on_the_card_and_the_short_one_off_it(
    monkeypatch: pytest.MonkeyPatch, card: bool
) -> None:
    # 2026-12-09: "What time is it? What time is it?" was heard where it was said once: the window
    # cut to the clip makes Whisper repeat itself, and saves nothing on the card.
    asked: list[object] = []
    used: list[tuple[bool, bool]] = []

    def on_card(*about: object) -> bool:
        asked.append(about)
        return card

    def transcribe(*_args: object, settings: Path, hide_card: bool) -> str:
        whisper = tomllib.loads(settings.read_text(encoding="utf-8"))["whisper"]
        used.append((whisper["context_window_optimization"], hide_card))
        return "pause"

    monkeypatch.setattr("jarvis_host.audio.cardroom.on_card", on_card)
    monkeypatch.setattr(audio_module, "transcribe", transcribe)
    cfg = config.Config()
    request, _ = cli_run.transcribers(cfg, lambda: "")

    request(SAMPLES)

    assert asked == [("whisper", cli_common.speech_model_file(cfg.audio))]
    assert used == [(not card, not card)]


def test_another_engine_is_never_kept_from_the_card(monkeypatch: pytest.MonkeyPatch) -> None:
    hidden: list[object] = []

    def transcribe(*_args: object, **options: object) -> str:
        hidden.append(options["hide_card"])
        return "pause"

    monkeypatch.setattr(audio_module, "transcribe", transcribe)
    audio = config.AudioConfig(transcribe_engine="gguf", transcribe_model="/m/q.gguf")
    request, _ = cli_run.transcribers(config.Config(audio=audio), lambda: "")

    request(SAMPLES)

    assert hidden == [False]


def test_a_transcript_in_a_language_not_configured_is_not_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """English heard as Chinese is dropped, not answered, with English the only language."""
    _transcribed(monkeypatch, "\u4f60\u597d")
    request, answer = cli_run.transcribers(config.Config(), lambda: "")

    assert not request(SAMPLES)
    assert not answer(SAMPLES)


@pytest.mark.parametrize(
    "text",
    [
        # What Qwen3-ASR wrote with `language = "en"` pinned, for French, Portuguese and Dutch
        # speech made with Kokoro (2026-12-03).
        "Effacez le contexte, s'il vous plaît.",
        "Talvez amanhã eu possa ir ao mercado.",
        "Ik wil graaf Morgan naar de markt gaan.",
    ],
)
def test_a_transcript_in_another_latin_letter_language_is_not_accepted(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    """Regression (#117): the pinned language is only a hint, and these were taken as requests."""
    _transcribed(monkeypatch, text)
    request, answer = cli_run.transcribers(config.Config(), lambda: "")

    assert not request(SAMPLES)
    assert not answer(SAMPLES)


@pytest.mark.parametrize(
    "text",
    [
        "Play La Vie en Rose.",
        "Put on something by Los Del Rio.",
        "What's the weather in São Paulo today?",
        "Clear the context, please.",
    ],
)
def test_english_naming_something_in_another_language_is_accepted(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    _transcribed(monkeypatch, text)
    request, _ = cli_run.transcribers(config.Config(), lambda: "")

    assert request(SAMPLES) == text


def test_with_several_languages_another_latin_language_is_heard_again_in_the_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    said = iter(["Talvez amanhã eu possa ir ao mercado.", "Maybe tomorrow I can go to the market."])
    used: list[Path | None] = []

    def transcribe(
        _samples: object,
        _engine: str,
        _model: str,
        _hint: str,
        *,
        settings: Path | None,
        **_: object,
    ) -> str:
        used.append(settings)
        return next(said)

    monkeypatch.setattr(audio_module, "transcribe", transcribe)
    audio = config.AudioConfig(transcribe_languages=["en", "he"])
    request, _ = cli_run.transcribers(config.Config(audio=audio), lambda: "")

    assert request(SAMPLES) == "Maybe tomorrow I can go to the market."
    first, pinned = used  # heard, then heard again pinned
    assert pinned is not None
    assert pinned != first
    assert 'language = "en"' in pinned.read_text()


def test_with_several_languages_a_foreign_transcript_is_heard_again_in_the_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    said = iter(["\u4f60\u597d", "hello there"])
    used: list[Path | None] = []

    def transcribe(
        _samples: object,
        _engine: str,
        _model: str,
        _hint: str,
        *,
        settings: Path | None,
        **_: object,
    ) -> str:
        used.append(settings)
        return next(said)

    monkeypatch.setattr(audio_module, "transcribe", transcribe)
    audio = config.AudioConfig(transcribe_languages=["en", "fr"])
    request, _ = cli_run.transcribers(config.Config(audio=audio), lambda: "")

    assert request(SAMPLES) == "hello there"
    pinned = used[1]
    assert pinned is not None
    assert pinned != used[0]
    assert 'language = "en"' in pinned.read_text()


def test_the_settings_written_for_voxtype_are_private_in_a_private_folder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _transcribed(monkeypatch, "pause")
    paths.config_dir().mkdir(parents=True)
    paths.config_dir().chmod(0o755)

    cli_run.transcribers(config.Config(), lambda: "")

    settings = paths.config_dir() / "voxtype.toml"
    assert stat.S_IMODE(settings.stat().st_mode) == 0o600
    assert stat.S_IMODE(paths.config_dir().stat().st_mode) == 0o700


def test_a_gguf_engine_gets_its_model_in_jarvis_settings_and_no_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only Whisper reads `--initial-prompt`; the other engines would ignore the hint."""
    heard = _transcribed(monkeypatch, "pause")
    audio = config.AudioConfig(transcribe_engine="parakeet", transcribe_model="/m/p.gguf")
    request, _ = cli_run.transcribers(config.Config(audio=audio), lambda: "Jarvis. play.")

    request(SAMPLES)

    assert not heard[0][0]
    settings = (paths.config_dir() / "voxtype.toml").read_text()
    assert settings == audio_module.voxtype_settings(
        8, short_window=True, engine="parakeet", model="/m/p.gguf", languages=["en"]
    )


def test_the_gguf_backend_setting_reaches_jarvis_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    _transcribed(monkeypatch, "pause")
    audio = config.AudioConfig(
        transcribe_engine="gguf", transcribe_model="/m/q.gguf", transcribe_backend="cpu"
    )
    request, _ = cli_run.transcribers(config.Config(audio=audio), lambda: "")

    request(SAMPLES)

    settings = (paths.config_dir() / "voxtype.toml").read_text()
    assert settings == audio_module.voxtype_settings(
        8, short_window=True, engine="gguf", model="/m/q.gguf", backend="cpu", languages=["en"]
    )


def test_a_transcript_that_only_repeats_the_hint_is_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hint = "Jarvis. play, pause, skip, queue songs."
    _transcribed(monkeypatch, "play, pause, skip, queue songs.")
    request, _ = cli_run.transcribers(config.Config(), lambda: hint)

    assert not request(SAMPLES)


def test_without_the_vocabulary_hint_requests_get_none(monkeypatch: pytest.MonkeyPatch) -> None:
    heard = _transcribed(monkeypatch, "pause")
    cfg = config.Config(audio=config.AudioConfig(vocabulary_hint=False))
    request, _ = cli_run.transcribers(cfg, lambda: "Jarvis.")

    request(SAMPLES)

    assert not heard[0][0]


class _Part:
    """A stand-in for a device or listener: records that it was started and stopped."""

    def __init__(self, *_args: object, **kwargs: object) -> None:
        super().__init__()
        self.kwargs = kwargs
        self.started = False
        self.stopped = threading.Event()

    def start(self) -> Self:
        self.started = True
        return self

    def stop(self) -> None:
        graph = self.kwargs.get("graph")
        if isinstance(graph, _Part):
            graph.stop()
        self.stopped.set()

    @staticmethod
    def dictating() -> bool | None:
        return False

    @staticmethod
    def meeting() -> bool:
        return False

    voice = 0  # as the speaker's, whose lines the spoken acknowledgements are made with

    @staticmethod
    def render(_text: str) -> tuple[bytes, int]:
        return b"\x00\x01", 24000

    @staticmethod
    def play_clip(_pcm: bytes, _rate: int, _started: Callable[[], None] | None = None) -> None:
        pass


@dataclass
class _Run:
    """What `cmd_run` built and did, with a voice loop scripted by the test."""

    handlers: dict[int, Callable[[int, object], None]] = field(
        default_factory=dict[int, Callable[[int, object], None]]
    )
    parts: list[_Part] = field(default_factory=list[_Part])
    kinds: dict[str, list[_Part]] = field(default_factory=dict[str, list[_Part]])
    refresh: list[threading.Event] = field(default_factory=list[threading.Event])
    warmed: threading.Event = field(default_factory=threading.Event)
    primed: threading.Event = field(default_factory=threading.Event)
    loops: list[dict[str, object]] = field(default_factory=list[dict[str, object]])
    audit: AuditLog = field(default_factory=lambda: AuditLog(None))
    listening: list[Listening | None] = field(default_factory=list[Listening | None])
    pc_inputs: list[PcListener | None] = field(default_factory=list[PcListener | None])
    vias: list[object] = field(default_factory=list[object])
    voice_controls: list[voices.VoiceControl | None] = field(
        default_factory=list[voices.VoiceControl | None]
    )
    watch: object = field(default_factory=object)  # the service's screen watches, as built

    def part(self, *args: object, **kwargs: object) -> _Part:
        made = _Part(*args, **kwargs)
        self.parts.append(made)
        return made

    def maker(self, kind: str) -> Callable[..., _Part]:
        def make(*args: object, **kwargs: object) -> _Part:
            made = self.part(*args, **kwargs)
            self.kinds.setdefault(kind, []).append(made)
            return made

        return make


def _cmd_run(
    monkeypatch: pytest.MonkeyPatch,
    body: Callable[[_Run, Callable[[], bool]], None],
    cfg: config.Config | None = None,
    run: _Run | None = None,
    *,
    switcher: SimpleNamespace | None = None,
) -> tuple[_Run, int]:
    run = run or _Run()
    for name in (
        "Microphone",
        "Speaker",
        "Vad",
        "WakeWord",
        "AppAudio",
        "GraphWatch",
        "VoxtypeWatch",
    ):
        monkeypatch.setattr(audio_module, name, run.maker(name))

    def no_voice(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(audio_module, "make_synthesizer", no_voice)
    _transcribed(monkeypatch, "")

    def signal_handler(signum: int, handler: Callable[[int, object], None]) -> None:
        run.handlers[signum] = handler

    monkeypatch.setattr(cli_run.signal, "signal", signal_handler)
    monkeypatch.setattr(cli_run, "load_config", lambda: cfg or config.Config())
    model = SimpleNamespace(
        warm=lambda **_kw: run.warmed.set() or True,  # a stand-in
        is_loaded=lambda: True,
        load=lambda: True,
        status=lambda: "failed",  # what a suspend can leave behind
        file_missing=lambda: False,
    )
    ops = SimpleNamespace(start_refresh=run.refresh.append)

    agent = SimpleNamespace(
        prime=run.primed.set, prime_if_changed=lambda: False, prime_conversation=lambda: None
    )
    jarvis = SimpleNamespace(
        agent=agent,
        answers=agent,
        model=model,
        ops=ops,
        hint=lambda: "",
        audit=run.audit,
        switcher=switcher,
        watch=run.watch,
    )

    def build(
        _cfg: config.Config,
        *,
        listening: Listening | None = None,
        voice_control: voices.VoiceControl | None = None,
        **_kwargs: object,
    ) -> SimpleNamespace:
        run.listening.append(listening)
        run.vias.append(_kwargs.get("via"))
        run.voice_controls.append(voice_control)
        return jarvis

    monkeypatch.setattr(cli_run, "build", build)

    class Loop:
        state = "idle"

        def __init__(self, *_args: object, **kwargs: object) -> None:
            super().__init__()
            run.loops.append(kwargs)

        @staticmethod
        def set_pc_listener(pc: PcListener | None) -> None:
            pc_mute = run.loops[0]["pc_mute"]
            assert isinstance(pc_mute, mutes.PcMute)
            pc_mute.enable(enabled=pc is not None)
            run.pc_inputs.append(pc)

        @staticmethod
        def run(should_stop: Callable[[], bool]) -> None:
            body(run, should_stop)

    monkeypatch.setattr(voice_module, "VoiceLoop", Loop)
    return run, python_main(["run"])


@pytest.mark.parametrize("on", [False, True])
def test_the_voice_service_keeps_wake_clips_only_when_asked_and_closes_them_as_it_stops(
    monkeypatch: pytest.MonkeyPatch, *, on: bool
) -> None:
    closed: list[WakeClips] = []
    close = WakeClips.close

    def closing(clips: WakeClips) -> None:
        closed.append(clips)
        close(clips)

    monkeypatch.setattr(WakeClips, "close", closing)
    cfg = config.Config(audio=config.AudioConfig(keep_wake_clips=on))

    def body(run: _Run, _should_stop: Callable[[], bool]) -> None:
        clips = run.loops[0]["clips"]
        assert isinstance(clips, WakeClips) is on

    run, code = _cmd_run(monkeypatch, body, cfg)

    assert code == 0
    assert closed == ([run.loops[0]["clips"]] if on else [])


def test_a_second_voice_service_refuses_to_start_before_it_opens_the_microphone(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Two would both listen and act on the same request.
    lock = cli_run.voice_service_lock()
    assert lock is not None

    def body(_run: _Run, _should_stop: Callable[[], bool]) -> None:
        pytest.fail("the voice loop ran")

    try:
        run, code = _cmd_run(monkeypatch, body)
    finally:
        os.close(lock)

    assert code == 1
    assert not run.kinds.get("Microphone")
    assert "already running" in capsys.readouterr().err


def test_the_voice_service_makes_what_an_older_version_left_open_private(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config.save(config.Config())
    paths.config_file().chmod(0o644)
    paths.config_dir().chmod(0o755)
    seen: list[int] = []

    def body(_run: _Run, _should_stop: Callable[[], bool]) -> None:
        seen.append(stat.S_IMODE(paths.config_file().stat().st_mode))
        seen.append(stat.S_IMODE(paths.config_dir().stat().st_mode))

    _, code = _cmd_run(monkeypatch, body)

    assert code == 0
    assert seen == [0o600, 0o700]


def test_a_voice_service_can_start_again_once_the_last_one_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ran: list[bool] = []

    def body(_run: _Run, _should_stop: Callable[[], bool]) -> None:
        ran.append(True)

    for _ in range(2):
        _, code = _cmd_run(monkeypatch, body)
        assert code == 0

    assert ran == [True, True]


@pytest.mark.parametrize("installed", [True, False])
def test_the_spoken_voice_change_saves_only_after_the_new_voice_loads(
    monkeypatch: pytest.MonkeyPatch, *, installed: bool
) -> None:
    old = config.Config(audio=config.AudioConfig(speech_speed=1.2))
    config.save(old)
    loaded: list[str] = []
    swapped: list[Callable[[str], tuple[bytes, int]]] = []

    def speak(_text: str) -> tuple[bytes, int]:
        return b"", 24000

    def load(cfg: config.Config) -> Callable[[str], tuple[bytes, int]]:
        loaded.append(cfg.audio.voice)
        if not installed:
            msg = "the voice pack is missing"
            raise OSError(msg)
        return speak

    def swap(
        synthesize: Callable[[str], tuple[bytes, int]], _converter: Converter | None = None
    ) -> None:
        swapped.append(synthesize)

    def body(run: _Run, _should_stop: Callable[[], bool]) -> None:
        (control,) = run.voice_controls
        assert control is not None
        (speaker,) = run.kinds["Speaker"]
        monkeypatch.setattr(
            speaker,
            "set_synthesizer",
            swap,
            raising=False,
        )
        monkeypatch.setattr(cli_run, "speech_synthesizer", load)
        operation = control.operation()
        args = validate_args(operation, {"voice": "bf_emma"})
        with request_scope(foreign=False, words="Use a gentle British voice"):
            if installed:
                assert operation.run(args).ok
            else:
                with pytest.raises(OperationError, match="couldn't switch"):
                    operation.run(args)
        assert control.setting() == ("kokoro:bf_emma" if installed else old.audio.voice)
        run.handlers[signal.SIGTERM](signal.SIGTERM, None)

    _, code = _cmd_run(monkeypatch, body, old)

    assert code == 0
    assert loaded == ["kokoro:bf_emma"]
    assert swapped == ([speak] if installed else [])
    assert config.load() == (voices.with_voice(old, "kokoro:bf_emma") if installed else old)


def test_the_run_hears_pc_audio_for_pc_audio_listen_through_the_pc_watcher_only_when_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def body(run: _Run, should_stop: Callable[[], bool]) -> None:
        del should_stop
        run.handlers[signal.SIGTERM](signal.SIGTERM, None)

    on = config.Config(audio=config.AudioConfig(listen_to_pc=True, pc_audio_recall_s=10))
    run, code = _cmd_run(monkeypatch, body, on)

    assert code == 0
    (listening,) = run.listening
    assert listening is not None
    assert listening.hearing.recall_s == 10
    pc = run.pc_inputs[0]
    assert isinstance(pc, PcListener)
    assert pc.hearing is listening.hearing
    stopped = threading.Event()
    for _ in range(500):  # the stopper thread ends every listen
        if listening.hearing.listen(0) is None:
            stopped.set()
            break
        threading.Event().wait(0.01)
    assert stopped.is_set()

    off, code = _cmd_run(monkeypatch, body, config.Config())

    assert code == 0
    assert off.listening[0] is not None
    assert all(pc is None for pc in off.pc_inputs)


def test_a_stop_signal_only_raises_the_flag_and_the_stopper_ends_everything(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def body(run: _Run, should_stop: Callable[[], bool]) -> None:
        assert not should_stop()
        run.handlers[signal.SIGTERM](signal.SIGTERM, None)
        assert should_stop()
        assert all(part.stopped.wait(5) for part in run.parts if part.started)

    cfg = config.Config(audio=config.AudioConfig(listen_to_pc=True))
    run, code = _cmd_run(monkeypatch, body, cfg)

    assert code == 0
    assert set(run.handlers) == {signal.SIGTERM, signal.SIGINT}
    (refresh,) = run.refresh
    assert refresh.wait(5)
    assert run.warmed.wait(5)
    assert run.primed.wait(5)  # loaded: the model reads its prompt ahead of the first request
    (mic,), (speaker,), (pc_audio,) = (run.kinds[k] for k in ("Microphone", "Speaker", "AppAudio"))
    assert mic.started
    assert all(part.stopped.is_set() for part in (mic, speaker, pc_audio))
    assert run.pc_inputs[0] is not None
    (graph,) = run.kinds["GraphWatch"]  # one follower of PipeWire's graph, handed to the finder
    assert graph.started
    assert pc_audio.kwargs["graph"] is graph


@pytest.mark.parametrize("mode_lock_error", [False, True])
def test_startup_checks_for_expired_coding_mode_before_warming_the_model(
    monkeypatch: pytest.MonkeyPatch, *, mode_lock_error: bool
) -> None:
    run = _Run()
    checked = threading.Event()
    warmed_during_check: list[bool] = []

    def back_if_idle() -> None:
        warmed_during_check.append(run.warmed.is_set())
        checked.set()
        if mode_lock_error:
            msg = "cannot open the mode lock"
            raise OSError(msg)

    def body(run: _Run, _should_stop: Callable[[], bool]) -> None:
        assert run.warmed.wait(5)
        assert checked.is_set()
        assert warmed_during_check == [False]
        run.handlers[signal.SIGTERM](signal.SIGTERM, None)

    _cmd_run(
        monkeypatch,
        body,
        run=run,
        switcher=SimpleNamespace(back_if_idle=back_if_idle, mend_when_due=lambda: None),
    )


def test_a_loop_failure_after_a_stop_ends_the_run_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def body(run: _Run, _should_stop: Callable[[], bool]) -> None:
        run.handlers[signal.SIGINT](signal.SIGINT, None)
        msg = "the microphone stream ended"
        raise audio_module.AudioError(msg)

    _, code = _cmd_run(monkeypatch, body)

    assert code == 0


def test_a_loop_failure_without_a_stop_is_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    def body(_run: _Run, _should_stop: Callable[[], bool]) -> None:
        msg = "the microphone stream ended"
        raise audio_module.AudioError(msg)

    with pytest.raises(audio_module.AudioError):
        _cmd_run(monkeypatch, body)


def test_the_run_reopens_a_lost_microphone_and_notices_one_gone_silent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, _ = _cmd_run(monkeypatch, lambda _run, _should_stop: None)

    (mic,) = run.kinds["Microphone"]
    assert mic.kwargs["stall_s"] == audio_module.MIC_STALL_S
    assert callable(run.loops[0]["reopen"])
    assert run.loops[0]["watching"] is run.watch  # the loop makes the screen watches' checks


@pytest.mark.parametrize(
    ("engine", "model", "expected"),
    [
        ("", "small.en", "{data}/voxtype/models/ggml-small.en.bin"),
        ("whisper", "base.en", "{data}/voxtype/models/ggml-base.en.bin"),
        ("whisper", "/models/ggml-own.bin", "/models/ggml-own.bin"),
        ("gguf", "/models/speech.gguf", "/models/speech.gguf"),
        ("parakeet", "/models/parakeet.gguf", "/models/parakeet.gguf"),
        ("gguf", "speech.gguf", None),  # a file engine reads only a full path
        ("moonshine", "base", None),  # an engine that keeps its models in its own form
        ("moonshine", "/models/base", None),
        ("", "", None),
    ],
)
def test_the_speech_model_file_is_the_one_voxtype_will_read(
    engine: str, model: str, expected: str | None
) -> None:
    audio = config.AudioConfig(transcribe_engine=engine, transcribe_model=model)

    found = cli_common.speech_model_file(audio)

    data = str(paths.xdg_data_home())
    assert (None if found is None else str(found)) == (expected and expected.format(data=data))


def test_the_run_reads_the_speech_model_into_memory_at_start_and_on_each_wake(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made: list[tuple[Path | None, list[None]]] = []

    class Warmer:
        def __init__(self, path: Path | None) -> None:
            super().__init__()
            self.starts: list[None] = []
            made.append((path, self.starts))

        def start(self) -> None:
            self.starts.append(None)

    monkeypatch.setattr(audio_module, "FileWarmer", Warmer)

    def body(run: _Run, _should_stop: Callable[[], bool]) -> None:
        prewarm = run.loops[0]["prewarm"]
        assert callable(prewarm)
        prewarm()

    cfg = config.Config(
        audio=config.AudioConfig(transcribe_engine="gguf", transcribe_model="/models/speech.gguf")
    )
    _cmd_run(monkeypatch, body, cfg)

    ((path, starts),) = made
    assert str(path) == "/models/speech.gguf"
    assert len(starts) == 2  # as the service starts, and at the wake word


def test_with_a_speech_server_the_run_wakes_it_and_reads_no_model_here(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    woken: list[None] = []
    read: list[object] = []

    stopped = threading.Event()
    server = SimpleNamespace(wake=lambda: woken.append(None), stop=stopped.set)
    monkeypatch.setattr("jarvis_host.audio.speechserver.speech_server", lambda _url: server)
    monkeypatch.setattr(
        audio_module,
        "FileWarmer",
        lambda path: SimpleNamespace(start=lambda: read.append(path)),
    )

    def pin(_path: object) -> None:
        pytest.fail("the speech model was pinned")

    monkeypatch.setattr(audio_module, "PinOnThread", pin)

    def body(run: _Run, _should_stop: Callable[[], bool]) -> None:
        prewarm = run.loops[0]["prewarm"]
        assert callable(prewarm)
        prewarm()
        cached = run.loops[0]["speech_model_cached"]
        assert callable(cached)
        assert cached() is None
        assert not stopped.is_set()
        run.handlers[signal.SIGTERM](signal.SIGTERM, None)
        assert stopped.wait(5)  # a wait for the server's answer must not outlast the service

    audio = config.AudioConfig(
        speech_server="http://100.64.0.9:8178",
        transcribe_model="/models/speech.bin",
        transcribe_pin=True,
    )
    _cmd_run(monkeypatch, body, config.Config(audio=audio))

    assert len(woken) == 2  # as the service starts, and at the wake word
    assert not read


def test_the_run_follows_voxtypes_status_off_the_voice_thread_and_stops_it_with_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def body(run: _Run, should_stop: Callable[[], bool]) -> None:
        run.handlers[signal.SIGTERM](signal.SIGTERM, None)
        assert should_stop()
        assert run.kinds["VoxtypeWatch"][0].stopped.wait(5)

    run, code = _cmd_run(monkeypatch, body)

    assert code == 0
    (watch,) = run.kinds["VoxtypeWatch"]
    assert watch.started
    kwargs = run.loops[0]
    assert (kwargs["dictating"], kwargs["meeting"]) == (watch.dictating, watch.meeting)
    assert kwargs["audit"] is run.audit


def test_a_failure_before_the_loop_runs_leaves_no_status_reader_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def serve(*_args: object, **_kwargs: object) -> object:
        msg = "the control socket is taken"
        raise OSError(msg)

    monkeypatch.setattr(cli_run, "_serve_controls", serve)
    run = _Run()

    with pytest.raises(OSError, match="socket is taken"):
        _cmd_run(monkeypatch, lambda _run, _should_stop: None, run=run)

    (watch,) = run.kinds["VoxtypeWatch"]
    assert not watch.started or watch.stopped.is_set()


@pytest.mark.parametrize("phoneme_map", [False, True])
def test_the_speaker_is_built_with_the_kokoro_phoneme_map_setting(
    monkeypatch: pytest.MonkeyPatch, *, phoneme_map: bool
) -> None:
    made: list[tuple[config.Config, bool]] = []

    def synthesizer(cfg: config.Config, _language: object, *, load: bool) -> None:
        made.append((cfg, load))

    monkeypatch.setattr(remote, "synthesizer", synthesizer)

    def speaker(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(audio_module, "Speaker", speaker)
    cfg = config.Config(audio=config.AudioConfig(barge_in=False, kokoro_phoneme_map=phoneme_map))

    cli_run._speaker(cfg)  # the helper that builds the speaker from config

    assert made == [(cfg, False)]  # the speech process is told all of `[audio]`


def test_the_lock_screen_is_not_asked_about_while_listening_there_is_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def asked() -> bool:
        pytest.fail("the lock screen was asked about")

    monkeypatch.setattr(audio_module, "screen_locked", asked)
    run, _ = _cmd_run(monkeypatch, lambda _run, _should_stop: None)

    locked = run.loops[0]["locked"]
    assert callable(locked)
    assert locked() is False


def test_with_listening_at_the_lock_screen_off_the_run_asks_the_shell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(audio_module, "screen_locked", lambda: True)
    cfg = config.Config(audio=config.AudioConfig(listen_when_locked=False))
    run, _ = _cmd_run(monkeypatch, lambda _run, _should_stop: None, cfg)

    locked = run.loops[0]["locked"]
    assert callable(locked)
    assert locked() is True


def test_after_a_suspend_the_run_loads_a_failed_model_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def body(run: _Run, _should_stop: Callable[[], bool]) -> None:
        assert run.warmed.wait(5)  # the load at start
        run.warmed.clear()
        after_sleep = run.loops[0]["after_sleep"]
        assert callable(after_sleep)
        after_sleep()
        assert run.warmed.wait(5)

    _, code = _cmd_run(monkeypatch, body)

    assert code == 0


def _saved_and_told(command: str, **audio: object) -> None:
    """Save audio settings and have the running service take them, as `jarvisctl` does."""
    cfg = config.load()
    kept = {"audio": cfg.audio.model_copy(update=audio)}
    config.save(cfg.model_copy(update=kept), base=cfg)
    reply = control.send(command)
    assert reply is not None
    assert reply["ok"] is True


def test_pc_audio_switch_changes_the_running_services_listener_over_control(
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    def body(run: _Run, should_stop: Callable[[], bool]) -> None:
        assert "AppAudio" not in run.kinds
        _saved_and_told(control.RELOAD_PC_AUDIO, listen_to_pc=True)
        (first,) = run.kinds["AppAudio"]
        (first_graph,) = run.kinds["GraphWatch"]
        assert first_graph.started
        report = control.send("status")
        assert report is not None
        assert report["hears_pc"]
        assert not report["pc_muted"]

        _saved_and_told(control.RELOAD_PC_AUDIO, listen_to_pc=False)
        assert first.stopped.is_set()
        assert first_graph.stopped.is_set()
        report = control.send("status")
        assert report is not None
        assert not report["hears_pc"]

        _saved_and_told(control.RELOAD_PC_AUDIO, listen_to_pc=True)
        _, second = run.kinds["AppAudio"]
        assert not second.stopped.is_set()
        (mic,), (speaker,) = run.kinds["Microphone"], run.kinds["Speaker"]
        assert not mic.stopped.is_set()
        assert not speaker.stopped.is_set()
        assert not should_stop()
        assert len(run.loops) == 1

    _, code = _cmd_run(monkeypatch, body)
    assert code == 0


def test_voice_and_speed_replace_the_running_synthesis_without_restarting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built: list[tuple[str, float]] = []
    swaps: list[bool] = []

    def load(cfg: config.Config) -> Callable[[str], tuple[bytes, int]]:
        built.append((cfg.audio.voice, cfg.audio.speech_speed))
        return lambda _text: (b"", 24000)

    def swap(
        _synthesize: Callable[[str], tuple[bytes, int]],
        _converter: Converter | None = None,
        *,
        keep_converter: bool = False,
    ) -> None:
        swaps.append(keep_converter)

    def body(run: _Run, should_stop: Callable[[], bool]) -> None:
        (speaker,) = run.kinds["Speaker"]
        (mic,) = run.kinds["Microphone"]
        (voice_control,) = run.voice_controls
        assert voice_control is not None
        monkeypatch.setattr(speaker, "set_synthesizer", swap, raising=False)
        monkeypatch.setattr(cli_run, "speech_synthesizer", load)
        _saved_and_told(control.RELOAD_SPEECH, speech_speed=1.5)
        _saved_and_told(control.RELOAD_SPEECH, voice="kokoro:bf_emma")
        assert voice_control.setting() == "kokoro:bf_emma"
        assert built == [("kokoro:af_heart", 1.5), ("kokoro:bf_emma", 1.5)]
        assert swaps == [True, False]
        assert not mic.stopped.is_set()
        assert not speaker.stopped.is_set()
        assert len(run.loops) == 1
        assert not should_stop()

    _, code = _cmd_run(monkeypatch, body)
    assert code == 0


def test_pc_audio_is_not_followed_unless_it_is_switched_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, _ = _cmd_run(monkeypatch, lambda _run, _should_stop: None)

    assert all(pc is None for pc in run.pc_inputs)
    assert "AppAudio" not in run.kinds


def test_the_voice_service_records_the_seconds_of_each_start_phase_once_it_listens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def body(run: _Run, _should_stop: Callable[[], bool]) -> None:
        # It is recorded before the loop listens, so nothing here ran first.
        assert [e["event"] for e in run.audit.events][-1] == "service_ready"

    run, code = _cmd_run(monkeypatch, body)

    assert code == 0
    ready = [e for e in run.audit.events if e["event"] == "service_ready"]
    assert len(ready) == 1
    phases = {name: value for name, value in ready[0].items() if name not in {"ts", "event"}}
    assert set(phases) == {
        *("imports", "config", "agent", "speaker", "audio", "wake", "loop", "listening", "total")
    }
    seconds = [value for value in phases.values() if isinstance(value, float)]
    assert len(seconds) == len(phases)  # every phase is a number
    assert min(seconds) >= 0
    assert phases["total"] == max(seconds)


def test_the_start_clock_names_each_phase_and_the_whole() -> None:
    now = iter([0.0, 0.5, 1.25, 4.0])
    start = cli_run._StartClock(lambda: next(now))  # the run's own timer

    start.phase("config")
    start.phase("agent")

    assert start.seconds() == {"config": 0.5, "agent": 0.75, "total": 4.0}


def test_a_systemctl_call_that_hangs_is_given_up(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    timeouts: list[object] = []

    def hangs(cmd: list[str], **kwargs: object) -> object:
        timeouts.append(kwargs.get("timeout"))
        raise subprocess.TimeoutExpired(cmd, 1.0)

    monkeypatch.setattr(cli_units.subprocess, "run", hangs)

    assert real_systemctl("stop", "jarvis.service") == 1
    assert "did not finish" in capsys.readouterr().out
    assert timeouts == [cli_units.SYSTEMCTL_S]


def _terminal() -> io.StringIO:
    shown = io.StringIO()
    shown.isatty = lambda: True
    return shown


def test_jarvis_ask_on_a_terminal_shows_how_the_answer_is_going(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A long think shows lines on the terminal's error stream, never in the reply on standard out.
    def handle(_text: str, hooks: Hooks) -> str:
        assert hooks.progress is not None
        hooks.progress(Progress("thinking", 120, 3.0))
        return "Done."

    def build(_cfg: object, **_kwargs: object) -> object:
        return types.SimpleNamespace(agent=types.SimpleNamespace(handle=handle))

    shown = _terminal()
    monkeypatch.setattr(cli_frontends, "build", build)
    monkeypatch.setattr(sys, "stderr", shown)

    monkeypatch.setattr("sys.stdin", io.StringIO())
    assert python_main(["-p", "think"]) == 0

    assert shown.getvalue() == "Thinking · about 120 tokens · 40 tok/s\n"
    assert capsys.readouterr().out == "Done.\n"


def test_jarvis_ask_that_is_piped_shows_no_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Hooks] = []

    def handle(_text: str, hooks: Hooks) -> str:
        seen.append(hooks)
        return "Done."

    def build(_cfg: object, **_kwargs: object) -> object:
        return types.SimpleNamespace(agent=types.SimpleNamespace(handle=handle))

    monkeypatch.setattr(cli_frontends, "build", build)
    monkeypatch.setattr(sys, "stderr", io.StringIO())

    monkeypatch.setattr("sys.stdin", io.StringIO())
    assert python_main(["-p", "think"]) == 0

    assert seen[0].progress is None  # nothing to show it on: the model is not asked to stream


def _fake_jarvis(monkeypatch: pytest.MonkeyPatch, heard: str) -> list[config.Config]:
    """Build a Jarvis whose request transcriber hears `heard`; return the configs it was given."""
    given: list[config.Config] = []

    def build(_cfg: config.Config, *, via: str | None = None, session: str = "") -> object:
        assert via == "speech-test"
        assert not session
        ops = SimpleNamespace(refresh=lambda: None, artist_names=lambda: ["Glass Harbor"])
        return SimpleNamespace(ops=ops, hint=lambda: "")

    def transcribe(_samples: object) -> str:
        return heard

    def transcribers(
        cfg: config.Config, _hint: Callable[[], str], _settings_file: str = "", *, removal: object
    ) -> tuple[object, object]:
        assert removal is cli_run.own_noise_removal  # it is scored with nothing else running
        given.append(cfg)
        return transcribe, transcribe

    monkeypatch.setattr(cli_speech, "build", build)
    monkeypatch.setattr(cli_speech, "transcribers", transcribers)
    return given


def test_a_speech_test_score_reports_and_saves_each_result_privately(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from jarvis_host import speechtest  # ruff: ignore[import-outside-top-level] - imports jarvis_host.audio, as the command does

    folder = home / "set"
    answers = iter(["", "play glass harbor"])
    speechtest.record(
        folder,
        [speechtest.Card("artist", "Ask.", "Glass Harbor")],
        lambda: np.ones(1600, dtype=np.int16),
        lambda _samples: "play grass harbor",
        ask=lambda _prompt: next(answers),
        show=lambda _line: None,
    )
    given = _fake_jarvis(monkeypatch, "play grass harbor")
    out = home / "score.json"

    code = spoken("speech-test", action="score", dir=folder, out=out, no_hint=True)

    assert code == 0
    assert "names heard 0 of 1" in capsys.readouterr().out
    assert json.loads(out.read_text(encoding="utf-8"))[0]["errors"] == 1
    assert out.stat().st_mode & 0o777 == 0o600
    assert not given[0].audio.vocabulary_hint


def test_a_speech_test_score_can_try_another_engine_and_model(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    given = _fake_jarvis(monkeypatch, "")

    assert spoken("speech-test", action="score", dir=home / "none", engine="parakeet") == 0
    assert spoken("speech-test", action="score", dir=home / "none", model="base.en") == 0

    assert (given[0].audio.transcribe_engine, given[1].audio.transcribe_model) == (
        "parakeet",
        "base.en",
    )
    assert given[0].audio.vocabulary_hint == config.Config().audio.vocabulary_hint


@pytest.mark.parametrize(
    ("options", "asked"),
    [({}, True), ({"engine": "gguf"}, False), ({"model": "base.en"}, False)],
)
def test_a_speech_test_of_another_engine_or_model_is_not_heard_by_the_speech_server(
    home: Path, monkeypatch: pytest.MonkeyPatch, options: dict[str, str], asked: bool
) -> None:
    given = _fake_jarvis(monkeypatch, "")
    server = "http://127.0.0.1:8178"
    config.save(config.Config(audio=config.AudioConfig(speech_server=server)))

    assert spoken("speech-test", action="score", dir=home / "none", **options) == 0

    assert given[0].audio.speech_server == (server if asked else "")


def test_a_speech_test_score_leaves_the_settings_of_a_running_jarvis_alone(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A running Jarvis rereads its Voxtype settings for each request; others' would break it."""
    _fake_build(monkeypatch)
    running = paths.config_dir() / "voxtype.toml"
    running.parent.mkdir(parents=True, exist_ok=True)
    running.write_text("# Jarvis's own\n")
    model = "/m/p.gguf"
    given = {"dir": home / "none", "engine": "parakeet", "model": model}

    assert spoken("speech-test", action="score", **given) == 0

    assert running.read_text() == "# Jarvis's own\n"
    tried = tomllib.loads((paths.config_dir() / "voxtype-speech-test.toml").read_text())
    assert tried["parakeet"] == {"model": model}


def _fake_build(monkeypatch: pytest.MonkeyPatch) -> None:
    """Build a Jarvis with no artists, keeping the real transcribers."""

    def build(_cfg: config.Config, *, via: str | None = None) -> object:
        assert via == "speech-test"
        ops = SimpleNamespace(refresh=lambda: None, artist_names=list)
        return SimpleNamespace(ops=ops, hint=str)

    monkeypatch.setattr(cli_speech, "build", build)


def test_a_speech_test_says_when_a_model_path_cannot_go_in_voxtype_settings(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A path given on the command line can hold bytes that are not UTF-8; no traceback."""
    _fake_build(monkeypatch)
    given = {"dir": home / "none", "engine": "parakeet", "model": "/m/\udcff.gguf"}

    assert spoken("speech-test", action="score", **given) == 1

    assert "UTF-8" in capsys.readouterr().err


def test_a_speech_test_compares_two_saved_scores(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    row = {"id": "0001", "kind": "artist", "music": False, "heard": "", "words": 3, "seconds": 0.1}
    first, second = tmp_path / "a.json", tmp_path / "b.json"
    first.write_text(json.dumps([{**row, "errors": 1, "name_heard": False}]), encoding="utf-8")
    second.write_text(json.dumps([{**row, "errors": 0, "name_heard": True}]), encoding="utf-8")

    assert spoken("speech-test", action="compare", scores=[first, second]) == 0

    assert "0 heard only by the first, 1 only by the second (p = 1.000" in capsys.readouterr().out


def test_a_speech_test_compare_needs_two_scores(capsys: pytest.CaptureFixture[str]) -> None:
    assert spoken("speech-test", action="compare", scores=["only-one.json"]) == 2

    assert "two score files" in capsys.readouterr().err


def test_a_speech_test_records_the_cards_with_music_marked_and_lets_the_mic_go(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from jarvis_host import speechtest  # ruff: ignore[import-outside-top-level] - imports jarvis_host.audio, as the command does

    _fake_jarvis(monkeypatch, "play glass harbor")
    stopped: list[bool] = []

    def listener(_cfg: config.Config) -> tuple[object, object]:
        return (lambda: np.ones(1600, dtype=np.int16)), (lambda: stopped.append(True))

    monkeypatch.setattr(cli_speech, "_listener", listener)
    starts: list[str] = []

    def answer(prompt: str = "") -> str:
        """Speak for the first card, confirm what was heard, then stop at the second."""
        if "Press Enter" not in prompt:
            return ""
        starts.append(prompt)
        return "q" if len(starts) > 1 else ""

    monkeypatch.setattr("builtins.input", answer)
    folder = home / "set"

    assert spoken("speech-test", action="record", dir=folder, count=3, music=True) == 0

    saved = speechtest.read_set(folder)
    assert [entry["music"] for entry in saved] == [True]
    assert stopped == [True]
    assert "Saved 1 requests" in capsys.readouterr().out


def test_a_speech_test_will_not_record_while_jarvis_is_listening(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _fake_jarvis(monkeypatch, "")
    opened: list[bool] = []

    def send(_command: str, _path: object = None, timeout: float = 10.0) -> dict[str, object]:
        assert timeout <= 1
        return {"ok": True, "paused": False}

    def listener(_cfg: config.Config) -> None:
        opened.append(True)

    monkeypatch.setattr(cli_speech.control, "send", send)
    monkeypatch.setattr(cli_speech, "_listener", listener)

    assert spoken("speech-test", action="record", dir=home / "set") == 1

    assert "jarvisctl pause" in capsys.readouterr().err
    assert not opened


def test_a_speech_test_compare_says_when_a_score_cannot_be_read(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")

    assert spoken("speech-test", action="compare", scores=[broken, tmp_path / "missing.json"]) == 2

    assert "could not be read" in capsys.readouterr().err


def test_a_speech_test_records_while_jarvis_is_paused(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_jarvis(monkeypatch, "")
    opened: list[bool] = []

    def send(_command: str, _path: object = None, timeout: float = 10.0) -> dict[str, object]:
        assert timeout <= 1
        return {"ok": True, "paused": True}

    def listener(_cfg: config.Config) -> tuple[object, object]:
        opened.append(True)
        return (lambda: None), (lambda: None)

    monkeypatch.setattr(cli_speech.control, "send", send)
    monkeypatch.setattr(cli_speech, "_listener", listener)
    monkeypatch.setattr("builtins.input", lambda _prompt="": "q")

    assert spoken("speech-test", action="record", dir=home / "set") == 0
    assert opened == [True]


def test_a_speech_test_compare_says_when_a_score_has_the_wrong_shape(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    odd = tmp_path / "odd.json"
    odd.write_text('{"id": "0001"}', encoding="utf-8")

    assert spoken("speech-test", action="compare", scores=[odd, odd]) == 2

    assert "could not be read" in capsys.readouterr().err


# --- what setup leaves to the owner, said by the doctor ---------------------------------------


def test_the_config_takes_a_speed_up_to_three() -> None:
    assert config.AudioConfig(speech_speed=3.0).speech_speed == pytest.approx(3.0)
    with pytest.raises(ValueError, match="less than or equal to 3"):
        config.AudioConfig(speech_speed=3.1)


def test_a_restart_that_fails_says_the_old_settings_still_hold(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def unit_state(_unit: str) -> str:
        return "active"

    def systemctl(*args: str) -> int:
        return 1 if args[0] == "restart" else 0

    monkeypatch.setattr(cli_units, "unit_state", unit_state)
    monkeypatch.setattr(cli_units, "systemctl", systemctl)

    cli_units.restart_if_running()

    assert "still runs on the old settings" in capsys.readouterr().err


def test_pc_audio_listen_reads_with_the_unhinted_transcriber_and_says_its_failures() -> None:
    pc_listening = cli_run._pc_listening  # the voice service's wiring
    on = config.Config(audio=config.AudioConfig(listen_to_pc=True))
    heard: list[int] = []

    def answer(samples: NDArray[np.int16]) -> str:
        heard.append(len(samples))
        return "they said hello"

    listening = pc_listening(on, answer, paused=lambda: False)
    assert listening is not None
    frames = [np.ones(audio_module.FRAME, dtype=np.int16)] * 3

    assert listening.transcribe(frames) == "they said hello"
    assert heard == [3 * audio_module.FRAME]
    muted = pc_listening(on, answer, paused=lambda: False, muted=lambda: True)
    assert muted is not None
    assert muted.muted()
    assert muted.hearing.listen(3, cancelled=lambda: False) is None  # PC audio muted: ends at once

    phantom = pc_listening(on, lambda _s: "Thank you for watching!", paused=lambda: False)
    assert phantom is not None
    assert not phantom.transcribe(frames)

    def broken(_samples: NDArray[np.int16]) -> str:
        msg = "voxtype exited 1"
        raise audio_module.AudioError(msg)

    failing = pc_listening(on, broken, paused=lambda: False)
    assert failing is not None
    with pytest.raises(OperationError, match="speech-to-text failed"):
        failing.transcribe(frames)


# --- jarvisctl forget ----------------------------------------------------------------------------


def test_the_speech_model_is_pinned_only_when_asked_and_known(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from jarvis_host.audio import warm as audio_warm  # ruff: ignore[import-outside-top-level] - loads numpy

    pinned: list[Path] = []

    def pin_into_memory(path: Path) -> None:
        pinned.append(path)

    monkeypatch.setattr(audio_warm, "pin_into_memory", pin_into_memory)
    model = tmp_path / "model.bin"
    pin = cli_run._pin_speech_model  # the run's own step

    assert pin(config.AudioConfig(), model) is None
    with caplog.at_level(logging.WARNING, logger="jarvis_host.cli"):
        assert pin(config.AudioConfig(transcribe_pin=True), None) is None
    pinner = pin(config.AudioConfig(transcribe_pin=True), model)
    assert pinner is not None
    pinner.release()  # waits for the pin, taken on its own thread

    assert pinned == [model]
    assert any("cannot tell" in r.getMessage() for r in caplog.records)
