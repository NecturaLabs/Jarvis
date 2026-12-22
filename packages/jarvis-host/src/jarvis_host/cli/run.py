"""`jarvisctl run`: the voice service, its parts wired together."""

import fcntl
import functools
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
from typing import TYPE_CHECKING

from jarvis import config, paths, profiles
from jarvis.audit import AuditLog
from jarvis.files import write_atomic
from jarvis.logline import event, ms_since
from jarvis.operations import OperationError, OperationStoppedError, current_request
from jarvis.secretfile import private_folder
from jarvis_host import control, modes, mutes, privacy, strataguard, stratalog, voices
from jarvis_host.activity import VOICE_VIA
from jarvis_host.app import SetupError, build, echoes_hint
from jarvis_host.cli.common import (
    VAD_MODEL,
    azure_files,
    load_config,
    probe_fields,
    speech_model_file,
    wake_files,
)
from jarvis_host.cli.units import (
    RESTART_FAILED,
    SYSTEMCTL_QUERY_S,
    StrataUnits,
    reset_failed,
    restart_if_running,
    systemctl,
)
from jarvis_host.logsetup import log_start, setup_logging
from jarvis_host.media import download
from jarvis_host.owner import OwnerDetails
from jarvis_host.pc.hearing import Listening, PcHearing
from jarvis_host.persona import PersonaStore
from jarvis_host.recording import OutputRecorder
from jarvis_host.schedule import JobStore
from jarvis_host.services import JARVIS_UNIT, STRATA_UNIT
from jarvis_host.sing.handover import SongQueue, sweep

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable, Sequence
    from pathlib import Path

    import numpy as np
    from numpy.typing import NDArray

    from jarvis.model import StrataModel
    from jarvis_host.audio import (
        AppAudio,
        FallbackWake,
        PinOnThread,
        Speaker,
        VoxtypeWatch,
        WakeWord,
    )
    from jarvis_host.rvc import RvcSpeech
    from jarvis_host.voice import Acknowledgements, VoiceLoop
    from jarvis_host.voicelibrary import VoiceLibrary
    from jarvis_host.wakeclips import WakeClips

log = logging.getLogger(__name__)


WAKE_NAME = re.compile(r"\bjarvis\b", re.IGNORECASE)  # what an Azure model also wakes on


def livekit_wake(cfg: config.Config) -> WakeWord:
    """Return LiveKit's detector for the wake words that are on (it skips any unusable file)."""
    from jarvis_host.audio import WakeWord  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need

    return WakeWord(
        wake_files(cfg),
        cfg.audio.wake_threshold,
        cfg.audio.wake_thresholds,
        over_speech=cfg.audio.barge_in_threshold,
    )


def wake_word(cfg: config.Config) -> WakeWord | FallbackWake:
    """Return the wake word detector `audio.wake_engine` names.

    An Azure model that cannot start (no model file, no helper Python) falls back to LiveKit's,
    so a switch never leaves Jarvis deaf; `jarvisctl doctor` says why.
    """
    from jarvis_host.audio import (  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need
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
        target=restart_when_pending, args=(loop, stop), name="jarvis-restart-pending", daemon=True
    ).start()


def restart_when_pending(loop: VoiceLoop, stop: threading.Event) -> None:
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
            # The note, or the choice moved on from the profile this runs in: the choice is
            # the record, so a note that was never written or lies in the other environment's
            # folder does not strand the service (ADR 0043).
            if (note.exists() or profiles.stale()) and str(loop.state) == "idle":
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


type Transcriber = Callable[[NDArray[np.int16]], str]
type Clean = Callable[[NDArray[np.int16]], NDArray[np.int16]]  # turns the noise behind speech down


