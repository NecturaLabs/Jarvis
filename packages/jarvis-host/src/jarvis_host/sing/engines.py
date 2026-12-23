"""Which singer sings: made from the config on the first song (`singer_for`), and who has it."""

import logging
import os
import shlex
from typing import TYPE_CHECKING, Any, Final

from jarvis import contract
from jarvis.operations import OperationError
from jarvis_host.sing import handover
from jarvis_host.sing.ops import PLAYS_FROM_CHAT, SingOps
from jarvis_host.voices import with_voice

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from jarvis.config import Config
    from jarvis_host.sing.ops import Singer
    from jarvis_host.sing.psola import PsolaSinger
    from jarvis_host.speechproc.base import Lane

log = logging.getLogger(__name__)

KOKORO_PREFIX = "kokoro:"
_KNOWS: Final[dict[str, Any]] = contract.doctor()
_SAID: Final[dict[str, str]] = _KNOWS["said"]
DEFAULT_KOKORO_VOICE: Final[str] = _KNOWS["singing_voice"]


def kokoro_voice(cfg: Config) -> str:
    """Return the Kokoro voice that sings: the speaking one if it is Kokoro's, else the default."""
    voice = cfg.audio.synth_voice  # an RVC voice sings with its base voice
    return (
        voice.removeprefix(KOKORO_PREFIX)
        if voice.startswith(KOKORO_PREFIX)
        else DEFAULT_KOKORO_VOICE
    )


def speech_singer(cfg: Config, lane: Lane = "tool") -> PsolaSinger:
    """Return the singer that uses the Kokoro voice (`jarvis_host.sing.psola`).

    The speech process speaks its words when it is used, for `lane`.

    Raises:
        OperationError: the Kokoro files are not installed.
    """
    from jarvis_host.audio import voice_files  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, only when Jarvis first sings
    from jarvis_host.kokoro import Kokoro
    from jarvis_host.sing.psola import PsolaSinger  # ruff: ignore[import-outside-top-level] - loads Praat, as above

    model, voices = voice_files(cfg.data_dir, KOKORO_PREFIX + kokoro_voice(cfg))
    if not model.is_file() or not voices.is_file():
        msg = f"I can't sing: the Kokoro voice is not installed ({model.parent})."
        raise OperationError(msg)
    if cfg.audio.speech_process:
        from jarvis_host.speechproc.remote import RemoteKokoro, shared  # ruff: ignore[import-outside-top-level] - as above

        return PsolaSinger(RemoteKokoro(shared(cfg, lane), KOKORO_PREFIX + kokoro_voice(cfg)))
    try:
        voice = Kokoro(model, voices, kokoro_voice(cfg), phoneme_map=cfg.audio.kokoro_phoneme_map)
    except ValueError as exc:
        msg = f"I can't sing: {exc}."
        raise OperationError(msg) from exc
    return PsolaSinger(voice)


def singer_for(cfg: Config, *, voice: Callable[[], str] | None = None) -> Callable[[], Singer]:
    """Return what makes the configured singer (`[sing] engine`), called on the first song.

    "soulx" with its files missing sings with the speaking voice, and says so in the log.
    """

    def make() -> Singer:
        from jarvis_host.sing import soulx  # ruff: ignore[import-outside-top-level] - only when Jarvis first sings

        speech = (
            speech_singer(cfg)
            if voice is None
            else speech_singer(with_voice(cfg, voice()), "voice")
        )
        found = soulx.files(cfg.data_dir)
        if cfg.sing.engine == "speech":
            return speech
        if not found.installed:
            if cfg.sing.engine == "soulx":
                log.warning(
                    "SoulX-Singer is not installed (%s); singing with the speaking voice",
                    found.model.parent,
                )
            return speech
        return soulx.SoulxSinger(found, speech, device=cfg.sing.device)

    return make


def sing_ops(
    cfg: Config,
    channel: str,
    voice_running: Callable[[], bool],
    voice: Callable[[], str] | None = None,
) -> SingOps:
    """Return the `sing` operation of a channel: the voice sings itself, the chat hands it over.

    The chat has the tool only while the voice service runs (`voice_running`, asked at most once
    in a few seconds): that service plays what the chat renders, so one process plays all the
    audio and the wake word, `jarvisctl hush` and a pause stop the song (ADR 0018). `voice` is
    the speaking voice the voice's own singer follows.
    """
    if channel == "voice":
        return SingOps(singer_for(cfg, voice=voice), voice=voice)
    return SingOps(singer_for(cfg), offered=handover.cached(voice_running), plays=PLAYS_FROM_CHAT)


def doctor_checks(cfg: Config) -> tuple[list[tuple[bool, str, str]], list[str]]:
    """Return `jarvisctl doctor`'s checks of the singer that is set up, and its notes.

    Nothing is checked while `sing` is switched off (`deny`).
    """
    from jarvis_host.audio import voice_files  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need

    if cfg.boundaries.classes.get("sing") == "deny":
        return [], [_SAID["sing_off"]]
    from jarvis_host.sing import soulx  # ruff: ignore[import-outside-top-level] - as above

    model, voices = voice_files(cfg.data_dir, KOKORO_PREFIX + kokoro_voice(cfg))
    fix = _SAID["sing_fix"]
    voice = _SAID["sing_voice"].format(voice=kokoro_voice(cfg))
    checks = [
        (model.is_file() and voices.is_file(), voice, fix),
    ]
    found = soulx.files(cfg.data_dir)
    notes: list[str] = []
    if cfg.sing.engine == "soulx":
        checks += [
            (f.is_file(), _SAID["file"].format(path=f), fix) for f in (found.binary, found.model)
        ]
    if cfg.sing.engine != "speech" and found.binary.is_file():
        problem = soulx.runner_problem(found.binary.parent)
        checks += [
            (
                os.access(found.binary, os.X_OK),
                _SAID["sing_executable"].format(path=found.binary),
                _SAID["sing_executable_fix"].format(path=shlex.quote(str(found.binary))),
            ),
            (
                problem is None,
                _SAID["sing_runner"].format(
                    folder=found.binary.parent, why="" if problem is None else f" ({problem})"
                ),
                _SAID["sing_runner_fix"],
            ),
        ]
    elif cfg.sing.engine == "auto" and not found.installed:
        notes.append(_SAID["sing_speaks"].format(folder=found.model.parent))
    return checks, notes


def singer_files(cfg: Config) -> list[tuple[str, Path]]:
    """Return the (role, file) pairs of the singer `jarvisctl doctor` hashes against its releases.

    The Kokoro files are listed only when the speaking voice is not Kokoro's (it lists them then).
    """
    from jarvis_host.audio import voice_files  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need
    from jarvis_host.sing import soulx  # ruff: ignore[import-outside-top-level] - as above

    if cfg.boundaries.classes.get("sing") == "deny":
        return []
    out: list[tuple[str, Path]] = []
    if not cfg.audio.synth_voice.startswith(KOKORO_PREFIX):
        model, voices = voice_files(cfg.data_dir, KOKORO_PREFIX + kokoro_voice(cfg))
        out += [("kokoro-model", model), ("kokoro-voices", voices)]
    if cfg.sing.engine != "speech":
        found = soulx.files(cfg.data_dir)
        out += [("soulx-binary", found.binary), ("soulx-model", found.model)]
    return out
