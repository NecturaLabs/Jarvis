"""Tool groups: every operation belongs to one group, which says what its tools are for.

The system prompt's toolbox lists the groups, so the model knows what it can do and plans from
that. With `tools = "routed"` the model is first offered only the core tools; `use_tools` adds a
group's tools for the rest of the request (`jarvis_host.router`). Membership is by operation
name, one
list in one place: a test fails for an operation that no group names, so a new tool cannot be
left out. A group's summary says what its tools do, for the model to read; it is never matched
against what the owner says.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Collection

USE_TOOLS = "use_tools"
CORE_NAME = "core"


@dataclass(frozen=True, slots=True)
class ToolGroup:
    """A named set of operations with a one-line summary of what they do.

    With `parts`, `summary` is only the lead and each part is a phrase with the tools it needs:
    `offering` names a phrase only when one of its tools is offered, so a channel without a tool
    is never told it can do what that tool does.
    """

    name: str
    summary: str
    tools: tuple[str, ...]
    parts: tuple[tuple[str, tuple[str, ...]], ...] = ()

    def offering(self, tools: Collection[str]) -> ToolGroup:
        """Return this group as a registry has it: only `tools`, its summary naming only them."""
        kept = tuple(tool for tool in tools if tool in self.tools)  # in the registry's order
        if not self.parts:
            return ToolGroup(self.name, self.summary, kept)
        said = [phrase for phrase, needs in self.parts if any(tool in kept for tool in needs)]
        listed = f"{', '.join(said[:-1])} and {said[-1]}" if len(said) > 1 else "".join(said)
        return ToolGroup(self.name, f"{self.summary}: {listed}.", kept)


# What every request may need, so it is always offered: the ways to answer and to go on (answer
# with no tool, stay silent, hand a spoken request to the open chat, keep the chat's todo list, ask
# the owner to choose, think harder, move to coding mode, load a group). `switch_model` must
# be the first and only call of its reply, so a detour through `use_tools` would only cost a call.
CORE = ToolGroup(
    CORE_NAME,
    "How you answer and go on: answer without a tool, stay quiet, change how you talk, remember "
    "an instruction for good, keep and find facts in long-term memory, set the owner's details, "
    "search earlier sessions, forget the "
    "conversation, hand off to the chat, keep todos, ask the owner, think harder, switch modes, "
    "read a skill, grant authority to an audio source, load more tools.",
    (
        "no_action",
        "stay_quiet",
        "set_persona",
        "remember",
        "memory_save",
        "memory_search",
        "memory_forget",
        "set_owner_details",
        "search_transcripts",
        "forget_conversation",
        "todo_write",
        "ask_owner",
        "think_harder",
        "switch_model",
        "read_skill",
        "pc_audio_authority",
        USE_TOOLS,
    ),
)

GROUPS = (
    ToolGroup(
        "music",
        "Spotify: play music, pause, resume, skip, seek, Spotify's own volume, shuffle, repeat, "
        "the queue, likes, the library, the owner's playlists and what is playing.",
        (
            "spotify_play",
            "spotify_pause",
            "spotify_resume",
            "spotify_seek",
            "spotify_next",
            "spotify_previous",
            "spotify_set_volume",
            "spotify_change_volume",
            "spotify_shuffle",
            "spotify_repeat",
            "spotify_queue",
            "spotify_like",
            "spotify_library",
            "spotify_playlists",
            "spotify_now_playing",
        ),
    ),
    ToolGroup(
        "sound",
        "The PC's own sound, not Spotify's",
        ("pc_volume", "pc_media", "pc_audio_listen", "set_voice", "sing", "voice_record"),
        (
            ("its volume", ("pc_volume",)),
            ("play and pause in other media players", ("pc_media",)),
            ("hearing what the PC plays", ("pc_audio_listen",)),
            ("changing Jarvis's voice", ("set_voice",)),
            ("recording what Jarvis says", ("voice_record",)),
            ("singing", ("sing",)),
        ),
    ),
    ToolGroup(
        "screen",
        "Windows and the screen",
        (
            "pc_windows",
            "pc_window",
            "pc_window_close",
            "pc_screenshot",
            "pc_watch",
            "pc_watches",
            "pc_watch_stop",
        ),
        (
            ("list, focus, move and close windows", ("pc_windows", "pc_window", "pc_window_close")),
            ("take screenshots", ("pc_screenshot",)),
            (
                "watch for screen conditions, window freezes or process trouble",
                ("pc_watch", "pc_watches", "pc_watch_stop"),
            ),
        ),
    ),
    ToolGroup(
        "apps",
        "Programs: open, find or stop one, list running programs and rank CPU or RAM use.",
        ("open_app", "find_processes", "stop_process"),
    ),
    ToolGroup(
        "system",
        "The PC itself",
        ("pc_stats", "pc_shell", "pc_power", "run_command", "stop_command"),
        (
            ("its load, temperatures, memory, disks and specs", ("pc_stats",)),
            ("power (suspend, restart, shut down, log out)", ("pc_power",)),
            ("a shell command where the owner allows it", ("pc_shell",)),
            (
                "commands in a project folder (git, tests, builds, a dev server kept running)",
                ("run_command", "stop_command"),
            ),
        ),
    ),
    ToolGroup(
        "files",
        "The owner's files: list a folder, search files for text or names, read a file, write or "
        "change a file.",
        ("list_dir", "search_files", "read_file", "write_file"),
    ),
    ToolGroup(
        "artifacts",
        "Saved documents sorted under artifacts/ in the workspace: create, update, list and "
        "delete research reports, plans, standalone HTML pages and reusable code.",
        (
            "artifact_create",
            "artifact_update",
            "artifact_list",
            "artifact_delete",
            "site_manage",
            "workspace_download",
        ),
    ),
    ToolGroup(
        "everyday",
        "The time or date anywhere, the weather, and exact arithmetic.",
        ("time_now", "weather", "calculate"),
    ),
    ToolGroup(
        "web",
        "The web",
        (
            "web_search",
            "web_read",
            "open_url",
            "reddit_search",
            "reddit_read",
            "image_search",
            "show_image",
            "media_download",
            "watch_video",
            "see_pictures",
        ),
        (
            ("search it", ("web_search",)),
            ("read pages", ("web_read",)),
            ("open a page in the owner's own browser", ("open_url",)),
            ("search Reddit and read its threads", ("reddit_search", "reddit_read")),
            ("find pictures", ("image_search",)),
            ("show pictures", ("show_image",)),
            ("download a video or its sound", ("media_download",)),
            ("watch a video, a link or a file: what it says and shows", ("watch_video",)),
            ("look at pictures on the web yourself", ("see_pictures",)),
        ),
    ),
    ToolGroup(
        "browser",
        "A headless browser for pages that need scripts or clicking",
        ("browser_open", "browser_preview", "browser_act", "browser_screenshot"),
        (
            ("open a page", ("browser_open",)),
            ("click or type in it", ("browser_act",)),
            ("show a screenshot of it", ("browser_screenshot",)),
            ("preview a page you built to check it works", ("browser_preview",)),
        ),
    ),
    ToolGroup(
        "schedule",
        "Reminders and requests for later: set one, list them, cancel one.",
        ("schedule_add", "schedule_list", "schedule_cancel"),
    ),
    ToolGroup(
        "guides",
        "Omarchy's own guides to this desktop and its settings.",
        ("os_skill",),
    ),
    ToolGroup(
        "jarvis",
        "Jarvis itself: its version, model, voice, settings, limits, config files and which "
        "environment, live or sandbox, it runs in.",
        ("about_jarvis", "read_jarvis_file", "switch_profile"),
    ),
)

_GROUP_OF = {name: group.name for group in (CORE, *GROUPS) for name in group.tools}


def group_name(op_name: str) -> str | None:
    """Return the name of the group an operation belongs to, or None when no group names it."""
    return _GROUP_OF.get(op_name)


def declared(name: str) -> ToolGroup | None:
    """Return the declared group of that name, the core one included."""
    return next((g for g in (CORE, *GROUPS) if g.name == name), None)