def _pc_listening(
    cfg: config.Config,
    answer: Transcriber,
    *,
    paused: Callable[[], bool],
    muted: Callable[[], bool] = lambda: False,
) -> Listening:
    """Return how the voice service hears PC audio for `pc_audio_listen`.

    It reads with the unhinted speech-to-text: the vocabulary hint names the owner's tools and
    music, which another person's words in a call need not hold. A say-nothing hallucination
    (`is_phantom`) counts as no speech. A listen ends once `paused` or `muted` is true, and none
    starts while `muted` is (the owner muted PC audio).
    """
    import numpy as np  # ruff: ignore[import-outside-top-level] - loaded only by the voice service

    from jarvis_host.audio import AudioError, is_phantom  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need

    def heard(frames: Sequence[NDArray[np.int16]]) -> str:
        try:
            text = answer(np.concatenate(frames))
        except AudioError as exc:
            msg = f"speech-to-text failed: {exc}"
            raise OperationError(msg) from exc
        return "" if is_phantom(text) else text

    return Listening(
        PcHearing(cfg.audio.pc_audio_recall_s, paused=lambda: paused() or muted()), heard, muted
    )


type Heard = Callable[[NDArray[np.int16], str], str]  # (samples, the words to expect) to text


def _voxtype(audio: config.AudioConfig, settings: Path) -> Heard:
    """Return what hears a recording with Voxtype on this PC, on settings written to `settings`."""
    from jarvis_host.audio import cardroom, foreign_language, transcribe, voxtype_settings  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need

    engine, model = audio.transcribe_engine, audio.transcribe_model
    whisper = engine in cardroom.WHISPER
    private_folder(settings.parent)
    languages = audio.transcribe_languages
    # With several languages the GGUF engine detects; one it gets wrong is heard again pinned.
    several = len(languages) > 1

    def written(suffix: str, *, short_window: bool) -> tuple[Path, Path]:
        """Write the settings for every language and for the first alone; return the two files."""

        def file(name: str, spoken: list[str]) -> Path:
            path = settings.with_name(f"{settings.stem}{suffix}{name}.toml")
            text = voxtype_settings(
                audio.transcribe_threads,
                short_window=short_window,
                engine=engine,
                model=model,
                backend=audio.transcribe_backend,
                languages=spoken,
            )
            write_atomic(path, text, 0o600)
            return path

        every = file("", languages)
        return every, file("-first", languages[:1]) if several else every

    on_cpu = written("", short_window=audio.transcribe_short_window)
    # On the graphics card the full window costs next to nothing, and hears better (`cardroom`).
    with_card = written("-card", short_window=False) if audio.transcribe_short_window else on_cpu
    model_file = speech_model_file(audio)

    def heard(samples: NDArray[np.int16], primed: str) -> str:
        card = cardroom.on_card(engine, model_file)
        every, first = with_card if card else on_cpu
        hide = whisper and not card
        # Only Whisper reads `--initial-prompt`; another engine would ignore the hint.
        primed = primed if whisper else ""
        text = transcribe(samples, engine, model, primed, settings=every, hide_card=hide)
        if several and foreign_language(text, languages):
            text = transcribe(samples, engine, model, primed, settings=first, hide_card=hide)
        return text

    return heard


def on_server(audio: config.AudioConfig) -> Heard | None:
    """Return what hears a recording on the owner's speech server, or None when none is set.

    It raises `SpeechServerError` when the server does not answer.
    """
    from jarvis_host.audio import foreign_language  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need
    from jarvis_host.audio.speechserver import speech_server  # ruff: ignore[import-outside-top-level] - as above

    server = speech_server(audio.speech_server)
    if server is None:
        return None
    languages = audio.transcribe_languages

    def heard(samples: NDArray[np.int16], primed: str) -> str:
        text = server.transcribe(samples, languages, primed)
        if len(languages) > 1 and foreign_language(text, languages):
            text = server.transcribe(samples, languages[:1], primed)
        return text

    return heard


