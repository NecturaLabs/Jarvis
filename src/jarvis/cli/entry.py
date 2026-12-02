"""Command-line entry point for `jarvis`."""

import fcntl
import io
import json
import logging
import os
import random
import re
import signal
import subprocess
import sys
import threading
import time
import traceback
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, cast

from jarvis import (
    archivezip,
    cliout,
    config,
    control,
    modes,
    paths,
    pluginsync,
    privacy,
    strataguard,
    update,
    voices,
)
from jarvis.activity import VOICE_VIA
from jarvis.app import SetupError, build, echoes_hint
from jarvis.audit import AuditLog
from jarvis.cli.common import (
    VAD_MODEL,
    azure_files,
    load_config,
    probe_fields,
    setup_logging,
    speech_model_file,
    wake_files,
)
from jarvis.cli.doctor import DoctorReport, cmd_doctor, doctor_report, launch_for_update
from jarvis.cli.frontends import chat_window_lock, cmd_acp, cmd_ask, cmd_chat
from jarvis.cli.lifecycle import cmd_logs, cmd_restart, cmd_start, cmd_stop
from jarvis.cli.parser import build_parser, cmd_help
from jarvis.cli.settings import (
    CONSENT_SAID,
    all_tool_settings,
    cmd_consent,
    cmd_pc_audio,
    cmd_speed,
    cmd_tools,
    cmd_voice,
    cmd_wake,
)
from jarvis.cli.setup import cmd_setup, cmd_spotify_login
from jarvis.cli.status import (
    cmd_confirm,
    cmd_hush,
    cmd_model,
    cmd_overview,
    cmd_pause,
    cmd_resume,
    cmd_status,
    cmd_unload,
)
from jarvis.cli.units import (
    RESTART_FAILED,
    RUNNING,
    SYSTEMCTL_QUERY_S,
    StrataUnits,
    reset_failed,
    restart_if_running,
    systemctl,
    unit_state,
)
from jarvis.confirmkey import ConfirmKey
from jarvis.files import write_atomic
from jarvis.operations import OperationError, OperationStoppedError, current_request
from jarvis.pc.hearing import Listening, PcHearing
from jarvis.persona import PersonaStore
from jarvis.recording import OutputRecorder
from jarvis.schedule import JobStore
from jarvis.secretfile import private_folder
from jarvis.services import JARVIS_UNIT, STRATA_UNIT

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable, Sequence

    import numpy as np
    from numpy.typing import NDArray

    from jarvis.agent import Agent
    from jarvis.audio import AppAudio, FallbackWake, PinOnThread, Speaker, VoxtypeWatch, WakeWord
    from jarvis.model import StrataModel
    from jarvis.rvc import RvcSpeech
    from jarvis.toolswitch import ToolSetting
    from jarvis.voice import VoiceLoop
    from jarvis.wakeclips import WakeClips

log = logging.getLogger(__name__)

WAKE_NAME = re.compile(r"\bjarvis\b", re.IGNORECASE)  # what an Azure model also wakes on


def livekit_wake(cfg: config.Config) -> WakeWord:
    """Return LiveKit's detector for the wake words that are on (it skips any unusable file)."""
    from jarvis.audio import WakeWord  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need

    return WakeWord(
        wake_files(cfg),
        cfg.audio.wake_threshold,
        cfg.audio.wake_thresholds,
        over_speech=cfg.audio.barge_in_threshold,
    )


def wake_word(cfg: config.Config) -> WakeWord | FallbackWake:
    """Return the wake word detector `audio.wake_engine` names.

    An Azure model that cannot start (no model file, no helper Python) falls back to LiveKit's,
    so a switch never leaves Jarvis deaf; `jarvis doctor` says why.
    """
    from jarvis.audio import (  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need
        AudioError,
        AzureWake,
        FallbackWake,
        azure_wake_command,
    )

    def livekit() -> WakeWord:
        return livekit_wake(cfg)

    if cfg.audio.wake_engine == "azure":
        model, python = azure_files(cfg)
        if not cfg.audio.azure_keyword_model or not model.is_file():
            log.warning("no Azure keyword model at %r; using LiveKit's wake word", str(model))
        else:
            try:
                wake = AzureWake(azure_wake_command(python, model))
            except AudioError as exc:
                log.warning("the Azure wake word could not start (%s); using LiveKit's", exc)
            else:
                log.info("listening with the Azure keyword model %s", model.name)
                return FallbackWake(wake, livekit)
    return livekit()


PENDING_CHECK_S = 5.0  # how often the voice service looks for a restart that waits for it
RESTART_WAIT_S = 30.0  # how long it waits to be stopped by a restart systemd accepted


def _watch_for_restart_note(loop: VoiceLoop, stop: threading.Event) -> None:
    """Start the thread that restarts the voice service for settings the chat changed."""
    threading.Thread(
        target=_restart_when_pending, args=(loop, stop), name="jarvis-restart-pending", daemon=True
    ).start()


def _restart_when_pending(loop: VoiceLoop, stop: threading.Event) -> None:
    """Restart the voice service for settings the chat changed, once no request is under way.

    A look is one `stat` of the note every `PENDING_CHECK_S`. The restart is asked of systemd
    without waiting for it, while no voice request can begin; once systemd accepted it the note
    goes, and the lock is kept until this process is stopped, so no request begins in the
    moments before. A restart that was refused leaves the note for the next look. Whatever goes
    wrong is logged and the thread goes on.
    """
    note = paths.restart_pending_file()
    while not stop.wait(PENDING_CHECK_S):
        try:
            if note.exists() and str(loop.state) == "idle":
                _restart_now(note, stop)
        except Exception:
            log.exception("could not restart for the settings the chat changed")


