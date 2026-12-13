"""Where Jarvis keeps its config, state and downloaded files (XDG base directories)."""

import os
import tempfile
from pathlib import Path

from jarvis.tester import build_info


def _xdg(name: str, fallback: str, *, win_env: str = "") -> Path:
    value = os.environ.get(name, "")
    if value and Path(value).is_absolute():
        return Path(value)
    if os.name == "nt" and win_env:
        win_val = os.environ.get(win_env, "")
        if win_val and Path(win_val).is_absolute():
            return Path(win_val)
    return Path.home() / fallback


def xdg_config_home() -> Path:
    """Return `$XDG_CONFIG_HOME` (default `~/.config`, or `%APPDATA%` on Windows)."""
    return _xdg("XDG_CONFIG_HOME", ".config", win_env="APPDATA")


def xdg_data_home() -> Path:
    """Return `$XDG_DATA_HOME` (default `~/.local/share`, or `%LOCALAPPDATA%` on Windows)."""
    return _xdg("XDG_DATA_HOME", ".local/share", win_env="LOCALAPPDATA")


def xdg_state_home() -> Path:
    """Return `$XDG_STATE_HOME` (default `~/.local/state`, or `%LOCALAPPDATA%` on Windows)."""
    return _xdg("XDG_STATE_HOME", ".local/state", win_env="LOCALAPPDATA")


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
    """Return `$XDG_CONFIG_HOME/jarvis`, live's config folder (sandbox's lies inside it)."""
    return xdg_config_home() / ("jarvis-tester" if build_info.TESTER_BUILD else "jarvis")


def live_state_dir() -> Path:
    """Return `$XDG_STATE_HOME/jarvis`, live's state folder (sandbox's lies inside it)."""
    return xdg_state_home() / ("jarvis-tester" if build_info.TESTER_BUILD else "jarvis")


def sandbox_config_dir() -> Path:
    """Return the sandbox's own config folder."""
    return live_config_dir() / SANDBOX


def sandbox_state_dir() -> Path:
    """Return the sandbox's own state folder."""
    return live_state_dir() / SANDBOX


def config_dir() -> Path:
    """Return the config folder of the profile in use (`live`: `$XDG_CONFIG_HOME/jarvis`)."""
    return sandbox_config_dir() if _selected[0] == SANDBOX else live_config_dir()


def state_dir() -> Path:
    """Return the state folder of the profile in use, which holds its tokens and audit log."""
    return sandbox_state_dir() if _selected[0] == SANDBOX else live_state_dir()


def protected_dirs() -> tuple[Path, ...]:
    """Return the folders no file operation may reach: live's, with the sandbox's inside them."""
    return (live_state_dir(), live_config_dir())


def profile_file() -> Path:
    """Return the file, in live's state folder, that keeps the chosen profile (one word)."""
    return live_state_dir() / "profile"


def logs_dir() -> Path:
    """Return the folder of the diagnostic logs: a folder for each local date (#126)."""
    return state_dir() / "logs"


def runtime_dir() -> Path:
    """Return `$XDG_RUNTIME_DIR/jarvis` (the user's runtime folder, emptied at logout)."""
    value = os.environ.get("XDG_RUNTIME_DIR", "")
    if value and Path(value).is_absolute():
        base = Path(value)
    elif hasattr(os, "getuid"):
        base = Path(f"/run/user/{os.getuid()}")
    else:
        base = Path(tempfile.gettempdir())
    return base / "jarvis"


def default_data_dir() -> Path:
    """Return `$XDG_DATA_HOME/jarvis`, the default home of wake, VAD and voice models."""
    return _xdg("XDG_DATA_HOME", ".local/share") / "jarvis"


def config_file() -> Path:
    """Return the path of `config.toml`."""
    return config_dir() / "config.toml"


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
    """Return the Spotify token file: live's, in the sandbox too (ADR 0043, amended).

    The owner shares their Spotify sign-in with the sandbox for playback: one file, so a refresh
    that brings a new token in either profile leaves no stale copy behind.
    """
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
    """Return the folder that keeps T3 Code's sessions for `session/load` (ADR 0023)."""
    return state_dir() / "acp-sessions"


def transcripts_dir() -> Path:
    """Return the folder that keeps every session's transcript, as it happens (ADR 0036)."""
    return state_dir() / "transcripts"


def transcript_folders() -> tuple[tuple[str, Path], ...]:
    """Return the session transcripts this process reads, each with the profile it keeps.

    The profile in use first, then, in live only, the sandbox's: live reads, forgets and
    expires both, the sandbox only its own (ADR 0043).
    """
    own = (profile(), transcripts_dir())
    if _selected[0] == SANDBOX:
        return (own,)
    return (own, (SANDBOX, sandbox_state_dir() / "transcripts"))


def chat_archive_dir() -> Path:
    """Return the folder that keeps every chat conversation for `/resume` and reading back."""
    return state_dir() / "chat-archive"


def chat_conversation_file() -> Path:
    """Return the file the chat keeps its own conversation in when the channels are not shared."""
    return state_dir() / "chat-conversation.json"


def chat_history_file() -> Path:
    """Return the file of what was typed in the chat, which ↑ brings back."""
    return state_dir() / "chat-history"


def chat_pictures_dir() -> Path:
    """Return the folder of the pictures the chat showed."""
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
    """Return the file of the one conversation the voice and the chat keep (ADR 0035)."""
    return state_dir() / "conversation.json"


def shared_turns_file() -> Path:
    """Return the turns file the voice and the chat copied requests through (ADR 0030)."""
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
    """Return the file where an older Jarvis listed the files it made in its workspace.

    Nothing writes it since 2026-12-02 (ADR 0041); it is named so a wipe still removes an old one.
    """
    return state_dir() / "workspace-files.json"