def _server_first(audio: config.AudioConfig, here: Heard) -> Heard:
    """Return what hears a recording on the owner's speech server, or with `here` without it."""
    from jarvis_host.audio.speechserver import SpeechServerError  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need

    there = on_server(audio)
    if there is None:
        return here

    def heard(samples: NDArray[np.int16], primed: str) -> str:
        try:
            return there(samples, primed)
        except SpeechServerError as exc:
            log.warning("%s; transcribing on this PC", exc)
            return here(samples, primed)

    return heard


def _noise_removal(cfg: config.Config) -> Clean | None:
    """Return what turns the noise in a recording down, in the speech process when it is used."""
    if cfg.audio.speech_process:
        from jarvis_host.speechproc import remote  # ruff: ignore[import-outside-top-level] - loads numpy, which most commands never need

        return remote.cleaner(remote.shared(cfg, "voice"))
    from jarvis_host.audio.clean import for_hearing  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need

    return for_hearing(cfg.data_dir)


def transcribers(
    cfg: config.Config,
    hint: Callable[[], str],
    settings_file: str = "voxtype.toml",
    removal: Callable[[config.Config], Clean | None] = _noise_removal,
) -> tuple[Transcriber, Transcriber]:
    """Return the request transcriber (with the vocabulary hint) and the plain one (without).

    Both ask the owner's speech server first when one is set (`audio.speech_server`), and Voxtype
    on this PC when there is none or it does not answer. Voxtype runs with Jarvis's own settings,
    written here to `settings_file` in Jarvis's config folder; the owner's Voxtype config is never
    touched. Voxtype rereads the file for each run, so a command trying another engine beside a
    running Jarvis writes its own. With `audio.clean_speech` the noise behind the speech is turned
    down first, by what `removal` returns; the recording itself stays as it was for whoever else
    keeps it.
    """
    from jarvis_host.audio import foreign_language  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need

    audio = cfg.audio
    hear = _server_first(audio, _voxtype(audio, paths.config_dir() / settings_file))
    clean = removal(cfg) if audio.clean_speech else None

    def heard(samples: NDArray[np.int16], primed: str) -> str:
        text = hear(samples if clean is None else clean(samples), primed)
        if foreign_language(text, audio.transcribe_languages):
            log.info("ignored a transcript in a language not configured")
            return ""
        return text

    # The speech server runs Whisper too, whatever engine Voxtype is set to.
    hinted = audio.vocabulary_hint and (
        audio.transcribe_engine in {"", "whisper"} or bool(audio.speech_server)
    )

    def request(samples: NDArray[np.int16]) -> str:
        primed = hint() if hinted else ""
        text = heard(samples, primed)
        if primed and echoes_hint(text, primed):
            log.info("ignored a transcript that only repeats the vocabulary hint")
            return ""
        return text

    def answer(samples: NDArray[np.int16]) -> str:
        return heard(samples, "")

    return request, answer


def _never() -> bool:
    return False


def speech_synthesizer(
    cfg: config.Config, *, starting: bool = False
) -> Callable[[str], tuple[bytes, int]]:
    """Return what speaks in the voice of `cfg`, loaded; `starting` waits for no speech process."""
    language = PersonaStore(paths.persona_file()).language  # the language set_persona chose
    if cfg.audio.speech_process:
        from jarvis_host.speechproc import remote  # ruff: ignore[import-outside-top-level] - as below

        return remote.synthesizer(cfg, language, load=not starting)
    from jarvis_host.audio import make_synthesizer  # ruff: ignore[import-outside-top-level] - audio is loaded only for speech

    return make_synthesizer(
        cfg.data_dir,
        cfg.audio.synth_voice,
        cfg.audio.speech_speed,
        phoneme_map=cfg.audio.kokoro_phoneme_map,
        language=language,
        fallback_voice=cfg.audio.fallback_voice,
        bluetts=cfg.audio.bluetts,
        pockettts=cfg.audio.pockettts,
    )


