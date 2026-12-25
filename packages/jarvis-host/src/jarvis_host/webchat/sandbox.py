"""The sandbox of a web request's tools."""

import logging
import os
import shutil
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from jarvis import config
from jarvis_host.services import SPEECH_UNIT

if TYPE_CHECKING:
    from collections.abc import Generator

    from pydantic import BaseModel

    from jarvis_host.webchat.videos import VideoHost
    from jarvis_host.webchat.workspaces import Workspaces

log = logging.getLogger(__name__)

LIMIT_KEYS = frozenset(
    {
        "max_seconds",
        "max_steps",
        "max_tool_calls",
        "max_lookups",
        "thorough_seconds",
        "thorough_lookups",
        "no_progress_calls",
        "reply_tokens",
        "tool_text_chars",
        "memory_tokens",
        "auto_compact_percent",
        "thinking_tokens",
        "thinking_raised_tokens",
        "response_format",
    }
)
_RESPONSE_FORMATS = frozenset({"concise", "normal", "verbose"})
SOURCE = Path(__file__).resolve().parents[2]


def find_agent_browser(explicit: Path | None = None) -> Path | None:
    """Return the real `agent-browser` executable on the host, resolving version-manager shims."""
    if explicit is not None:
        resolved = explicit.resolve()
        return resolved if resolved.is_file() else None
    found = shutil.which("agent-browser")
    if not found:
        return None
    candidate = Path(found)
    resolved = candidate.resolve()
    if resolved.name == "mise":
        # Under systemd --user, PATH often exposes only mise's shims dir, whose symlink points to
        # /usr/bin/mise (which is not mounted in the sandbox). Locate the real binary beside it.
        installed = (
            candidate.parent.parent / "installs" / "agent-browser" / "latest" / "agent-browser"
        )
        if installed.is_file():
            return installed.resolve()
        return None
    return resolved if resolved.is_file() else None


def _budgets(section: BaseModel) -> dict[str, float | int | str | None]:
    """Return the limits a config section sets, by name: only the ones this version has."""
    found: dict[str, float | int | str | None] = {}
    for name in LIMIT_KEYS & set(type(section).model_fields):
        value = getattr(section, name, None)
        if name == "response_format":
            if isinstance(value, str) and value in _RESPONSE_FORMATS:
                found[name] = value
        elif value is None or (isinstance(value, int | float) and not isinstance(value, bool)):
            found[name] = value
    return found


@dataclass(frozen=True, slots=True)
class Limits:
    """The budgets a web request runs under: the server's `[chat]` and `[coding.chat]`.

    The request's tools apply them over their own config (the profile's, which they can write), so
    the server's settings hold, and the server's time limit for the request follows the longest
    budget it may reach (`host-rs/web/src/engine/turn/start.rs`).
    """

    chat: dict[str, float | int | str | None]
    coding: dict[str, float | int | str | None]
    shell_s: int = 300

    @classmethod
    def from_config(cls, cfg: config.Config, shell_s: int = 300) -> Limits:
        """Take the budgets from `cfg`.

        What the model may think, write and remember is what `cli-rs/src/settings.rs` gives the
        terminal client.
        """
        chat, coding = _budgets(cfg.chat), _budgets(cfg.coding.chat)
        coding["memory_tokens"] = None  # only `[chat]` limits it
        raised = max(
            cfg.chat.thinking_raised_tokens,
            cfg.coding.chat.thinking_raised_tokens or 0,
            cfg.coding.reasoning_budget_tokens,
        )
        chat["thinking_tokens"] = min(cfg.chat.thinking_tokens, raised)
        chat["thinking_raised_tokens"] = raised
        usual = config.CodingChatConfig()
        reply = cfg.coding.chat.reply_tokens or usual.reply_tokens
        chat["reply_tokens"] = coding["reply_tokens"] = reply
        chat["tool_text_chars"] = coding["tool_text_chars"] = usual.tool_text_chars
        return cls(chat, coding, shell_s)

    def request(self) -> dict[str, object]:
        """Return what the tools are told, which check it again."""
        return {"chat": self.chat, "coding": self.coding, "shell_s": self.shell_s}


@dataclass(frozen=True, slots=True)
class Sandbox:
    """What the server gives a request: the workspaces, its own settings and its limits."""

    workspaces: Workspaces
    spotify_client_id: str = ""
    search_url: str = ""
    agent_browser: Path | None = None
    videos: VideoHost | None = None  # watches a video a request asks for (`watch_video`)
    limits: Limits = field(default_factory=lambda: Limits.from_config(config.Config()))


def session_environment() -> dict[str, str]:
    """Return what `systemd-run --user` needs of this server's environment, and no more.

    What starts a sandbox keeps its own variables, and a program inside can read them in `/proc`.
    """
    keep = ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
    return {key: os.environ[key] for key in keep if key in os.environ}


@contextmanager
def speech_wanted() -> Generator[None]:
    """Have systemd keep the speech process up during the block, however this server was started.

    Its unit runs only while another wants it, so a scope of this server's own does. The `cat` in
    it waits, using no processor time, for a pipe that closes when this server ends, killed or not.
    Without its unit or systemd nothing happens, as when the process is down.
    """
    command = [
        "/usr/bin/systemd-run",
        "--user",
        "--scope",
        "--quiet",
        "--collect",
        "--description=Jarvis Web uses the speech models",
        "-p",
        f"Wants={SPEECH_UNIT}",
        "--",
        "/usr/bin/cat",
    ]
    try:
        held = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            env=session_environment(),
        )
    except OSError as exc:
        log.warning("the speech process was not asked for: %s", exc)
        yield
        return
    with held:  # closes the pipe and waits
        yield