def _restart_now(note: Path, stop: threading.Event) -> None:
    with modes.voice_idle() as idle:
        if not idle:
            return
        log.info("restarting for the settings the chat changed")
        if restart_if_running(no_block=True):
            note.unlink(missing_ok=True)
            stop.wait(RESTART_WAIT_S)  # the unit stops this process: no request begins meanwhile
        else:
            log.warning("the voice service did not restart: %s", RESTART_FAILED)


type _Transcriber = Callable[[NDArray[np.int16]], str]


def _pc_listening(
    cfg: config.Config, answer: _Transcriber, *, paused: Callable[[], bool]
) -> Listening | None:
    """Return how the voice service hears PC audio for `pc_audio_listen`; None while it is off.

    It reads with the unhinted speech-to-text: the vocabulary hint names the owner's tools and
    music, which another person's words in a call need not hold. A say-nothing hallucination
    (`is_phantom`) counts as no speech. A listen ends once `paused` is true.
    """
    if not cfg.audio.listen_to_pc:
        return None
    import numpy as np  # ruff: ignore[import-outside-top-level] - loaded only by the voice service

    from jarvis.audio import AudioError, is_phantom  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need

    def heard(frames: Sequence[NDArray[np.int16]]) -> str:
        try:
            text = answer(np.concatenate(frames))
        except AudioError as exc:
            msg = f"speech-to-text failed: {exc}"
            raise OperationError(msg) from exc
        return "" if is_phantom(text) else text

    return Listening(PcHearing(cfg.audio.pc_audio_recall_s, paused=paused), heard)


def transcribers(
    cfg: config.Config, hint: Callable[[], str], settings_file: str = "voxtype.toml"
) -> tuple[_Transcriber, _Transcriber]:
    """Return the request transcriber (with the vocabulary hint) and the yes/no one (without).

    Both run Voxtype with Jarvis's own settings, written here to `settings_file` in Jarvis's
    config folder; the owner's Voxtype config is never touched. Voxtype rereads the file for
    each run, so a command trying another engine beside a running Jarvis writes its own.
    """
    from jarvis.audio import transcribe, voxtype_settings  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need

    audio = cfg.audio
    engine, model = audio.transcribe_engine, audio.transcribe_model
    settings = paths.config_dir() / settings_file
    private_folder(settings.parent)
    write_atomic(
        settings,
        voxtype_settings(
            audio.transcribe_threads,
            short_window=audio.transcribe_short_window,
            engine=engine,
            model=model,
            backend=audio.transcribe_backend,
        ),
        0o600,
    )
    # Only Whisper reads `--initial-prompt`; another engine would ignore the hint.
    hinted = audio.vocabulary_hint and engine in {"", "whisper"}

    def request(samples: NDArray[np.int16]) -> str:
        primed = hint() if hinted else ""
        text = transcribe(samples, engine, model, primed, settings=settings)
        if primed and echoes_hint(text, primed):
            log.info("ignored a transcript that only repeats the vocabulary hint: %r", text)
            return ""
        return text

    def answer(samples: NDArray[np.int16]) -> str:
        return transcribe(samples, engine, model, "", settings=settings)

    return request, answer


def _never() -> bool:
    return False


def _speech_synthesizer(cfg: config.Config) -> Callable[[str], tuple[bytes, int]]:
    from jarvis.audio import make_synthesizer  # ruff: ignore[import-outside-top-level] - audio is loaded only for speech

    return make_synthesizer(
        cfg.data_dir,
        cfg.audio.synth_voice,
        cfg.audio.speech_speed,
        phoneme_map=cfg.audio.kokoro_phoneme_map,
        language=PersonaStore(paths.persona_file()).language,  # the language set_persona chose
    )


def _load_voice(
    running: config.Config, chosen: voices.Voice, cancelled: Callable[[], bool]
) -> tuple[Callable[[str], tuple[bytes, int]], RvcSpeech | None]:
    """Load `chosen`'s synthesizer and, for an RVC voice, its converter with the model loaded.

    An RVC voice raises `RvcStoppedError` when `cancelled()` turns true while its model loads,
    and `RvcError` when the model could not be loaded.
    """
    from jarvis.rvc import RvcSpeech  # ruff: ignore[import-outside-top-level] - loads NumPy, only for speech

    new = voices.with_voice(running, chosen.setting)
    synthesize = _speech_synthesizer(new)
    converter = RvcSpeech.for_audio(new.audio)
    if converter is not None:
        try:
            converter.start(cancelled)  # the model is loaded before the switch is promised
        except BaseException:
            converter.close()
            raise
    return synthesize, converter


def _switch_voice(speaker: Speaker, running: config.Config, chosen: voices.Voice) -> None:
    """Prepare the new voice, save its setting, then start using it for speech.

    Raises:
        OperationError: The voice or its setting could not be loaded or saved.
        OperationStoppedError: The request ended while the new voice was loading.
    """
    from jarvis.rvc import RvcError, RvcStoppedError  # ruff: ignore[import-outside-top-level] - loads NumPy, only for speech

    request = current_request()
    cancelled = request.cancelled if request is not None else _never
    interrupted = "The voice change was interrupted."
    try:
        synthesize, converter = _load_voice(running, chosen, cancelled)
    except RvcStoppedError as exc:
        raise OperationStoppedError(interrupted) from exc
    except (OSError, ValueError, RvcError) as exc:
        log.warning("could not switch to voice %s: %s", chosen.choice, exc)
        msg = f"I couldn't switch to {chosen.choice}."
        raise OperationError(msg) from exc
    failure: Exception | None = None
    if not cancelled():
        try:
            current = config.load()
            config.save(voices.with_voice(current, chosen.setting), base=current)
        except (OSError, ValueError, config.ConfigError) as exc:
            log.warning("could not save voice %s: %s", chosen.choice, exc)
            failure = exc
        else:
            speaker.set_synthesizer(synthesize, converter)
            return
    if converter is not None:
        converter.close()
    if failure is not None:
        msg = f"I couldn't switch to {chosen.choice}."
        raise OperationError(msg) from failure
    raise OperationStoppedError(interrupted)