def _load_voice(
    running: config.Config, chosen: voices.Voice, cancelled: Callable[[], bool]
) -> tuple[Callable[[str], tuple[bytes, int]], RvcSpeech | None]:
    """Load `chosen`'s synthesizer and, for an RVC voice, its converter with the model loaded.

    An RVC voice raises `RvcStoppedError` when `cancelled()` turns true while its model loads,
    and `RvcError` when the model could not be loaded.
    """
    from jarvis_host.rvc import RvcSpeech  # ruff: ignore[import-outside-top-level] - loads NumPy, only for speech

    new = voices.with_voice(running, chosen.setting)
    synthesize = speech_synthesizer(new)
    converter = RvcSpeech.for_audio(new.audio)
    if converter is not None:
        try:
            converter.start(cancelled)  # the model is loaded before the switch is promised
        except BaseException:
            converter.close()
            raise
    return synthesize, converter


def started_fields(cfg: config.Config) -> dict[str, object]:
    """Return what the `service_started` event records of the settings that widen who may act.

    A setting is read when the service starts, so each start records the one in force: turning
    `spotify.playlist_changes_by_others` on or off shows in the next start's event.
    """
    if cfg.spotify.playlist_changes and cfg.spotify.playlist_changes_by_others:
        return {"playlist_changes_by_others": True}
    return {}


def switch_voice(speaker: Speaker, running: config.Config, chosen: voices.Voice) -> None:
    """Prepare the new voice, save its setting, then start using it for speech.

    Raises:
        OperationError: The voice or its setting could not be loaded or saved.
        OperationStoppedError: The request ended while the new voice was loading.
    """
    from jarvis_host.rvc import RvcError, RvcStoppedError  # ruff: ignore[import-outside-top-level] - loads NumPy, only for speech

    request = current_request()
    cancelled = request.cancelled if request is not None else _never
    interrupted = "The voice change was interrupted."
    try:
        # At the speed saved last (`set_speech_speed`), not the one `jarvisctl run` started with.
        saved = config.load().audio.speech_speed
        synthesize, converter = _load_voice(_at_speed(running, saved), chosen, cancelled)
    except RvcStoppedError as exc:
        raise OperationStoppedError(interrupted) from exc
    except (OSError, ValueError, RvcError, config.ConfigError) as exc:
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


def _at_speed(cfg: config.Config, speed: float) -> config.Config:
    """Return the same configuration speaking at `speed`."""
    return cfg.model_copy(update={"audio": cfg.audio.model_copy(update={"speech_speed": speed})})


def set_speech_speed(speaker: Speaker, running: config.Config, speed: float) -> None:
    """Save how fast Jarvis speaks, then speak with the voice in use at that speed.

    Raises:
        OperationError: The voice could not be loaded at that speed, or the setting saved.
        OperationStoppedError: The request ended while the voice was loading.
    """
    from jarvis_host.rvc import RvcError, RvcStoppedError  # ruff: ignore[import-outside-top-level] - loads NumPy, only for speech

    request = current_request()
    cancelled = request.cancelled if request is not None else _never
    failed = "I couldn't change how fast I speak."
    try:
        current = config.load()
        chosen = voices.find(
            current.audio.voice,
            current.audio.rvc,
            current.audio.bluetts,
            current.audio.pockettts,
        )
        if chosen is None:
            raise OperationError(failed)
        synthesize, converter = _load_voice(_at_speed(running, speed), chosen, cancelled)
    except RvcStoppedError as exc:
        raise OperationStoppedError(failed) from exc
    except (OSError, ValueError, RvcError, config.ConfigError) as exc:
        log.warning("could not change the speech speed to %g: %s", speed, exc)
        raise OperationError(failed) from exc
    if cancelled():
        if converter is not None:
            converter.close()
        raise OperationStoppedError(failed)
    try:
        config.save(_at_speed(current, speed), base=current)
    except (OSError, ValueError, config.ConfigError) as exc:
        if converter is not None:
            converter.close()
        log.warning("could not save the speech speed %g: %s", speed, exc)
        raise OperationError(failed) from exc
    speaker.set_synthesizer(synthesize, converter)


