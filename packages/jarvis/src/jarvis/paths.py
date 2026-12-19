r"""Where Jarvis keeps its config, state, cache, and downloaded files (OS-native paths).

User CLI (`jarvis`):
- Linux: `$XDG_CONFIG_HOME/jarvis`, `$XDG_STATE_HOME/jarvis`, `$XDG_CACHE_HOME/jarvis`
- macOS: `~/Library/Application Support/jarvis`, `~/Library/Caches/jarvis` (honoring `$XDG_*` if
set)
- Windows: `%APPDATA%\\jarvis`, `%LOCALAPPDATA%\\jarvis`, `%LOCALAPPDATA%\\jarvis\\Cache`
(honoring `$XDG_*`)

Owner host (`jarvisctl`): calls `select_app("jarvis-host")` so host config/state/cache live under
`jarvis-host/` independently of the user CLI.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

USER_APP = "jarvis"
HOST_APP = "jarvis-host"
APPS = (USER_APP, HOST_APP)
_app = [USER_APP]


def app_name() -> str:
    """Return the active storage namespace (`jarvis` or `jarvis-host`)."""
    return _app[0]


def select_app(name: str) -> None:
    """Select the active storage namespace for this process (`jarvis` or `jarvis-host`).

    Raises:
        ValueError: `name` is not a known namespace.
    """
    if name not in APPS:
        msg = f"{name!r} is not a Jarvis app namespace ({', '.join(APPS)})"
        raise ValueError(msg)
    _app[0] = name


def _env_abs(name: str) -> Path | None:
    value = os.environ.get(name, "")
    if value and Path(value).is_absolute():
        return Path(value)
    return None


def xdg_config_home() -> Path:
    """Return the config base folder (`$XDG_CONFIG_HOME` when set, else OS-native config root)."""
    if explicit := _env_abs("XDG_CONFIG_HOME"):
        return explicit
    if os.name == "nt":
        return _env_abs("APPDATA") or (Path.home() / "AppData" / "Roaming")
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support"
    return Path.home() / ".config"


def xdg_data_home() -> Path:
    """Return the data base folder (`$XDG_DATA_HOME` when set, else OS-native data root)."""
    if explicit := _env_abs("XDG_DATA_HOME"):
        return explicit
    if os.name == "nt":
        return _env_abs("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support"
    return Path.home() / ".local" / "share"


def xdg_state_home() -> Path:
    """Return the state base folder (`$XDG_STATE_HOME` when set, else OS-native state root)."""
    if explicit := _env_abs("XDG_STATE_HOME"):
        return explicit
    if os.name == "nt":
        return _env_abs("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support"
    return Path.home() / ".local" / "state"


def xdg_cache_home() -> Path:
    """Return the cache base folder (`$XDG_CACHE_HOME` when set, else OS-native cache root)."""
    if explicit := _env_abs("XDG_CACHE_HOME"):
        return explicit
    if os.name == "nt":
        return _env_abs("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches"
    return Path.home() / ".cache"


LIVE = "live"
SANDBOX = "sandbox"
PROFILES = (LIVE, SANDBOX)
_selected = [LIVE]  # the profile this process runs in; `select_profile` sets it once


def profile() -> str:
    """Return the profile this process runs in: `live` or `sandbox` (ADR 0043)."""
    return _selected[0]


def select_profile(name: str) -> None:
    """Make every store of this process use profile `name`'s folders.

    It is called once, as the process starts, before any store is made: a process never changes
    profile (a switch restarts the voice service), so no store keeps the other one's path.

    Raises:
        ValueError: `name` is not a profile.
    """
    if name not in PROFILES:
        msg = f"{name!r} is not a profile ({', '.join(PROFILES)})"
        raise ValueError(msg)
    _selected[0] = name


def live_config_dir() -> Path:
    """Return the active app's live config folder (`$XDG_CONFIG_HOME/<app>`)."""
    return xdg_config_home() / _app[0]


def live_state_dir() -> Path:
    """Return the active app's live state folder (`$XDG_STATE_HOME/<app>`)."""
    return xdg_state_home() / _app[0]


def cache_dir() -> Path:
    """Return the active app's native cache directory."""
    if _env_abs("XDG_CACHE_HOME") is not None:
        return xdg_cache_home() / _app[0]
    if os.name == "nt":
        return live_state_dir() / "Cache"
    return xdg_cache_home() / _app[0]


def sandbox_config_dir() -> Path:
    """Return the sandbox's own config folder."""
    return live_config_dir() / SANDBOX


def sandbox_state_dir() -> Path:
    """Return the sandbox's own state folder."""
    return live_state_dir() / SANDBOX


def config_dir() -> Path:
    """Return the config folder of the profile in use."""
    return sandbox_config_dir() if _selected[0] == SANDBOX else live_config_dir()


def state_dir() -> Path:
    """Return the state folder of the profile in use, which holds its tokens and audit log."""
    return sandbox_state_dir() if _selected[0] == SANDBOX else live_state_dir()


def protected_dirs() -> tuple[Path, ...]:
    """Return every Jarvis/Jarvis-host config & state folder no file operation may reach."""
    return (
        xdg_state_home() / USER_APP,
        xdg_config_home() / USER_APP,
        xdg_state_home() / HOST_APP,
        xdg_config_home() / HOST_APP,
    )


def profile_file() -> Path:
    """Return the file, in live's state folder, that keeps the chosen profile (one word)."""
    return live_state_dir() / "profile"


