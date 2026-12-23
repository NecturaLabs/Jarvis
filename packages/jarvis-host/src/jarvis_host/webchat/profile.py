"""Web profile preferences and a private Spotify authorization for each account."""

import hashlib
import hmac
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from jarvis import config, contract
from jarvis.config_tools import ToolsConfig
from jarvis_host import voices
from jarvis_host.personaprompt import web_personality
from jarvis_host.spotify.auth import TokenStore, authorize_callback, make_pkce
from jarvis_host.spotify.errors import say
from jarvis_host.spotify.rustspotify import save_callback
from jarvis_host.webchat.auth import MAX_OAUTH_CODE, TOKEN, AuthError
from jarvis_host.webchat.profilefiles import checked, held

NOT_DISCONNECTED = say("account", "not_disconnected")
_VOICES: Final[dict[str, str]] = contract.VOICES["said"]  # `host-rs/web` has them too
MAX_NAME = config.MAX_PERSONA_NAME
MAX_PERSONALITY = config.MAX_PERSONALITY

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from jarvis.config import BlueTtsConfig, PocketTtsConfig
    from jarvis_host.webchat.auth import AuthStore
    from jarvis_host.webchat.usage import UsageStore


def settings_path(root: Path) -> Path:
    """Find a web profile's own Jarvis settings."""
    return root / "config" / "jarvis" / "config.toml"


def spotify_path(root: Path) -> Path:
    """Find a web profile's Spotify grant, below its isolated state root, in no linked folder.

    Python and the program that uses the grant (`rustspotify`) follow no link at the file.
    """
    return checked(root, root / "state" / "jarvis") / "spotify-token.json"


def settings(root: Path) -> config.Config:
    """Return a web profile's own settings, the defaults when it has none.

    An `OSError` means that the file, or a folder on the way, is a link or cannot be read.
    """
    file = settings_path(root)
    try:
        with held(root, file.parent, make=False) as folder:
            return config.load(folder / file.name, links=False)
    except FileNotFoundError:
        return config.Config()


def preferences(
    root: Path,
    *,
    bluetts: BlueTtsConfig | None = None,
    pockettts: PocketTtsConfig | None = None,
) -> dict[str, object]:
    """Return just the visible profile settings and catalogue."""
    cfg = settings(root)
    defaults = config.Config()
    return {
        "defaults": {
            "personality": web_personality(defaults.persona),
            "voice": defaults.audio.voice,
            "fallback_voice": defaults.audio.fallback_voice,
        },
        "name": cfg.persona.name,
        "personality": web_personality(cfg.persona),
        "voice": cfg.audio.voice,
        "fallback_voice": cfg.audio.fallback_voice,
        "voices": [
            _voice_choice(voice) for voice in voices.catalogue(bluetts=bluetts, pockettts=pockettts)
        ],
    }


def _voice_choice(voice: voices.Voice) -> dict[str, str]:
    """Return a voice as the settings list shows it: its name, engine, group and timbre."""
    about = voice.about.strip().rstrip(".")
    engine = voice.prefix.rstrip(":") or "custom"
    languages = "bluetts_languages" if voice.prefix == voices.BLUETTS else "languages"
    return {
        "id": voice.setting,
        "name": voice.name,
        "engine": engine,
        "gender": voice.gender,
        "accent": voice.accent,
        "languages": _VOICES[languages],
        "group": f"{voice.accent} {voice.gender}" if voice.accent else _VOICES["own_group"],
        "about": f"{about[:1].upper()}{about[1:]}." if about else "",
        "grade": voice.grade,
    }


def change(
    root: Path,
    body: dict[str, object],
    *,
    bluetts: BlueTtsConfig | None = None,
    pockettts: PocketTtsConfig | None = None,
) -> None:
    """Save only personality, primary voice and fallback voice without touching other settings.

    Raises:
        ValueError: a requested preference is invalid.
    """
    saved = settings(root)
    known = {item.setting for item in voices.catalogue(bluetts=bluetts, pockettts=pockettts)}
    personality = body.get("personality", saved.persona.personality)
    voice = body.get("voice", saved.audio.voice)
    fallback_voice = body.get("fallback_voice", saved.audio.fallback_voice)
    if not isinstance(personality, str) or len(personality) > MAX_PERSONALITY:
        msg = "Invalid personality."
        raise ValueError(msg)
    if not isinstance(voice, str) or voice not in known:
        msg = "Invalid voice."
        raise ValueError(msg)
    if not isinstance(fallback_voice, str) or (fallback_voice and fallback_voice not in known):
        msg = "Invalid fallback voice."
        raise ValueError(msg)
    persona = config.PersonaConfig.model_validate(
        {
            **saved.persona.model_dump(),
            "personality": personality.strip(),
        }
    )
    audio = saved.audio.model_copy(update={"voice": voice, "fallback_voice": fallback_voice})
    changed = saved.model_copy(update={"persona": persona, "audio": audio})
    file = settings_path(root)
    with held(root, file.parent) as folder:
        config.save(changed, folder / file.name, base=saved, links=False)


