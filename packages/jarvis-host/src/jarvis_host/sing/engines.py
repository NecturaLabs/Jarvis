"""Which singer sings: made from the config on the first song (`singer_for`), and who has it."""

import logging
from typing import TYPE_CHECKING, Any, Final

from jarvis import contract
from jarvis.operations import OperationError
from jarvis_host.sing import handover
from jarvis_host.sing.ops import PLAYS_FROM_CHAT, SingOps
from jarvis_host.voices import with_voice

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.config import Config
    from jarvis_host.sing.ops import Singer
    from jarvis_host.sing.psola import PsolaSinger
    from jarvis_host.speechproc.base import Lane

log = logging.getLogger(__name__)

KOKORO_PREFIX = "kokoro:"
_KNOWS: Final[dict[str, Any]] = contract.doctor()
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

    The speech process speaks its words, for `lane`.

    Raises:
        OperationError: the Kokoro files are not installed.
    """
    from jarvis_host.audio import voice_files  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, only when Jarvis first sings
    from jarvis_host.sing.psola import PsolaSinger  # ruff: ignore[import-outside-top-level] - loads Praat, as above
    from jarvis_host.speechproc.remote import RemoteKokoro, shared  # ruff: ignore[import-outside-top-level] - as above

    model, voices = voice_files(cfg.data_dir, KOKORO_PREFIX + kokoro_voice(cfg))
    if not model.is_file() or not voices.is_file():
        msg = f"I can't sing: the Kokoro voice is not installed ({model.parent})."
        raise OperationError(msg)
    return PsolaSinger(RemoteKokoro(shared(cfg, lane), KOKORO_PREFIX + kokoro_voice(cfg)))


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
