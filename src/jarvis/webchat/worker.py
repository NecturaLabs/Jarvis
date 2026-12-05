"""Run the written Jarvis agent in an isolated browser profile."""

import json
import sys
from typing import TYPE_CHECKING

from jarvis import config, paths
from jarvis.agent import Hooks
from jarvis.app import build
from jarvis.memory import Turn
from jarvis.model import StrataModel
from jarvis.spotify.auth import TokenStore
from jarvis.transcript import SESSION_ID
from jarvis.webchat.shell import operation

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.webchat.store import Message

# Desktop integrations require the owner's display, audio server, accounts or service controller.
# The browser also has no picker, image viewer, task list or reminder process.
UNAVAILABLE = frozenset(
    {
        "ask_owner",
        "browser_act",
        "browser_open",
        "browser_screenshot",
        "media_download",
        "open_app",
        "open_url",
        "pc_media",
        "pc_power",
        "pc_screenshot",
        "pc_stats",
        "pc_volume",
        "pc_window",
        "pc_window_close",
        "pc_windows",
        "find_processes",
        "stop_process",
        "schedule_add",
        "schedule_cancel",
        "schedule_list",
        "show_image",
        "sing",
        "todo_write",
        "switch_model",
        "switch_profile",
    }
)


def answer(  # ruff: ignore[too-many-arguments] - one request and profile capabilities
    model: StrataModel,
    history: list[Message],
    words: str,
    preview: Callable[[str], None],
    *,
    workspace_shell: bool = False,
    spotify: str = "",
    search_url: str = "",
    coding: bool = False,
    session: str = "",
) -> str:
    """Use normal written Jarvis with this process's config, memory and skills.

    `session` is the chat's transcript session: every turn of one chat is kept in one
    transcript, which the terms of use say is always kept.
    """
    saved = config.load()
    disabled = {**saved.boundaries.classes, **dict.fromkeys(UNAVAILABLE, "deny")}
    spotify = (
        spotify
        if not coding and spotify and TokenStore(spotify, paths.spotify_token_file()).has_login()
        else ""
    )
    cfg = saved.model_copy(
        update={
            "coding": saved.coding.model_copy(
                update={
                    "shell": saved.coding.shell.model_copy(update={"enabled": False}),
                    "write_roots": [],
                    "chat": saved.coding.chat.model_copy(
                        update={
                            "max_steps": 18,
                            "max_tool_calls": 36,
                            "max_seconds": 170.0,
                        }
                    ),
                }
            ),
            "research": saved.research.model_copy(
                update={"searxng_url": search_url or saved.research.searxng_url}
            ),
            "boundaries": saved.boundaries.model_copy(update={"classes": disabled}),
            "chat": saved.chat.model_copy(update={"tools": "all"}),
            "channels": saved.channels.model_copy(update={"shared": False}),
            "privacy": saved.privacy.model_copy(update={"transcripts": True}),
            "spotify": saved.spotify.model_copy(update={"client_id": spotify}),
            "files": saved.files.model_copy(
                update={
                    "workspace": "/workspace",
                    "read_roots": ["/workspace"],
                    "write_roots": ["/workspace"],
                }
            ),
        }
    )
    agent = build(
        cfg,
        via="web",
        session="web",
        model_client=model,
        mode="coding" if coding else None,
        additional=(operation(),) if coding and workspace_shell else (),
    ).agent
    agent.memory.clear()
    if SESSION_ID.fullmatch(session):
        agent.memory.session = session
    for user, assistant in zip(history[::2], history[1::2], strict=True):
        agent.memory.add(Turn(user["content"], assistant["content"]))
    return agent.handle(words, Hooks(preview=preview))


def main() -> None:
    """Read a request from the trusted server, stream drafts and return the final reply."""
    request = json.loads(sys.stdin.read())
    model = StrataModel(config.ModelConfig.model_validate(request["model"]), request["key"])
    reply = answer(
        model,
        request["history"],
        request["words"],
        lambda text: print(json.dumps({"draft": text}), flush=True),
        workspace_shell=bool(request["shell"]),
        spotify=request.get("spotify", ""),
        search_url=request.get("search_url", ""),
        coding=bool(request.get("coding")),
        session=str(request.get("session", "")),
    )
    print(json.dumps({"done": reply}), flush=True)


if __name__ == "__main__":
    main()
