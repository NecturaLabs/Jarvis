"""Puts the voice service together from the config.

Its parts are the model's client, the audit log, what has a program answer the requests, and the
tools that only this service can do for that program.

The program (`jarvis-tools`, `voiceagent`) works out a whole request: the model's calls, the gate,
the other tools and the conversation. Nothing here answers in its place.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from jarvis import __version__, offers, paths
from jarvis.audit import AuditLog
from jarvis.contract import TEXTS
from jarvis.operations import Operation, Registry
from jarvis.policy import OpClass
from jarvis_host import modes as mode_state
from jarvis_host import privacy, services, toolprogram, voiceagent
from jarvis_host.media import download
from jarvis_host.modelclient import SetupError, chosen_model
from jarvis_host.pc import hearing
from jarvis_host.pc.hearing import AUDIO_AUTHORITY, HearingOps, Listening, PcAudioAuthority
from jarvis_host.pc.processes import process_ops
from jarvis_host.pc.watch import ScreenWatch
from jarvis_host.pc.windows import window_ops
from jarvis_host.services import reads_pictures
from jarvis_host.sing.engines import sing_ops
from jarvis_host.spotify.rustspotify import spotify_ops
from jarvis_host.switching import Switcher

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from jarvis.config import Config
    from jarvis.model import StrataModel
    from jarvis_host.recording import OutputRecorder
    from jarvis_host.spotify.ops import SpotifyOps
    from jarvis_host.voiceagent import VoiceAgent
    from jarvis_host.voices import VoiceControl

MAX_HINT_NAME_CHARS = 100
MAX_HINT_CHARS = 800
MIN_ECHO_WORDS = 4


def _fits_hint(name: str) -> bool:
    """Return whether a library name may go into the hint (it reaches the transcriber's argv)."""
    if not name.strip() or len(name) > MAX_HINT_NAME_CHARS or not name.isprintable():
        return False
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def speech_hint(config: Config, artist_names: list[str]) -> str:
    """Return words speech-to-text should expect.

    The assistant's name and the owner's artist names, taken from the config and the owner's
    library, so the hint follows what is played. Tool names are not in it: nobody says "list dir",
    and a hint of such words primes the transcriber toward them. Library names are someone
    else's text: only short printable ones are used, up to a length cap.
    """
    head = f"{config.persona.name}."
    names: list[str] = []
    room = MAX_HINT_CHARS - len(head) - 1
    for name in filter(_fits_hint, artist_names[: config.audio.hint_names]):
        cost = len(name) + (2 if names else 0)
        if cost > room:
            break
        names.append(name)
        room -= cost
    return f"{head} {', '.join(names)}." if names else head


def _words(text: str) -> list[str]:
    return "".join(ch if ch.isalnum() else " " for ch in text.lower()).split()


def echoes_hint(transcript: str, hint: str) -> bool:
    """Return whether a transcript is only a run of the hint's own words.

    On silence or noise, a transcriber primed with a hint can return the hint itself; that is
    not a request.
    """
    heard = _words(transcript)
    if len(heard) < MIN_ECHO_WORDS:
        return False
    primed = _words(hint)
    return any(primed[i : i + len(heard)] == heard for i in range(len(primed) - len(heard) + 1))


def pc_audio_heard(config: Config) -> str:
    """Say whose audio PC audio is, as `audio.pc_audio_apps` sets it ("what discord plays")."""
    apps = list(config.audio.pc_audio_app_names)
    if not apps:
        return TEXTS["pc_audio"]["heard_all"]
    if len(apps) == 1:
        return TEXTS["pc_audio"]["heard_one"].format(apps=apps[0])
    return TEXTS["pc_audio"]["heard_some"].format(apps=", ".join(apps[:-1]) + " and " + apps[-1])


def switched_off(config: Config) -> set[str]:
    """Return the operations `boundaries.classes` sets to `deny`: they are not even offered."""
    return {name for name, cls in config.boundaries.classes.items() if cls == OpClass.DENY.value}


def unknown_overrides(config: Config) -> list[str]:
    """Return the names in `boundaries.classes` that no tool of any front end has."""
    known = set(offers.CLASSES)
    for channel in ("voice", "chat"):
        known.update(offers.offer(None, channel).places)
    return sorted(set(config.boundaries.classes) - known)


def _check_overrides(config: Config) -> None:
    if unknown := unknown_overrides(config):
        raise SetupError(services.said("classes_unknown", names=", ".join(unknown)))
    if core := sorted(switched_off(config) & offers.ALWAYS):
        raise SetupError(services.said("classes_needed", names=", ".join(core)))


def spotify(config: Config) -> SpotifyOps | None:
    """Return what knows the user's artists, for the speech hint. None: no Spotify is set up."""
    if not config.spotify.client_id:
        return None
    return spotify_ops(
        config.spotify.client_id, paths.spotify_token_file(), config.spotify, config.tools
    )


def hint_of(config: Config, ops: SpotifyOps | None) -> Callable[[], str]:
    """Return what gives the speech hint, with the artists that `ops` knows by then."""
    return lambda: speech_hint(config, [] if ops is None else ops.artist_names())


@dataclass(frozen=True, slots=True)
class Parts:
    """What the service's own tools work on."""

    listening: Listening
    pc_enabled: Callable[[], bool]  # whether PC audio is listened to now
    recording: OutputRecorder
    voice_control: VoiceControl


@dataclass(frozen=True, slots=True)
class Jarvis:
    """The voice service's parts. `agent` answers the requests, and `switcher` changes the mode."""

    agent: VoiceAgent
    model: StrataModel
    audit: AuditLog
    ops: SpotifyOps | None
    hint: Callable[[], str]
    switcher: Switcher | None
    watch: ScreenWatch


def service_tools(
    config: Config, parts: Parts, authority: PcAudioAuthority | None, watch: ScreenWatch
) -> Registry:
    """Return what only the voice service can do (`host-rs/agent/src/groups/service.rs`)."""
    voice = parts.voice_control.setting

    def room() -> int:
        return mode_state.effective(config, mode_state.current()).agent.tool_text_chars

    heard = HearingOps(parts.listening, heard=pc_audio_heard(config), max_chars=room)
    tools: list[Operation] = [
        *heard.operations(),
        *([] if authority is None else [authority.operation()]),
        parts.recording.operation(),
        parts.voice_control.operation(),
        *watch.operations(),
        *sing_ops(config, "voice", lambda: True, voice).operations(),
    ]
    off = switched_off(config)
    registry = Registry([tool for tool in tools if tool.name not in off])
    return hearing.gate_pc_tools(registry, parts.pc_enabled)


def build(config: Config, parts: Parts, model_off: Callable[[], bool] | None = None) -> Jarvis:
    """Put the voice service together from the config.

    `model_off` says whether the model server was turned off, so that a request can say so.

    Raises:
        SetupError: the model server's key is missing, or `boundaries.classes` names a tool that
            there is not, or turns one off that is always needed.
    """
    from jarvis_host.activity import VOICE_VIA  # ruff: ignore[import-outside-top-level] - a plain tool import loads no activity module

    if config.strata.mode == "backend":
        raise SetupError(services.said("serves_only"))
    config, model = chosen_model(config, model_off)
    privacy.expire_kept(config.privacy)
    _check_overrides(config)
    audit = AuditLog(paths.audit_file(), tags={"via": VOICE_VIA}, privacy=config.privacy)
    watch = ScreenWatch(window_ops(config.tools), process_ops(config.tools), audit=audit)
    authority = (
        None
        if AUDIO_AUTHORITY in switched_off(config)
        else PcAudioAuthority(config.audio, paths.audio_authority_file(), audit)
    )
    tools = service_tools(config, parts, authority, watch)
    agent = _agent(config, audit, parts, authority, tools)
    watch.attach(agent)
    ops = spotify(config)
    switches = paths.profile() != paths.SANDBOX
    return Jarvis(
        agent,
        model,
        audit,
        ops,
        hint_of(config, ops),
        Switcher(config, audit, busy=lambda: False) if switches else None,
        watch,
    )


def _agent(
    config: Config,
    audit: AuditLog,
    parts: Parts,
    authority: PcAudioAuthority | None,
    tools: Registry,
) -> VoiceAgent:
    """Return what has `jarvis-tools` answer the requests that the voice service hears."""
    about = {
        "python": sys.executable,
        "version": __version__,
        "sandbox": paths.profile() == paths.SANDBOX,
        "voice": {
            "authority": authority is not None,
            "recalls_s": int(parts.listening.hearing.recall_s),
            "records": True,
            "speaks": True,
            "watches": True,
        },
    }

    def live() -> Mapping[str, Any]:
        return {"voice": parts.voice_control.setting(), "hears_pc": parts.pc_enabled()}

    def sees() -> bool:
        return reads_pictures(mode_state.effective(config, mode_state.current()))

    service = voiceagent.Service(
        about,
        lambda: tools,
        hearing.audio_permission(authority, parts.pc_enabled),
        live,
        sees,
        download.downloads(config.tools).tell,
    )
    return voiceagent.VoiceAgent(toolprogram.chosen(config.tools), audit, service)