def _speaker(cfg: config.Config, recording: OutputRecorder | None = None) -> Speaker:
    """Return the speaker, which hears its own wake word only when barge-in is on."""
    from jarvis.audio import (  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need
        OwnVoiceCheck,
        Speaker,
    )
    from jarvis.rvc import RvcSpeech  # ruff: ignore[import-outside-top-level] - loads NumPy, only for speech

    own_wake = None
    if cfg.audio.barge_in:
        own_wake = OwnVoiceCheck(
            livekit_wake(cfg),
            WAKE_NAME if cfg.audio.wake_engine == "azure" else None,
        )
    synthesize = _speech_synthesizer(cfg)
    converter = RvcSpeech.for_audio(cfg.audio)
    if converter is not None:
        converter.warm()
    return Speaker(
        synthesize,
        own_wake=own_wake,
        converter=converter,
        record_output=None if recording is None else recording.feed,
        cue_level=cfg.audio.cue_level,
    )


def _serve_controls(handler: control.Controls, audit: AuditLog) -> control.ControlServer:
    """Start the control socket; a run without one still listens, so a failure is only logged."""
    controls = control.ControlServer(handler, audit=audit, apply=handler.apply)
    try:
        controls.start()
    except OSError as exc:
        log.warning("no control socket (status, pause and resume will not reach this run): %s", exc)
    return controls


def _load_client() -> config.Config:
    """Load the config for a command that needs the whole client.

    Raises:
        SystemExit: this machine is a backend only, which has no client.
    """
    cfg = load_config()
    if cfg.strata.mode == "backend":
        print(
            "jarvis: backend mode only serves the model. Run this command on the Jarvis client.",
            file=sys.stderr,
        )
        raise SystemExit(2)
    return cfg


def _remote_status(
    cfg: config.Config, model: StrataModel
) -> Callable[[], dict[str, object]] | None:
    """What the control server reports about a remote model (a probe, never a generation)."""
    if cfg.strata.mode != "remote":
        return None
    return lambda: probe_fields(model.probe(), model.config.model)


def _load_for_run() -> config.Config:
    """Load the config for the voice service, after dropping the restart note it makes true.

    What a note stood for is saved in the config already; one written after the drop is kept
    for the watcher.
    """
    paths.restart_pending_file().unlink(missing_ok=True)
    for place in privacy.narrow():
        log.info("made %s private: it was open to other users", place)
    return _load_client()


def _pc_audio(cfg: config.Config) -> AppAudio | None:
    """Return what the voice service hears PC audio from, following PipeWire's graph; None if off.

    Stopping it stops the graph's follower too.
    """
    from jarvis.audio import AppAudio, GraphWatch  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime

    if not cfg.audio.listen_to_pc:
        return None
    if not cfg.audio.pc_audio_apps:
        return AppAudio([])  # all PC output: no stream to look for
    graph = GraphWatch()
    graph.start()
    return AppAudio(cfg.audio.pc_audio_apps, graph=graph)