@dataclass(frozen=True, slots=True)
class SpotifyLink:
    """Bind an OAuth exchange to the same authenticated browser session and profile."""

    client_id: str
    store: AuthStore
    tools: ToolsConfig = field(default_factory=ToolsConfig)  # who reaches Spotify with these logins
    stand_in: str = ""  # the address of a test's Spotify on loopback, for the Rust program
    # Until when (`time.monotonic`) Spotify takes no request of a profile, and if its quota is why.
    _limits: dict[Path, tuple[float, bool]] = field(default_factory=dict)
    # How often each profile was disconnected. A sign-in from before the last time saves nothing.
    _ended: dict[Path, int] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def held(self, root: Path) -> tuple[float, bool] | None:
        """Return how many seconds Spotify takes no request of a profile, and if a quota is why."""
        until, quota = self._limits.get(root, (0.0, False))
        left = until - time.monotonic()
        return (left, quota) if left > 0 else None

    def hold(self, root: Path, seconds: float, *, quota: bool) -> None:
        """Let no request of a profile out for `seconds`, or for longer if that holds already."""
        until = time.monotonic() + seconds
        with self._lock:
            if until > self._limits.get(root, (0.0, False))[0]:
                self._limits[root] = (until, quota)

    def begin(self, root: Path, callback: str, session: str) -> tuple[str, str]:
        """Build the Spotify consent URL for this profile."""
        state = secrets.token_urlsafe(32)
        verifier, challenge = make_pkce()
        key = hashlib.sha256(f"{session}:{root}".encode()).hexdigest()
        self.store.begin(state, f"{key}:{verifier}")
        return authorize_callback(self.client_id, callback, challenge, state), state

    def finish(  # ruff: ignore[too-many-parameters] - bind a verified callback to the profile
        self,
        root: Path,
        callback: str,
        session: str,
        *,
        browser: str,
        state: str,
        code: str,
        may_link: Callable[[str], bool],
    ) -> None:
        """Consume the callback once and save its access grant only to this profile (`save`).

        Raises:
            AuthError: the callback is invalid or belongs to another session.
        """
        if (
            not code
            or len(code) > MAX_OAUTH_CODE
            or not TOKEN.fullmatch(state)
            or not hmac.compare_digest(state, browser)
        ):
            raise AuthError
        packed = self.store.take(state)
        if not packed:
            raise AuthError
        key, _, verifier = packed.partition(":")
        if not verifier or not hmac.compare_digest(
            key, hashlib.sha256(f"{session}:{root}".encode()).hexdigest()
        ):
            raise AuthError
        self.save(root, callback, code, verifier, may_link)

    def save(
        self, root: Path, callback: str, code: str, verifier: str, may_link: Callable[[str], bool]
    ) -> None:
        """Trade the code of a verified callback for a login of this profile.

        `may_link` says whether an account may have one. It is asked before anything is done, and
        again right before the login is saved. After a `disconnect` meanwhile nothing is saved.

        Raises:
            AuthError: the account may not have a login.
        """
        ended = self._ended.get(root, 0)
        if not may_link(root.name):
            raise AuthError
        save_callback(
            self.tools,
            self.client_id,
            spotify_path(root),
            callback=callback,
            code=code,
            verifier=verifier,
            may_save=lambda: self._ended.get(root, 0) == ended and may_link(root.name),
        )

    def may_link(self, usage: UsageStore, profile: str) -> bool:
        """Whether an account may get a login: it may use Jarvis, and is not paused."""
        may_enter = self.store.approved(profile) or self.store.is_owner(profile)
        return may_enter and not usage.paused(profile)

    def linked(self, root: Path) -> bool:
        """Say whether the profile has a grant without reading anyone else's token."""
        try:
            return TokenStore(self.client_id, spotify_path(root)).has_login()
        except OSError:  # a link is no login of this profile's
            return False

    def disconnect(self, root: Path) -> None:
        """Erase only this profile's stored Spotify grant, also one that is being saved."""
        with self._lock:
            self._ended[root] = self._ended.get(root, 0) + 1
        TokenStore(self.client_id, spotify_path(root)).forget()