def _reload_speech(
    speaker: Speaker, running: config.Config, active_voice: str, cancelled: Callable[[], bool]
) -> str:
    """Apply the saved voice and speed to the running speaker.

    Raises:
        OperationError: The saved voice is not available to this speaker.
    """
    saved = config.load().audio
    target = _at_speed(running, saved.speech_speed)
    if saved.voice == active_voice:
        synthesize = speech_synthesizer(voices.with_voice(target, active_voice))
        speaker.set_synthesizer(synthesize, keep_converter=True)
        return active_voice

    chosen = voices.find(
        saved.voice, running.audio.rvc, running.audio.bluetts, running.audio.pockettts
    )
    if chosen is None:
        msg = "the saved voice is unavailable to the running speaker"
        raise OperationError(msg)
    synthesize, converter = _load_voice(target, chosen, cancelled)
    speaker.set_synthesizer(synthesize, converter)
    return chosen.setting


def _speaker(cfg: config.Config, recording: OutputRecorder | None = None) -> Speaker:
    """Return the speaker, which hears its own wake word only when barge-in is on."""
    from jarvis_host.audio import (  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need
        SPEECH_BOOST_DB,
        OwnVoiceCheck,
        Speaker,
        SpeechBoost,
        audio_playing_elsewhere,
    )
    from jarvis_host.rvc import RvcSpeech  # ruff: ignore[import-outside-top-level] - loads NumPy, only for speech

    own_wake = None
    if cfg.audio.barge_in:
        own_wake = OwnVoiceCheck(
            livekit_wake(cfg),
            WAKE_NAME if cfg.audio.wake_engine == "azure" else None,
        )
    synthesize = speech_synthesizer(cfg, starting=True)
    converter = RvcSpeech.for_audio(cfg.audio)
    if converter is not None:
        converter.warm()
    return Speaker(
        synthesize,
        own_wake=own_wake,
        converter=converter,
        record_output=None if recording is None else recording.feed,
        cue_level=cfg.audio.cue_level,
        boost=SpeechBoost(SPEECH_BOOST_DB, audio_playing_elsewhere),
    )


def _acknowledgements(cfg: config.Config, speaker: Speaker) -> Acknowledgements:
    """Return the spoken acknowledgements, already being made on their own thread when on.

    They are made in the voice in use and the language it speaks, for the owner's name, and made
    again once any of these changed (`Acknowledgements.refresh`).
    """
    from jarvis_host.voice import Acknowledgements  # ruff: ignore[import-outside-top-level] - imports jarvis_host.audio, which loads numpy and ONNX Runtime

    owner, persona = OwnerDetails(), PersonaStore(paths.persona_file())
    acknowledgements = Acknowledgements(
        speaker.render,
        speaker.play_clip,
        voice=lambda: (speaker.voice, persona.language()),
        name=lambda: owner.details().name,
        caller=lambda: cfg.audio.pc_audio_name,
    )
    if cfg.audio.acknowledge == "spoken":
        acknowledgements.refresh()
        if cfg.audio.speech_process:
            from jarvis_host.speechproc import remote  # ruff: ignore[import-outside-top-level] - as above

            remote.shared(cfg, "voice").keep(ready=acknowledgements.retry)
    return acknowledgements


def _serve_controls(handler: control.Controls, audit: AuditLog) -> control.ControlServer:
    """Start the control socket; a run without one still listens, so a failure is only logged."""
    controls = control.ControlServer(handler, audit=audit, songs=handler.play_song)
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


def _pc_audio(cfg: config.Config) -> AppAudio:
    """Return what the voice service hears PC audio from, following PipeWire's graph.

    Stopping it stops the graph's follower too.
    """
    from jarvis_host.audio import AppAudio, GraphWatch  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime

    if not cfg.audio.pc_audio_apps:
        return AppAudio([])  # all PC output: no stream to look for
    graph = GraphWatch()
    graph.start()
    return AppAudio(cfg.audio.pc_audio_apps, graph=graph)