def voice_service_lock() -> int | None:
    """Take the voice-service lock, or return None if another voice service holds it.

    Two voice services would both listen and both act on a request. The caller closes the
    descriptor when the service stops.

    Raises:
        OSError: the state directory or lock could not be opened or locked.
    """
    folder = paths.state_dir()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(folder / "voice-service.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except OSError:
        os.close(fd)
        raise
    return fd


def cmd_run(_args: argparse.Namespace) -> int:
    """Run the voice loop until stopped; a second voice service refuses to start."""
    setup_logging()
    try:
        lock = voice_service_lock()
    except OSError as exc:
        print(f"jarvis: cannot take the voice-service lock: {exc}", file=sys.stderr)
        return 1
    if lock is None:
        print(
            "jarvis: the voice service is already running; stop it first "
            f"(`systemctl --user stop {JARVIS_UNIT}`).",
            file=sys.stderr,
        )
        return 1
    try:
        return _run_voice_service()
    finally:
        os.close(lock)


START_PHASES = ("imports", "config", "agent", "speaker", "audio", "wake", "loop", "listening")


class _StartClock:
    """Times the voice service's start on a monotonic clock, phase by phase."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        """Start timing now."""
        super().__init__()
        self._clock = clock
        self._began = self._last = clock()
        self._phases: dict[str, float] = {}

    def phase(self, name: str) -> None:
        """End the phase `name`: the time since the one before it ended."""
        now = self._clock()
        self._phases[name] = now - self._last
        self._last = now

    def seconds(self) -> dict[str, float]:
        """Return each phase's seconds so far and, as `total`, the seconds since the start."""
        return {
            name: round(value, 3)
            for name, value in {**self._phases, "total": self._clock() - self._began}.items()
        }


def _live_settings(agent: Agent) -> dict[str, Callable[[], dict[str, object]]]:
    """Return what the running voice service does to take each setting a command saves.

    A command names the setting (`control.apply`); each entry reads the saved config itself, so
    nothing but the name travels over the socket, and each returns the value it took for the audit
    log. A setting not listed here needs a restart, and
    to take one more live, add its entry here and have its command use `_apply_or_restart`.
    """

    def consent() -> dict[str, object]:
        bypass = config.load().boundaries.bypass_consent
        agent.set_bypass_consent(on=bypass)
        return {"bypass_consent": bypass}

    return {"boundaries.bypass_consent": consent}


def _run_voice_service() -> int:  # ruff: ignore[too-many-locals,too-many-statements] - the voice service's parts, wired together here
    start = _StartClock()
    from jarvis.audio import (  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need
        MIC_STALL_S,
        FileWarmer,
        Microphone,
        PausableMic,
        Vad,
        VoxtypeWatch,
        audio_playing_elsewhere,
        screen_locked,
    )
    from jarvis.voice import PcListener, VoiceLoop  # ruff: ignore[import-outside-top-level] - imports jarvis.audio, which loads numpy and ONNX Runtime

    start.phase("imports")
    cfg = _load_for_run()
    start.phase("config")
    # The hint is the agent's, built after the transcribers that `pc_audio_listen` needs; it is
    # first asked for once a request is heard.
    request, answer = transcribers(cfg, lambda: jarvis.hint())  # ruff: ignore[unnecessary-lambda] - `jarvis` is built below
    mic = PausableMic(Microphone(cfg.audio.source, stall_s=MIC_STALL_S))
    listening = _pc_listening(cfg, answer, paused=lambda: mic.paused)
    recording = OutputRecorder(
        paths.recordings_dir(),
        on_saved=lambda path: jarvis.audit.record(
            "recording_saved", speaker="jarvis", filename=path.name
        ),
    )
    try:
        jarvis = build(
            cfg,
            via=VOICE_VIA,
            units=StrataUnits(),
            listening=listening,
            recording=recording,
            voice_control=voices.VoiceControl(
                cfg.audio.voice, lambda chosen: _switch_voice(speaker, cfg, chosen), cfg.audio.rvc
            ),
        )
    except SetupError as exc:
        print(f"jarvis: {exc}", file=sys.stderr)
        return 2
    start.phase("agent")
    speaker = _speaker(cfg, recording)
    start.phase("speaker")
    pc_audio = _pc_audio(cfg)
    stop_requested, refresh_stop = threading.Event(), threading.Event()

    def stop(_signum: int, _frame: object) -> None:
        # A signal handler interrupts whatever the main thread holds (the speaker's lock, say),
        # so it only raises the flag; the stopper thread does the stopping.
        stop_requested.set()

    def stopper() -> None:
        stop_requested.wait()
        refresh_stop.set()
        speaker.stop()
        mic.stop()
        if pc_audio is not None:
            pc_audio.stop()
        if listening is not None:
            listening.hearing.stop()

    stopping = threading.Thread(target=stopper, name="jarvis-stopper", daemon=True)
    stopping.start()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    # Off the request path: the Spotify login and library (for the hint and matching) are kept
    # warm, so the first request does not wait for them.
    if jarvis.ops is not None:
        jarvis.ops.start_refresh(refresh_stop)
    model_file = speech_model_file(cfg.audio)
    speech_model = FileWarmer(model_file)
    mic.start()
    pinned = _pin_speech_model(cfg.audio, model_file)  # held for as long as the service runs
    start.phase("audio")
    wakes = [wake_word(cfg), *([wake_word(cfg)] if pc_audio is not None else [])]
    start.phase("wake")

    def after_sleep() -> None:
        handler.after_sleep()  # made below, once the loop it controls exists

    def prewarm() -> None:
        speech_model.start()  # read from the disk while the request is still being said
        handler.prewarm()  # made below, as above

    keys = ConfirmKey(audit=jarvis.audit)  # pressed through the socket, waited on by the loop

    voxtype = VoxtypeWatch()  # started with the loop, so nothing before can leave it running
    jobs = JobStore(paths.schedule_file())
    notices = _Notices()
    clips = _wake_clips(cfg.audio)
    loop = VoiceLoop(
        jarvis.agent,
        mic,
        wakes[0],
        Vad(cfg.data_dir / VAD_MODEL),
        speaker,
        cfg.audio,
        request,
        prewarm=prewarm,
        pc=None
        if pc_audio is None
        else PcListener(
            pc_audio,
            wakes[-1],
            Vad(cfg.data_dir / VAD_MODEL),
            None if listening is None else listening.hearing,
        ),
        transcribe_answer=answer,
        names=(cfg.persona.name,),
        language=PersonaStore(paths.persona_file()).language,
        dictating=voxtype.dictating,
        meeting=voxtype.meeting,
        media_playing=audio_playing_elsewhere,
        audit=jarvis.audit,
        paused=lambda: mic.paused,
        until_resumed=mic.wait_resumed,
        reopen=mic.recover,
        locked=_never if cfg.audio.listen_when_locked else screen_locked,
        after_sleep=after_sleep,
        keys=keys,
        due=jobs.take_due,
        ran=jobs.note,
        begin=jobs.begin,
        schedule_ready=jobs.may_be_due,
        watching=jarvis.watch,
        notices=notices.take,
        clips=clips,
    )
    start.phase("loop")
    handler = control.Controls(
        loop,
        mic,
        jarvis.model,
        jarvis.audit,
        keys=keys,
        live=_live_settings(jarvis.agent),
        prime=jarvis.agent.prime,
        prime_if_changed=jarvis.agent.prime_if_changed,
        remote_status=_remote_status(cfg, jarvis.model),
    )
    _start_model_worker(
        jarvis.switcher,
        loop,
        refresh_stop,
        handler.warm_at_start,
        notices,
        local=cfg.strata.mode == "local",
    )
    speech_model.start()
    jarvis.audit.record("service_started", bypass_consent=cfg.boundaries.bypass_consent)

    def ready() -> None:
        start.phase("listening")
        jarvis.audit.record("service_ready", **start.seconds())

    try:
        return _run_until_stopped(
            loop,
            stop_requested,
            _serve_controls(handler, jarvis.audit),
            voxtype,
            wakes,
            recording=recording,
            ready=ready,
        )
    finally:
        stop_requested.set()
        stopping.join()
        _let_go(pinned)
        _close_wake_clips(clips)


MODE_CHECK_S = 60.0  # how often the voice service looks whether coding mode idled too long


class _Notices:
    """The voice service's own lines to say, put by its watchers and taken by the voice loop."""

    def __init__(self) -> None:
        """Hold nothing yet."""
        super().__init__()
        self._lines: list[str] = []
        self._lock = threading.Lock()

    def put(self, text: str) -> None:
        """Keep `text` for the loop to say between requests."""
        with self._lock:
            self._lines.append(text)

    def take(self) -> list[str]:
        """Return the lines waiting, and forget them."""
        with self._lock:
            lines, self._lines = self._lines, []
        return lines


def _start_model_worker(  # ruff: ignore[too-many-arguments] - the voice service's parts
    switcher: modes.Switcher | None,
    loop: VoiceLoop,
    stop: threading.Event,
    warm_at_start: Callable[[], None],
    notices: _Notices,
    *,
    local: bool,
) -> None:
    """Start model warming and, where a switcher is available, watch for expired coding mode.

    With a local model server (`local`), the same watch starts it again when it stopped by
    itself, and puts a line in `notices` when it gives up.
    """
    if switcher is None:
        warm_at_start()
        return
    threading.Thread(
        target=_back_when_idle,
        args=(switcher, loop, stop, warm_at_start, notices),
        kwargs={"local": local},
        name="jarvis-mode-idle",
        daemon=True,
    ).start()


def _back_when_idle(  # ruff: ignore[too-many-arguments] - the voice service's parts
    switcher: modes.Switcher,
    loop: VoiceLoop,
    stop: threading.Event,
    warm_at_start: Callable[[], None],
    notices: _Notices,
    *,
    local: bool,
) -> None:
    """Return from expired coding mode before startup warming and between requests.

    Each check also starts the model server again when it stopped by itself (`strataguard`).
    No check runs while Jarvis is paused; the first after the resume catches up.
    """
    keeper = (
        strataguard.Keeper(
            _KeptUnit(STRATA_UNIT),
            tell=notices.put,
            audit=AuditLog(paths.audit_file(), tags={"via": VOICE_VIA}),
            lock=modes.locked_if_free,
        )
        if local
        else None
    )
    _check_mode_idle(switcher)
    if not stop.is_set():
        warm_at_start()
    while not stop.wait(MODE_CHECK_S):
        # Paused, the model stays free (a game may need the memory): neither a mode's return nor
        # a restart of a model server that stopped loads it again until resume.
        if str(loop.state) == "idle" and not loop.paused:
            _check_mode_idle(switcher)
            if keeper is not None:
                _keep_server(keeper)


class _KeptUnit:
    """The model server's unit as `strataguard.Keeper` reads and starts it."""

    def __init__(self, unit: str) -> None:
        """Watch and start `unit`."""
        super().__init__()
        self._unit = unit

    def state(self) -> strataguard.UnitState | None:
        """Return the unit's state from `systemctl --user show`, None when it cannot be read."""
        try:
            done = subprocess.run(
                [
                    "systemctl",
                    "--user",
                    "show",
                    "--property=LoadState,ActiveState,Result,ConditionResult",
                    self._unit,
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=SYSTEMCTL_QUERY_S,
            )
        except OSError, subprocess.TimeoutExpired:
            return None
        values = dict(line.split("=", 1) for line in done.stdout.splitlines() if "=" in line)
        if done.returncode or "ActiveState" not in values or values.get("LoadState") != "loaded":
            return None  # no unit (a remote client, or before `jarvis setup`): nothing to keep
        return strataguard.UnitState(
            values["ActiveState"],
            values.get("Result", ""),
            condition=values.get("ConditionResult", "yes") != "no",
        )

    def start(self) -> bool:
        """Clear a failed state (and its start limit), then start the unit without waiting."""
        reset_failed(self._unit)
        return systemctl("start", "--no-block", self._unit) == 0


def _keep_server(keeper: strataguard.Keeper) -> None:
    """Run one check of the model server; a failure is logged, never ends the watch."""
    try:
        keeper.check()
    except Exception:
        log.exception("could not check the model server")


def _check_mode_idle(switcher: modes.Switcher) -> None:
    """Keep warming and later idle checks available when the mode files cannot be opened."""
    try:
        switcher.back_if_idle()
    except OSError as exc:
        log.warning("could not check for an expired coding mode: %s", exc)


def _run_until_stopped(  # ruff: ignore[too-many-arguments] - the live voice service's resources
    loop: VoiceLoop,
    stop_requested: threading.Event,
    controls: control.ControlServer,
    voxtype: VoxtypeWatch,
    wakes: list[WakeWord | FallbackWake],
    *,
    recording: OutputRecorder | None = None,
    ready: Callable[[], None] = lambda: None,
) -> int:
    """Run `loop` with Voxtype's status followed, then end what the run started.

    `ready` is called once everything is up, as the loop starts to listen.
    """
    from jarvis.audio import FallbackWake  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need

    try:
        _watch_for_restart_note(loop, stop_requested)
        voxtype.start()
        ready()
        loop.run(stop_requested.is_set)
    except Exception:
        if stop_requested.is_set():
            return 0
        raise
    finally:
        controls.close()
        if recording is not None:
            recording.close()
        voxtype.stop()
        for wake in wakes:  # an Azure helper ends with its input; end it now, not at exit
            if isinstance(wake, FallbackWake):
                wake.close()
    return 0


def _wake_clips(audio: config.AudioConfig) -> WakeClips | None:
    """Return what keeps the microphone's wakes (`audio.keep_wake_clips`); None when off."""
    if not audio.keep_wake_clips:
        return None
    from jarvis.wakeclips import WakeClips  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need

    log.info("keeping the audio of each microphone wake (audio.keep_wake_clips)")
    return WakeClips(paths.wake_clips_dir())


def _close_wake_clips(clips: WakeClips | None) -> None:
    """Write the wake clips still held, when any are kept."""
    if clips is not None:
        clips.close()


def _let_go(pinned: PinOnThread | None) -> None:
    """Let the speech model's file go from memory, when it was held."""
    if pinned is not None:
        pinned.release()


def _pin_speech_model(audio: config.AudioConfig, model_file: Path | None) -> PinOnThread | None:
    """Start holding the speech model's file in memory (`audio.transcribe_pin`); None when not."""
    from jarvis.audio import PinOnThread  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need

    if not audio.transcribe_pin:
        return None
    if model_file is None:
        log.warning("audio.transcribe_pin: Jarvis cannot tell which file this speech model is")
        return None
    pinner = PinOnThread(model_file)
    pinner.start()
    return pinner


def _update_plugins(cfg: config.Config, audit: AuditLog) -> None:
    """Bring the plugins up to date as part of `jarvis update --apply`."""
    pluginsync.update_all(cfg, launch_for_update, audit)


LISTEN_WAIT_S = 8.0  # how long a speech-test card waits for speech to start


def _listening() -> bool:
    """Whether a running Jarvis may hold the microphone: it runs, and has not said it is paused."""
    status = control.send("status", timeout=1.0)
    return status is not None and status.get("paused") is not True


def _listener(
    cfg: config.Config,
) -> tuple[Callable[[], NDArray[np.int16] | None], Callable[[], None]]:
    """Return a capture of one request as Jarvis takes it after the wake word, and its stop."""
    from jarvis.audio import MIC_STALL_S, Microphone, Vad  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need
    from jarvis.voice import capture_utterance  # ruff: ignore[import-outside-top-level] - imports jarvis.audio

    mic = Microphone(cfg.audio.source, stall_s=MIC_STALL_S)
    vad = Vad(cfg.data_dir / VAD_MODEL)
    settings = cfg.audio.model_copy(
        update={"no_speech_timeout_s": max(cfg.audio.no_speech_timeout_s, LISTEN_WAIT_S)}
    )
    mic.start()

    def listen() -> NDArray[np.int16] | None:
        mic.drain()
        print("  listening…")
        return capture_utterance(mic.frames(), vad, settings).samples

    return listen, mic.stop


def _compare_scores(scores: list[Path]) -> int:
    """Print whether two saved scores differ beyond chance; return the exit code."""
    from jarvis import speechtest  # ruff: ignore[import-outside-top-level] - imports jarvis.audio

    if len(scores) != 2:  # ruff: ignore[magic-value-comparison] - a pair
        print("jarvis: compare takes two score files saved by `score --out`", file=sys.stderr)
        return 2
    try:
        first, second = (json.loads(path.read_text(encoding="utf-8")) for path in scores)
        print(speechtest.compare(first, second))
    except (OSError, ValueError) as exc:  # ScoreError is a ValueError
        print(f"jarvis: a score could not be read: {exc}", file=sys.stderr)
        return 2
    return 0


def cmd_speech_test(args: argparse.Namespace) -> int:
    """Record a private set of your requests, score speech-to-text on it, or compare two scores."""
    from jarvis import speechtest  # ruff: ignore[import-outside-top-level] - imports jarvis.audio
    from jarvis.audio import AudioError  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need

    if args.action == "compare":
        return _compare_scores(args.scores)
    cfg = load_config()
    folder = args.dir or cfg.data_dir / "speech-test"
    audio = cfg.audio.model_copy(
        update={
            key: value
            for key, value in (
                ("transcribe_engine", args.engine),
                ("transcribe_model", args.model),
                ("vocabulary_hint", False if args.no_hint else None),
            )
            if value is not None
        }
    )
    cfg = cfg.model_copy(update={"audio": audio})
    try:
        jarvis = build(cfg, via="speech-test")
    except SetupError as exc:
        print(f"jarvis: {exc}", file=sys.stderr)
        return 2
    if jarvis.ops is not None:
        jarvis.ops.refresh()  # your artists, for the cards and the hint
    if args.action == "record" and _listening():
        print("jarvis: Jarvis is listening; `jarvis pause` it first, then record", file=sys.stderr)
        return 1
    heard_with = f"{audio.transcribe_engine or 'default'} {audio.transcribe_model}".strip()
    artists = jarvis.ops.artist_names() if jarvis.ops is not None else []
    if args.action == "record" and not artists:
        print("No artists from Spotify, so every card is an open request.")
    try:
        # ValueError: a --model path TOML can't hold
        request, _answer = transcribers(cfg, jarvis.hint, "voxtype-speech-test.toml")
        if args.action == "record":
            return _record_set(cfg, folder, request, args, (artists, heard_with))
        print(f"Scoring {folder} with {heard_with} …")
        results = speechtest.score(folder, request, print)
    except (AudioError, speechtest.FolderError, OSError, ValueError) as exc:
        print(f"jarvis: {exc}", file=sys.stderr)
        return 1
    print(speechtest.report(results))
    if args.out is not None:
        write_atomic(args.out, json.dumps(results, ensure_ascii=False, indent=1) + "\n", 0o600)
        print(f"Saved each request's result to {args.out}.")
    return 0


def _record_set(
    cfg: config.Config,
    folder: Path,
    request: _Transcriber,
    args: argparse.Namespace,
    about: tuple[list[str], str],
) -> int:
    """Record `args.count` cards into `folder`; return the exit code.

    `about` holds the owner's artists, for the cards, and the transcriber that hears first.
    """
    artists, heard_with = about
    from jarvis import speechtest  # ruff: ignore[import-outside-top-level] - imports jarvis.audio

    rng = random.Random()  # ruff: ignore[suspicious-non-cryptographic-random-usage] - card order
    to_say = speechtest.cards(artists, args.count, rng)
    print(f"Recording into {folder}. Say each card in your own words, as you would to Jarvis,")
    print("without the wake word.")
    listen, stop = _listener(cfg)
    try:
        saved = speechtest.record(
            folder,
            to_say,
            listen,
            request,
            ask=input,
            show=print,
            music=args.music,
            heard_with=heard_with,
        )
    finally:
        stop()
    print(f"Saved {saved} requests; `jarvis speech-test score` scores the set.")
    return 0


def cmd_archive(args: argparse.Namespace) -> int:
    """Export the local archive without starting any service."""
    debug_dir = os.environ.get("JARVIS_DEBUG_AUDIO_DIR")
    inputs = args.input_recordings
    if inputs is None and debug_dir and Path(debug_dir).is_dir():
        inputs = Path(debug_dir)
    try:
        saved = archivezip.export(paths.state_dir(), args.destination, input_recordings=inputs)
    except FileExistsError:
        print(f"jarvis: {args.destination} already exists", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"jarvis: could not export the archive: {exc}", file=sys.stderr)
        return 1
    args.archive_summary = {"path": str(args.destination), **asdict(saved)}
    print(
        cliout.note(
            f"Saved {saved.transcripts} transcripts, {saved.user_recordings} microphone WAVs and "
            f"{saved.jarvis_recordings} Jarvis WAVs to {args.destination}"
        )
    )
    return 0


def cmd_forget(_args: argparse.Namespace) -> int:
    """Delete everything Jarvis kept about the owner, once the owner typed the confirmation.

    Refused while anything of Jarvis could write it again: the voice service or a `jarvis run`
    (the voice-service lock), a chat window (its lock), a request any process is answering (a
    `jarvis ask`, a `jarvis acp` request, a chat or voice one: the mode-answering lock) and the
    model server (its unit, which holds the log). A `jarvis acp` that is open but idle holds
    nothing Jarvis can see, so the refusal cannot cover it: close it in T3 Code first. The locks
    are held while it deletes, so none of these can start meanwhile.
    """
    chat = chat_window_lock()
    if chat is None:
        print("jarvis: close the chat window first; it keeps its conversation.", file=sys.stderr)
        return 2
    try:
        voice = voice_service_lock()
    except OSError as exc:
        os.close(chat)
        print(f"jarvis: cannot check whether Jarvis runs: {exc}", file=sys.stderr)
        return 2
    try:
        if (why := _forget_blocked(voice_held=voice is None)) is not None:
            print(f"jarvis: {why}", file=sys.stderr)
            return 2
        return _forget_everything()
    finally:
        os.close(chat)
        if voice is not None:
            os.close(voice)


def _forget_blocked(*, voice_held: bool) -> str | None:
    """Return why nothing may be forgotten now (something of Jarvis runs), or None."""
    stop = "stop Jarvis first (`jarvis stop`, and close any `jarvis ask` or `jarvis acp`)"
    if voice_held or unit_state(JARVIS_UNIT) in RUNNING:
        return f"{stop}; the voice service would write it all again."
    if unit_state(STRATA_UNIT) in RUNNING:
        return f"{stop}; the model server is writing its log."
    with modes.nobody_answering() as free:
        if not free:
            return f"{stop}; a request is being answered."
    return None


def _forget_everything() -> int:
    """Say what `jarvis forget --everything` deletes, ask for the confirmation and delete it."""
    found = privacy.present()
    if not found:
        print("Nothing is kept: there is nothing to forget.")
        return 0
    print("This deletes, for good:")
    for item in found:
        print(f"  - {item.what}")
    print(
        "Your config, the model and voice files and Strata's key stay, as do the files Jarvis made "
        "for you and any copy you exported."
    )
    try:
        typed = input(f'Type "{privacy.FORGET_PHRASE}" to go on: ')
    except EOFError:
        typed = ""
    if typed.strip().lower() != privacy.FORGET_PHRASE:
        print("Nothing was deleted.")
        return 1
    deleted, failed = privacy.forget_everything()
    for what in deleted:
        print(cliout.check(f"deleted {what}", ok=True))
    for what in failed:
        print(cliout.check(f"could not delete {what}", "delete it by hand", ok=False))
    return 1 if failed else 0


COMMANDS: dict[str, Callable[[argparse.Namespace], int]] = {
    "help": cmd_help,
    "start": cmd_start,
    "stop": cmd_stop,
    "restart": cmd_restart,
    "logs": cmd_logs,
    "archive": cmd_archive,
    "forget": cmd_forget,
    "setup": cmd_setup,
    "spotify-login": cmd_spotify_login,
    "ask": cmd_ask,
    "acp": cmd_acp,
    "chat": cmd_chat,
    "run": cmd_run,
    "doctor": cmd_doctor,
    "update": lambda args: update.command(args, launch_for_update, _update_plugins),
    "status": cmd_status,
    "pause": cmd_pause,
    "resume": cmd_resume,
    "hush": cmd_hush,
    "confirm": cmd_confirm,
    "unload": cmd_unload,
    "pc-audio": cmd_pc_audio,
    "consent": cmd_consent,
    "tools": cmd_tools,
    "plugins": lambda args: pluginsync.command(args, launch_for_update),
    "speed": cmd_speed,
    "voice": cmd_voice,
    "wake": cmd_wake,
    "model": cmd_model,
    "speech-test": cmd_speech_test,
}


def main(argv: Sequence[str] | None = None) -> int:
    """Run the `jarvis` command and return its exit code."""
    words = sys.argv[1:] if argv is None else list(argv)
    if cliout.agent_mode(asked=any(word in AGENT_FLAGS for word in words)):
        return _agent_main(words)
    args = build_parser().parse_args(words)
    if args.command is None:
        return cmd_overview(args)
    try:
        return COMMANDS[args.command](args)
    except TimeoutError as exc:  # the settings stayed locked by another save (`config.save`)
        print(f"jarvis: {exc}; try again in a moment", file=sys.stderr)
        return 1


AGENT_FLAGS = frozenset({"--agent", "--agent-format"})


def _agent_main(words: list[str]) -> int:
    """`main` for an agent: even a mistyped command line is answered in one line of JSON."""
    out, err = io.StringIO(), io.StringIO()
    args: argparse.Namespace | None = None
    code = 2
    with cliout.captured(out, err):
        try:
            args = build_parser().parse_args(words)
        except SystemExit as exc:  # --help, or arguments argparse refused
            code = exc.code if isinstance(exc.code, int) else 2
    if args is not None:
        return answer_agent(args)
    command = next((word for word in words if word in COMMANDS), None)
    cliout.emit(
        {
            "command": command,
            "ok": code == 0,
            "exit": code,
            "output": _lines(out.getvalue()),
            "errors": _lines(err.getvalue()),
        }
    )
    return code


# Commands that wait on a person or follow a live stream: they have no one-line answer.
INTERACTIVE = frozenset(
    {"acp", "chat", "forget", "logs", "run", "ask", "speech-test", "spotify-login"}
)


def _lines(text: str) -> list[str]:
    return [cliout.strip(line) for line in text.splitlines() if line.strip()]


def _agent_speed(_args: argparse.Namespace) -> dict[str, object]:
    return {"speech_speed": config.load().audio.speech_speed}


def _agent_voice(_args: argparse.Namespace) -> dict[str, object]:
    audio = config.load().audio
    current = audio.voice
    return {
        "voice": current,
        "voices": [
            {
                "id": v.choice,
                "accent": v.accent,
                "gender": v.gender,
                "grade": v.grade,
                "about": v.about,
                "current": v.setting == current,
            }
            for v in voices.catalogue(audio.rvc)
        ],
    }


def _agent_consent(_args: argparse.Namespace) -> dict[str, object]:
    bypass = config.load().boundaries.bypass_consent
    return {"consent": "bypassed" if bypass else "asks", "said": CONSENT_SAID[bypass]}


def _tool_entry(s: ToolSetting) -> dict[str, object]:
    return {
        "name": s.name,
        "setting": s.label,
        "state": s.state.value,
        "shipped": s.shipped.value,
        "changed": s.state is not s.shipped,
        "description": s.description or s.summary,
    }


def _agent_tools(args: argparse.Namespace) -> dict[str, object]:
    rows = all_tool_settings(config.load())
    if args.name is not None:
        return {"tool": next((_tool_entry(s) for s in rows if s.name == args.name), None)}
    return {"tools": [_tool_entry(s) for s in rows]}


# Commands whose answer has fields of its own; any other command's answer carries its lines.
def _agent_plugins(args: argparse.Namespace) -> dict[str, object]:
    if args.action == "review":
        return {"reviews": args.plugin_reviews}
    return {"marketplaces": pluginsync.inventory(config.load(), launch_for_update)}


def _agent_archive(args: argparse.Namespace) -> dict[str, object]:
    return cast("dict[str, object]", args.archive_summary)


AGENT_FIELDS: dict[str, Callable[[argparse.Namespace], dict[str, object]]] = {
    "archive": _agent_archive,
    "plugins": _agent_plugins,
    "speed": _agent_speed,
    "voice": _agent_voice,
    "consent": _agent_consent,
    "tools": _agent_tools,
}


def answer_agent(args: argparse.Namespace) -> int:
    """Run the command and write its answer as one line of JSON (`jarvis.cliout`)."""
    name = args.command or "status"
    if name in INTERACTIVE:
        said = f"{name} is interactive: run it in a terminal, without --agent"
        cliout.emit({"command": name, "ok": False, "exit": 2, "errors": [said]})
        return 2
    out, err = io.StringIO(), io.StringIO()
    answer: dict[str, object] = {"command": name}
    with cliout.captured(out, err):
        try:
            code = _run_for_agent(name, args, answer)
        except SystemExit as exc:  # a command that gives up the way argparse does
            code = exc.code if isinstance(exc.code, int) else 1
            if isinstance(exc.code, str):
                print(exc.code, file=sys.stderr)
        except Exception:  # ruff: ignore[blind-except] - the agent still gets its one line, and the traceback
            code = 1
            traceback.print_exc()
    answer |= {"ok": code == 0, "exit": code}
    printed, errors = _lines(out.getvalue()), _lines(err.getvalue())
    if name == "status" and printed:
        answer |= json.loads(printed[-1])
    elif name not in AGENT_FIELDS and name != "doctor":
        answer["output"] = printed
    if errors or (name not in AGENT_FIELDS and name not in {"doctor", "status"}):
        answer["errors"] = errors
    cliout.emit(answer)
    return code


def _run_for_agent(name: str, args: argparse.Namespace, answer: dict[str, object]) -> int:
    """Run command `name`, adding its own fields to `answer`; return its exit code."""
    if name == "doctor":
        report = doctor_report(args)
        answer |= _doctor_fields(report)
        return int(bool(report.failed))
    if name == "status":
        args.json = True
        return cmd_status(args)
    code = COMMANDS[name](args)
    if code == 0 and name in AGENT_FIELDS:
        answer |= AGENT_FIELDS[name](args)
    return code


def _doctor_fields(report: DoctorReport) -> dict[str, object]:
    checks = [
        {"status": "ok" if ok else "fail", "what": what, "fix": "" if ok else fix}
        for ok, what, fix in report.checks
    ]
    checks += [{"status": "ok", "what": line, "fix": ""} for line in report.verified]
    notes = [cliout.strip(cliout.note(line))[len("note ") :] for line in report.notes]
    return {"checks": checks, "notes": notes, "summary": report.summary}
