"""The settings a request of Jarvis Web runs under: the profile's, within the server's limits."""

import math
from typing import TYPE_CHECKING, ClassVar

from jarvis import config, paths
from jarvis_host.media import watch
from jarvis_host.spotify.auth import TokenStore
from jarvis_host.webchat import shell
from jarvis_host.webchat.weblog import no_tool_program

if TYPE_CHECKING:
    from jarvis.config import Effort

# Desktop integrations require the owner's display, audio server, accounts or service controller.
# The browser also has no desktop task list or reminder process.
UNAVAILABLE = frozenset(
    {
        "forget_conversation",
        "media_download",
        "open_app",
        "open_url",
        "os_skill",
        "pc_media",
        "pc_power",
        "pc_screenshot",
        "pc_stats",
        "pc_volume",
        "pc_window",
        "pc_window_close",
        "pc_windows",
        "find_processes",
        "read_jarvis_file",
        "stop_process",
        "schedule_add",
        "schedule_cancel",
        "schedule_list",
        "sing",
        "switch_profile",
    }
)
MAX_SHELL_S = 3600
MAX_PERCENT = 100
_LIMIT_FIELDS = (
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
)
_RESPONSE_FORMATS = frozenset({"concise", "normal", "verbose"})


def _limit(value: object) -> bool:
    """Whether `value` is a budget: a positive finite number, or None (no ceiling)."""
    if value is None:
        return True
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and math.isfinite(value)
        and 0 <= value <= 10**7
    )


def apply_limits[T: config.ChatConfig | config.CodingChatConfig](section: T, raw: object) -> T:
    """Return `section` with the budgets the server sent, each a value this version has.

    The server's `[chat]` and `[coding.chat]` hold, not the profile's own config, which the
    sandbox can write. A name this version's section does not have, or a value that is not a
    valid budget, is left out.
    """
    if not isinstance(raw, dict):
        return section
    update: dict[str, object] = {}
    for name in _LIMIT_FIELDS:
        if name not in type(section).model_fields or name not in raw:
            continue
        value = raw[name]
        if name == "response_format":
            if isinstance(value, str) and value in _RESPONSE_FORMATS:
                update[name] = value
        elif name == "auto_compact_percent":
            if type(value) is int and 1 <= value <= MAX_PERCENT:
                update[name] = value
        elif _limit(value):
            update[name] = value
    return section.model_copy(update=update) if update else section


def server_limits(
    saved: config.Config, raw: object
) -> tuple[config.ChatConfig, config.CodingChatConfig]:
    """Return the `[chat]` and `[coding.chat]` the request runs under, and set the shell's time.

    `raw` is what the server sent (`Limits.request`): its budgets replace the profile's own, and
    one command may run `shell_s` seconds.
    """
    sent = raw if isinstance(raw, dict) else {}
    shell_s = sent.get("shell_s")
    if type(shell_s) is int and 1 <= shell_s <= MAX_SHELL_S:
        shell.set_limit(shell_s)
    return (
        apply_limits(saved.chat, sent.get("chat")),
        apply_limits(saved.coding.chat, sent.get("coding")),
    )


class WebFiles(config.FilesConfig):
    """The `[files]` section of a web chat, whose sandbox holds nothing of the owner's.

    A class value, not a field: no config file can open these names on the desktop.
    """

    opens_every_name: ClassVar[bool] = True


def web_files(owner: config.FilesConfig) -> config.FilesConfig:
    """Return the file settings of a web chat: its workspace only, with no hidden folder opened.

    The owner's `hidden_allow` (the desktop settings under home) lies outside the workspace, so
    the file guide must not name it as readable. The owner's `deny` still applies.
    """
    return WebFiles(
        deny=owner.deny,
        workspace="/workspace",
        read_roots=["/workspace"],
        write_roots=["/workspace"],
        hidden_allow=[],
    )


def effort_limits(chat: config.ChatConfig, effort: str) -> dict[str, Effort]:
    """Return the chat limits that start each request at `effort`; {} keeps the config's.

    As the terminal chat's effort setting does, a ceiling below it is raised to it, and a higher
    ceiling stays, so the model may still think harder for a hard request.
    """
    level = next((known for known in config.EFFORTS if known == effort), None)
    if level is None:
        return {}
    ceiling = chat.thinking_max
    if config.EFFORTS.index(ceiling) < config.EFFORTS.index(level):
        ceiling = level
    return {"thinking": level, "thinking_max": ceiling}


def workspace_limits(
    chat: config.ChatConfig, long_run: config.CodingChatConfig
) -> config.ChatConfig:
    """Use a single long-task budget. Explicit chat settings and chosen effort win."""
    defaults = config.ChatConfig()
    fields = (
        "max_steps",
        "max_tool_calls",
        "max_seconds",
        "tool_text_chars",
        "reply_tokens",
        "memory_tokens",
    )
    updates = {
        key: value
        for key in fields
        if (value := getattr(long_run, key, None)) is not None
        and getattr(chat, key) == getattr(defaults, key)
    }
    return chat.model_copy(update=updates)


def served_window(window: object) -> int | None:
    """Return the context window the server sent, or None when it sent none Strata could serve."""
    if type(window) is int and config.STRATA_CONTEXT_MIN <= window <= config.STRATA_CONTEXT_MAX:
        return window
    return None


def _sized(window: object) -> dict[str, int]:
    """Return the context a request's config takes from the served window; {} keeps its own."""
    served = served_window(window)
    return {"context": served} if served is not None else {}


def web_config(  # ruff: ignore[too-many-parameters] - what one request sets over the profile's own
    *,
    spotify: str = "",
    search_url: str = "",
    vision: bool = False,
    videos: bool = False,
    effort: str = "",
    limits: object = None,
    window: int | None = None,
    tools: config.ToolsConfig | None = None,
) -> config.Config:
    """Return the profile's config as a web request runs under it.

    What reaches past the workspace is switched off, and the server's limits hold. `tools` is for a
    sandbox that has the tool program.
    """
    saved = config.load()
    disabled = {
        **saved.boundaries.classes,
        **dict.fromkeys(UNAVAILABLE if videos else UNAVAILABLE | {watch.NAME}, "deny"),
    }
    spotify = (
        spotify if spotify and TokenStore(spotify, paths.spotify_token_file()).has_login() else ""
    )
    chat_limits, coding_limits = server_limits(saved, limits)
    chat_limits = workspace_limits(chat_limits, coding_limits)
    thinking = effort_limits(chat_limits, effort or "high")
    sized = _sized(window)
    return saved.model_copy(
        update={
            "coding": saved.coding.model_copy(
                update={
                    "chat": coding_limits.model_copy(update={"auto": False}),
                    "shell": saved.coding.shell.model_copy(update={"enabled": False}),
                    "write_roots": [],
                }
            ),
            "research": saved.research.model_copy(
                update={"searxng_url": search_url or saved.research.searxng_url}
            ),
            "boundaries": saved.boundaries.model_copy(update={"classes": disabled}),
            "chat": chat_limits.model_copy(update={"tools": "all", "browser": True, **thinking}),
            "channels": saved.channels.model_copy(update={"shared": False}),
            "plugins": config.PluginsConfig(),
            "tools": tools or no_tool_program(),
            "privacy": saved.privacy.model_copy(update={"transcripts": True}),
            "spotify": saved.spotify.model_copy(update={"client_id": spotify}),
            "strata": saved.strata.model_copy(
                update={**sized, "mode": "remote", "remote_pictures": vision}
            ),
            "files": web_files(saved.files),
        }
    )