class _PcInput:
    """Starts and stops the PC listener independently of the running voice loop."""

    def __init__(
        self, cfg: config.Config, loop: VoiceLoop, listening: Listening, stopping: threading.Event
    ) -> None:
        super().__init__()
        self._cfg = cfg
        self._loop = loop
        self._hearing = listening.hearing
        self._stopping = stopping
        self._lock = threading.Lock()
        self._release: Callable[[], None] | None = None

    def start(self) -> None:
        """Attach the PC listener when enabled at startup."""
        if self._cfg.audio.listen_to_pc:
            with self._lock:
                self._open()

    def reload(self) -> bool:
        """Apply the saved switch. The already running input is kept when it still matches."""
        with self._lock:
            enabled = config.load().audio.listen_to_pc
            if enabled == (self._release is not None):
                return False
            if enabled:
                self._open()
            else:
                self._close()
            return True

    def close(self) -> None:
        """Detach the PC listener and wake its watcher if it was waiting for one."""
        with self._lock:
            self._close()

    def _close(self) -> None:
        self._loop.set_pc_listener(None)
        release, self._release = self._release, None
        if release is not None:
            release()

    def _open(self) -> None:
        """Make and attach the input. The caller holds the lock.

        Raises:
            RuntimeError: The voice service is shutting down.
        """
        from jarvis_host.audio import FallbackWake, Vad  # ruff: ignore[import-outside-top-level] - only the voice service loads ONNX Runtime
        from jarvis_host.voice import PcListener  # ruff: ignore[import-outside-top-level] - as above

        if self._stopping.is_set():
            msg = "the voice service is stopping"
            raise RuntimeError(msg)
        vad = Vad(self._cfg.data_dir / VAD_MODEL)
        wake = wake_word(self._cfg)
        try:
            audio = _pc_audio(self._cfg)
        except BaseException:
            if isinstance(wake, FallbackWake):
                wake.close()
            raise

        def release() -> None:
            try:
                audio.stop()
            finally:
                if isinstance(wake, FallbackWake):
                    wake.close()

        self._release = release
        self._loop.set_pc_listener(PcListener(audio, wake, vad, self._hearing))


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
    setup_logging("run")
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
    began = time.perf_counter()
    stratalog.move_when_full()
    log_start()
    try:
        return _run_voice_service()
    finally:
        event(log, "program.stopped", "The voice service stopped", duration_ms=ms_since(began))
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