def logs_dir() -> Path:
    """Return the folder of the diagnostic logs: a folder for each local date (#126)."""
    return state_dir() / "logs"


def runtime_dir() -> Path:
    """Return `$XDG_RUNTIME_DIR/<app>` (the user's runtime folder, emptied at logout)."""
    value = os.environ.get("XDG_RUNTIME_DIR", "")
    if value and Path(value).is_absolute():
        base = Path(value)
    elif hasattr(os, "getuid"):
        base = Path(f"/run/user/{os.getuid()}")
    else:
        base = Path(tempfile.gettempdir())
    return base / _app[0]


def default_data_dir() -> Path:
    """Return `$XDG_DATA_HOME/<app>`, the default home of wake, VAD and voice models."""
    return xdg_data_home() / _app[0]


def config_file() -> Path:
    """Return the path of `config.toml`."""
    return config_dir() / "config.toml"


def vad_cache_file() -> Path:
    """Return the cached path of the public MIT Silero VAD model used by `jarvis` voice client."""
    return cache_dir() / "vad" / "silero_vad.onnx"


def tui_sessions_dir() -> Path:
    """Return the folder keeping local `jarvis` interactive TUI sessions for `-c`/`-r`/`/resume`."""
    return state_dir() / "sessions"


def tui_history_file() -> Path:
    """Return the persistent prompt history file for the `jarvis` inline TUI."""
    return state_dir() / "tui-history"


def strata_key_file() -> Path:
    """Return the file holding the Strata API key (shared by Jarvis and the Strata unit)."""
    return state_dir() / "strata.env"


def backend_strata_key_file() -> Path:
    """Return the backend service's private environment file."""
    return state_dir() / "strata-backend.env"


def remote_strata_key_file() -> Path:
    """Return the remote client's private bearer key file."""
    return state_dir() / "strata-remote.json"


def strata_log_file() -> Path:
    """Return the file the model server logs to."""
    return state_dir() / "strata.log"


def spotify_token_file() -> Path:
    """Return the host Spotify token file: live's, in the sandbox too (ADR 0043, amended)."""
    return live_state_dir() / "spotify-token.json"


def audit_file() -> Path:
    """Return the audit log path."""
    return state_dir() / "audit.jsonl"


def schedule_file() -> Path:
    """Return the file of reminders and scheduled requests, shared by Jarvis's processes."""
    return state_dir() / "schedule.json"


def restart_pending_file() -> Path:
    """Return the note that the voice service should restart once it is idle (settings changed)."""
    return state_dir() / "voice-restart-pending"


def audio_authority_file() -> Path:
    """Return the private grant tied to the voice service's monitored audio sources."""
    return state_dir() / "pc-audio-authority.json"


def actions_file() -> Path:
    """Return the file that counts recent side-effecting actions across Jarvis's processes."""
    return state_dir() / "actions.json"


def acp_sessions_dir() -> Path:
    """Return the folder that keeps ACP sessions for `session/load` (ADR 0023)."""
    return state_dir() / "acp-sessions"


def transcripts_dir() -> Path:
    """Return the folder that keeps every session's transcript, as it happens (ADR 0036)."""
    return state_dir() / "transcripts"


def transcript_folders() -> tuple[tuple[str, Path], ...]:
    """Return the session transcripts this process reads, each with the profile it keeps."""
    own = (profile(), transcripts_dir())
    if _selected[0] == SANDBOX:
        return (own,)
    return (own, (SANDBOX, sandbox_state_dir() / "transcripts"))


def chat_archive_dir() -> Path:
    """Return the legacy chat archive folder (kept for expiry and wipe)."""
    return state_dir() / "chat-archive"


def chat_conversation_file() -> Path:
    """Return the local CLI conversation file."""
    return state_dir() / "chat-conversation.json"


def chat_history_file() -> Path:
    """Return the legacy chat history file."""
    return state_dir() / "chat-history"


def chat_pictures_dir() -> Path:
    """Return the folder of pictures shown in chat."""
    return state_dir() / "chat-pictures"


def recordings_dir() -> Path:
    """Return the folder of the recordings of Jarvis's own speech and singing."""
    return state_dir() / "recordings"


def wake_clips_dir() -> Path:
    """Return the folder of the microphone wake clips kept with `audio.keep_wake_clips`."""
    return state_dir() / "wake-clips"


def voice_library_dir() -> Path:
    """Return the folder of the requests kept with `audio.keep_request_audio` (ADR 0044)."""
    return state_dir() / "voice-library"


def t3_pushed_file() -> Path:
    """Return the file that lists the lines Jarvis pushed into T3 Code threads."""
    return state_dir() / "t3-pushed.json"


def conversation_file() -> Path:
    """Return the file of the voice service's persistent conversation."""
    return state_dir() / "conversation.json"


def shared_turns_file() -> Path:
    """Return the legacy shared turns file (kept for wipe)."""
    return state_dir() / "shared-turns.jsonl"


def notes_file() -> Path:
    """Return the file that keeps what the owner asked Jarvis to remember for good (`remember`)."""
    return state_dir() / "notes.json"


def memory_file() -> Path:
    """Return the file of long-term memory: the facts the owner asked to keep (ADR 0040)."""
    return state_dir() / "memory.sqlite"


def persona_file() -> Path:
    """Return the file that keeps the style the owner asked Jarvis to talk in (`set_persona`)."""
    return state_dir() / "persona.json"


def workspace_ledger_file() -> Path:
    """Return the legacy workspace ledger file (kept for wipe)."""
    return state_dir() / "workspace-files.json"