def _run_voice_service() -> int:  # ruff: ignore[too-many-locals,too-many-statements] - the voice service's parts, wired together here
    start = _StartClock()
    from jarvis_host.audio import (  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need
        MIC_STALL_S,
        FileWarmer,
        Microphone,
        PausableMic,
        Vad,
        VoxtypeWatch,
        audio_playing_elsewhere,
        in_memory,
        screen_locked,
    )
    from jarvis_host.audio.speechserver import speech_server  # ruff: ignore[import-outside-top-level] - as above
    from jarvis_host.voice import VoiceLoop  # ruff: ignore[import-outside-top-level] - imports jarvis_host.audio, which loads numpy and ONNX Runtime

    start.phase("imports")
    cfg = _load_for_run()
    start.phase("config")
    # The hint is the agent's, built after the transcribers that `pc_audio_listen` needs; it is
    # first asked for once a request is heard.
    request, answer = transcribers(cfg, lambda: jarvis.hint())  # ruff: ignore[unnecessary-lambda] - `jarvis` is built below
    mic = PausableMic(Microphone(cfg.audio.source, stall_s=MIC_STALL_S))
    pc_mute = mutes.restore(mic, hears_pc=cfg.audio.listen_to_pc)  # the owner's, kept
    listening = _pc_listening(
        cfg, answer, paused=lambda: mic.paused, muted=lambda: not pc_mute.heard_since(None)
    )
    recording = OutputRecorder(
        paths.recordings_dir(),
        on_saved=lambda path: jarvis.audit.record(
            "recording_saved", speaker="jarvis", filename=path.name
        ),
    )
    voice_control = voices.VoiceControl(
        cfg.audio.voice,
        lambda chosen: switch_voice(speaker, cfg, chosen),
        cfg.audio.rvc,
        respeed=lambda speed: set_speech_speed(speaker, cfg, speed),
        bluetts=cfg.audio.bluetts,
        pockettts=cfg.audio.pockettts,
    )
    try:
        jarvis = build(
            cfg,
            via=VOICE_VIA,
            units=StrataUnits(),
            listening=listening,
            pc_enabled=lambda: pc_mute.enabled,
            recording=recording,
            voice_control=voice_control,
        )
    except SetupError as exc:
        print(f"jarvis: {exc}", file=sys.stderr)
        return 2
    start.phase("agent")
    speaker = _speaker(cfg, recording)
    start.phase("speaker")
    stop_requested, refresh_stop = threading.Event(), threading.Event()

    def stop(_signum: int, _frame: object) -> None:
        # A signal handler interrupts whatever the main thread holds (the speaker's lock, say),
        # so it only raises the flag; the stopper thread does the stopping.
        stop_requested.set()

    stop_pc: Callable[[], object] = _never

    def stopper() -> None:
        stop_requested.wait()
        refresh_stop.set()
        speaker.stop()
        mic.stop()
        stop_pc()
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
    read_ahead = FileWarmer(model_file).start  # from the disk while the request is still being said
    server = speech_server(cfg.audio.speech_server)
    ready_speech = read_ahead if server is None else functools.partial(server.wake, read_ahead)
    mic.start()
    pinned = _pin_speech_model(cfg.audio, model_file)  # held for as long as the service runs
    start.phase("audio")
    wake = wake_word(cfg)
    start.phase("wake")

    def after_sleep() -> None:
        handler.after_sleep()  # made below, once the loop it controls exists

    def prewarm() -> None:
        ready_speech()
        handler.prewarm()  # made below, as above

    voxtype = VoxtypeWatch()  # started with the loop, so nothing before can leave it running
    jobs = JobStore(paths.schedule_file())
    notices = _Notices()
    download.SHARED.speak_with(notices.put)  # a download's end is said like the service's notices
    sweep()  # song files a chat left behind when it died mid-handover
    # songs a chat window hands over (`control`'s `play_song`)
    songs = SongQueue(audit=jarvis.audit)
    clips = _wake_clips(cfg.audio, jarvis.audit)
    library = _voice_library(cfg.audio)
    loop = VoiceLoop(
        jarvis.agent,
        mic,
        wake,
        Vad(cfg.data_dir / VAD_MODEL),
        speaker,
        cfg.audio,
        request,
        prewarm=prewarm,
        prime=lambda: handler.prime_conversation(),  # ruff: ignore[unnecessary-lambda] - `handler` is built below
        speech_model_cached=lambda: None if model_file is None else in_memory(model_file),
        live_pc=True,
        dictating=voxtype.dictating,
        meeting=voxtype.meeting,
        media_playing=audio_playing_elsewhere,
        audit=jarvis.audit,
        paused=lambda: mic.paused,
        until_resumed=mic.wait_resumed,
        mic_muted=lambda: mic.muted,
        pc_mute=pc_mute,
        reopen=mic.recover,
        locked=_never if cfg.audio.listen_when_locked else screen_locked,
        after_sleep=after_sleep,
        due=jobs.take_due,
        ran=jobs.note,
        begin=jobs.begin,
        schedule_ready=jobs.may_be_due,
        watching=jarvis.watch,
        notices=notices.take,
        clips=clips,
        songs=songs,
        acknowledgements=_acknowledgements(cfg, speaker),
        library=library,
    )
    start.phase("loop")
    pc_input = _PcInput(cfg, loop, listening, stop_requested)
    stop_pc = pc_input.close

    def reload_speech() -> None:
        voice_control.reload(
            lambda active: _reload_speech(speaker, cfg, active, stop_requested.is_set)
        )

    handler = control.Controls(
        loop,
        mic,
        jarvis.model,
        jarvis.audit,
        prime=jarvis.agent.prime,
        prime_if_changed=jarvis.agent.prime_if_changed,
        prime_conversation=jarvis.agent.prime_conversation,
        remote_status=_remote_status(cfg, jarvis.model),
        songs=songs,
        mutes=mutes.Mutes(mic, pc_mute),
        reload_pc_audio=pc_input.reload,
        reload_speech=reload_speech,
    )
    _start_model_worker(
        jarvis.switcher,
        loop,
        refresh_stop,
        handler.warm_at_start,
        notices,
        local=cfg.strata.mode == "local",
    )
    ready_speech()
    jarvis.audit.record("service_started", **started_fields(cfg))

    def ready() -> None:
        start.phase("listening")
        jarvis.audit.record("service_ready", **start.seconds())

    try:
        pc_input.start()
        return _run_until_stopped(
            loop,
            stop_requested,
            _serve_controls(handler, jarvis.audit),
            voxtype,
            [wake],
            recording=recording,
            ready=ready,
        )
    finally:
        stop_requested.set()
        stopping.join()
        pc_input.close()
        _let_go(pinned)
        _close_kept(clips, library)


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


def _start_model_worker(  # ruff: ignore[too-many-parameters] - the voice service's parts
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


def _back_when_idle(  # ruff: ignore[too-many-parameters] - the voice service's parts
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
            return None  # no unit (a remote client, or before `jarvisctl setup`): nothing to keep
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


def _run_until_stopped(  # ruff: ignore[too-many-parameters] - the live voice service's resources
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
    from jarvis_host.audio import FallbackWake  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need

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


def _wake_clips(audio: config.AudioConfig, audit: AuditLog) -> WakeClips | None:
    """Return what keeps the microphone's wakes (`audio.keep_wake_clips`); None when off."""
    if not audio.keep_wake_clips:
        return None
    from jarvis_host.wakeclips import WakeClips  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need

    log.info("keeping the audio of each microphone wake (audio.keep_wake_clips)")
    return WakeClips(paths.wake_clips_dir(), audit=audit)


def _voice_library(audio: config.AudioConfig) -> VoiceLibrary | None:
    """Return what keeps every request (`audio.keep_request_audio`, ADR 0044); None when off."""
    if not audio.keep_request_audio:
        return None
    from jarvis_host.voicelibrary import GIB, VoiceLibrary  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need

    log.info("keeping the audio of every request (audio.keep_request_audio)")
    return VoiceLibrary(paths.voice_library_dir(), round(audio.request_audio_max_gb * GIB))


def _close_kept(*keepers: WakeClips | VoiceLibrary | None) -> None:
    """Write the wake clips and the requests still held, for those that are kept."""
    for keeper in keepers:
        if keeper is not None:
            keeper.close()


def _let_go(pinned: PinOnThread | None) -> None:
    """Let the speech model's file go from memory, when it was held."""
    if pinned is not None:
        pinned.release()


def _pin_speech_model(audio: config.AudioConfig, model_file: Path | None) -> PinOnThread | None:
    """Start holding the speech model's file in memory (`audio.transcribe_pin`); None when not."""
    from jarvis_host.audio import PinOnThread  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need

    if not audio.transcribe_pin:
        return None
    if model_file is None:
        log.warning("audio.transcribe_pin: Jarvis cannot tell which file this speech model is")
        return None
    pinner = PinOnThread(model_file)
    pinner.start()
    return pinner
