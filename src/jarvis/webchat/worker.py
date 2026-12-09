"""Run the written Jarvis agent in an isolated browser profile."""

import base64
import binascii
import json
import queue
import sys
import threading
from typing import IO, TYPE_CHECKING

from jarvis import config, paths
from jarvis.activity import progress_parts
from jarvis.agent import Hooks, Progress
from jarvis.agent.constants import (
    MAINTENANCE,
    MODEL_DOWN,
    MODEL_MISSING,
    MODEL_NO_ROOM,
    REMOTE_MODEL_DOWN,
)
from jarvis.app import build
from jarvis.efforts import KNOWN, Routing
from jarvis.media import watch
from jarvis.memory import Turn
from jarvis.model import StrataModel
from jarvis.pictures import Picture
from jarvis.spotify.auth import TokenStore
from jarvis.transcript import SESSION_ID
from jarvis.webchat.reply_images import ShownImages
from jarvis.webchat.shell import operation
from jarvis.webchat.steps import OperationSteps
from jarvis.webchat.videos import VideoRelay
from jarvis.webchat.web_state import restore_web_state, snapshot_web_state

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.agent import Agent
    from jarvis.config import Effort
    from jarvis.web.ops import Found
    from jarvis.webchat.store import Message

# Desktop integrations require the owner's display, audio server, accounts or service controller.
# The browser also has no desktop picker, task list or reminder process.
UNAVAILABLE = frozenset(
    {
        "ask_owner",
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
        "todo_write",
        "switch_profile",
    }
)


def _stats(agent: Agent) -> dict[str, object]:
    """Collect safe numeric generation rate and context usage from one completed turn."""
    stats: dict[str, object] = {}
    rate = agent.last_rate()
    if rate is not None and rate > 0:
        stats["tps"] = round(rate, 1)
    ctx = agent.context_use()
    if ctx.window > 0:
        stats["context"] = {"used": ctx.used, "window": ctx.window, "turns": ctx.turns}
    return stats


MAX_PICTURES = 4
MAX_PICTURE_BYTES = 10 * 1024 * 1024
PICTURE_MIMES = frozenset({"image/png", "image/jpeg"})
UNREAD_PICTURES = (
    "The pictures sent with this message could not be read, so there is nothing to look at. "
    "Attach them again."
)


def _pictures(raw: object) -> list[Picture]:
    """Return the pictures the server checked and re-encoded, skipping any malformed entry."""
    if not isinstance(raw, list):
        return []
    loaded: list[Picture] = []
    for item in raw[:MAX_PICTURES]:
        if not isinstance(item, dict):
            continue
        mime, data = item.get("mime"), item.get("data")
        width, height = item.get("width"), item.get("height")
        if mime not in PICTURE_MIMES or not isinstance(data, str):
            continue
        if type(width) is not int or type(height) is not int or width <= 0 or height <= 0:
            continue
        try:
            decoded = base64.b64decode(data, validate=True)
        except binascii.Error, ValueError:
            continue
        if 0 < len(decoded) <= MAX_PICTURE_BYTES:
            loaded.append(Picture("image", mime, decoded, width, height))
    return loaded


# What the agent says when the model cannot answer: about the service's machine, not the person's
# request, so the web chat says it is under maintenance instead.
MODEL_UNAVAILABLE = frozenset({MODEL_DOWN, REMOTE_MODEL_DOWN, MODEL_MISSING, MODEL_NO_ROOM})


def web_reply(reply: str) -> str:
    """Return the reply as the web chat gives it: maintenance when the model could not answer."""
    return MAINTENANCE if reply in MODEL_UNAVAILABLE else reply


def web_files(owner: config.FilesConfig) -> config.FilesConfig:
    """Return the file settings of a web chat: its workspace only, with no hidden folder opened.

    The owner's `hidden_allow` (the desktop settings under home) lies outside the workspace, so
    the file guide must not name it as readable.
    """
    return owner.model_copy(
        update={
            "workspace": "/workspace",
            "read_roots": ["/workspace"],
            "write_roots": ["/workspace"],
            "hidden_allow": [],
        }
    )


def _emit_progress_step(info: Progress, on_step: Callable[[dict[str, object]], None]) -> None:
    if info.doing == "reply":
        return
    parts = progress_parts(info.doing, info.tokens, info.rate)
    payload: dict[str, object] = {"kind": "progress", "label": parts.verb}
    if parts.tokens:
        payload["tokens"] = parts.tokens
    if parts.rate:
        payload["rate"] = parts.rate
    if info.step > 0:
        payload["step"] = info.step
    on_step(payload)


class SteerInbox:
    """Words the server sends while the request runs, one JSON line each (`{"steer": "..."}`).

    A reader thread takes them from `source` as they come; the agent takes them before its next
    model call (`take`), and `taken` hears how many it has taken in all, so the server knows which
    joined the request. The server's answer to a watched video (`{"watched": {...}}`) goes to
    `videos`. A line that is neither ends the reading, as does the input's end, which also tells
    `videos` no answer is coming.
    """

    def __init__(
        self,
        source: IO[str] | None = None,
        taken: Callable[[int], None] | None = None,
        videos: VideoRelay | None = None,
    ) -> None:
        """Start reading `source` (None: words come only through `put`)."""
        self._words: queue.SimpleQueue[str] = queue.SimpleQueue()
        self._taken = taken
        self._videos = videos
        self._count = 0
        if source is not None:
            threading.Thread(
                target=self.read, args=(source,), name="jarvis-web-steer", daemon=True
            ).start()

    def read(self, source: IO[str]) -> None:
        """Take steer and video lines from `source` until it ends or sends something else."""
        try:
            for line in source:
                try:
                    event = json.loads(line)
                except ValueError:
                    return
                if self._videos is not None and isinstance(event, dict) and "watched" in event:
                    self._videos.answer(event["watched"])
                    continue
                text = event.get("steer") if isinstance(event, dict) else None
                if not isinstance(text, str):
                    return
                self.put(text)
        finally:
            if self._videos is not None:
                self._videos.answer(None)  # a video still waiting gets no answer now

    def put(self, text: str) -> None:
        """Add words for the agent to take."""
        self._words.put(text)

    def waiting(self) -> bool:
        """Whether words wait to be taken."""
        return not self._words.empty()

    def take(self) -> list[str]:
        """Return the words waiting, in order, and tell `taken` the new total."""
        words: list[str] = []
        while True:
            try:
                words.append(self._words.get_nowait())
            except queue.Empty:
                break
        if words:
            self._count += len(words)
            if self._taken is not None:
                self._taken(self._count)
        return words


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


def build_hooks(
    preview: Callable[[str], None],
    shown: ShownImages | None,
    on_step: Callable[[dict[str, object]], None] | None,
    steers: SteerInbox | None = None,
) -> Hooks:
    """Build agent hooks that relay drafts, shown images, live step/progress events and steers."""
    operations = OperationSteps()

    def _recorded(entry: dict[str, object]) -> None:
        if shown is not None:
            shown.record(entry)
        if on_step is not None:
            if payload := operations.event(entry):
                on_step(payload)
            elif entry.get("event") == "memory_summarized":
                on_step({"kind": "status", "label": "Compacting the conversation"})

    def _relayed(payload: dict[str, object] | None) -> None:
        if payload is not None and on_step is not None:
            on_step(payload)

    def _progress(info: Progress) -> None:
        operations.progress(info)
        if on_step is not None:
            _emit_progress_step(info, on_step)

    return Hooks(
        preview=preview,
        recorded=_recorded if (shown is not None or on_step is not None) else None,
        progress=_progress if on_step is not None else None,
        call_shown=(lambda info: _relayed(operations.call(info))) if on_step is not None else None,
        thought=(lambda text: _relayed(operations.thought(text))) if on_step is not None else None,
        steer=steers.take if steers is not None else tuple,
        steering=steers.waiting if steers is not None else lambda: False,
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
    mode: str = "normal",
    on_mode: Callable[[str], None] | None = None,
    session: str = "",
    vision: bool = False,
    pictures: list[Picture] | None = None,
    sent_pictures: int = 0,
    stats: dict[str, object] | None = None,
    found: Found | None = None,
    web_owner: bool = False,
    shown: ShownImages | None = None,
    on_step: Callable[[dict[str, object]], None] | None = None,
    effort: str = "",
    steers: SteerInbox | None = None,
    videos: bool = False,
) -> str:
    """Use normal written Jarvis with this process's config, memory and skills.

    `session` is the chat's transcript session: every turn of one chat is kept in one
    transcript, which the terms of use say is always kept. `sent_pictures` counts the pictures
    the request carried; when any of them could not be read, the reply says so instead of
    answering as if the model had seen them. `effort` is the thinking effort the request starts
    at ("" for the config's, `effort_limits`), and `steers` the words typed while it runs.
    `videos` says the server watches videos for the worker (`watch_video`, `media.watch.RELAY`).
    `mode` is the chat's mode, which the request starts in; the model moves it with
    `switch_model` (where `[coding.chat] auto` allows), and `on_mode` hears each switch. Only coding
    mode has the workspace shell (`workspace_shell`).
    """
    pictures = (pictures or []) if vision else []
    if sent_pictures and len(pictures) != sent_pictures:
        return UNREAD_PICTURES
    saved = config.load()
    unavailable = UNAVAILABLE if videos else UNAVAILABLE | {watch.NAME}
    disabled = {**saved.boundaries.classes, **dict.fromkeys(unavailable, "deny")}
    spotify = (
        spotify if spotify and TokenStore(spotify, paths.spotify_token_file()).has_login() else ""
    )
    thinking = effort_limits(saved.chat, effort)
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
                            **({"thinking": thinking["thinking"]} if thinking else {}),
                        }
                    ),
                }
            ),
            "research": saved.research.model_copy(
                update={"searxng_url": search_url or saved.research.searxng_url}
            ),
            "boundaries": saved.boundaries.model_copy(update={"classes": disabled}),
            "chat": saved.chat.model_copy(
                update={"tools": "all", "browser": True, "max_seconds": 90.0, **thinking}
            ),
            "channels": saved.channels.model_copy(update={"shared": False}),
            "plugins": config.PluginsConfig(),
            "privacy": saved.privacy.model_copy(update={"transcripts": True}),
            "spotify": saved.spotify.model_copy(update={"client_id": spotify}),
            **(
                {
                    "strata": saved.strata.model_copy(
                        update={"mode": "remote", "remote_pictures": True}
                    )
                }
                if vision
                else {}
            ),
            "files": web_files(saved.files),
        }
    )
    agent = build(
        cfg,
        via="web",
        session="web",
        model_client=model,
        web_found=found,
        web_owner=web_owner,
        coding_only=(operation(),) if workspace_shell else (),
        conversation_mode="coding" if mode == "coding" else "normal",
        mode_changed=on_mode or (lambda _mode: None),
    ).agent
    agent.memory.clear()
    if SESSION_ID.fullmatch(session):
        agent.memory.session = session
    for user, assistant in zip(history[::2], history[1::2], strict=True):
        agent.memory.add(Turn(user["content"], assistant["content"]))
    hooks = build_hooks(preview, shown, on_step, steers)
    try:
        reply = agent.handle(words, hooks, pictures=pictures)
    finally:
        agent.release_operations()
    if stats is not None:
        stats.update(_stats(agent))
    return web_reply(reply)


def main() -> None:
    """Read a request from the trusted server, stream drafts and return the final reply."""
    # The request is the first line; words typed while it runs follow, one line each.
    request = json.loads(sys.stdin.readline())
    videos = VideoRelay()
    watch.RELAY = videos.watch  # this process's watch_video: the server watches (`videos`)
    steers = SteerInbox(
        sys.stdin, lambda count: print(json.dumps({"steered": count}), flush=True), videos
    )
    # A web chat has many conversations: no pinned prefix, so Strata can evict the idle ones
    words = request.get("efforts")
    known = tuple(w for w in KNOWN if isinstance(words, list) and w in words)
    routing = Routing(known) if known else Routing()
    model = StrataModel(
        config.ModelConfig.model_validate(request["model"]),
        request["key"],
        pin_prefix=False,
        efforts=routing,  # the server's, from the run config its Strata serves (#158)
    )
    stats: dict[str, object] = {}
    found = restore_web_state(request.get("web_state", ""))
    mode = "coding" if request.get("mode") == "coding" else "normal"

    def switched(to: str) -> None:
        nonlocal mode
        mode = to
        print(json.dumps({"mode": to}), flush=True)

    reply = answer(
        model,
        request["history"],
        request["words"],
        lambda text: print(json.dumps({"draft": text}), flush=True),
        workspace_shell=bool(request["shell"]),
        spotify=request.get("spotify", ""),
        search_url=request.get("search_url", ""),
        mode=mode,
        on_mode=switched,
        session=str(request.get("session", "")),
        vision=bool(request.get("vision")),
        pictures=_pictures(request.get("pictures")),
        sent_pictures=len(request.get("pictures") or ()),
        stats=stats,
        found=found,
        web_owner=request.get("web_owner") is True,
        shown=ShownImages(),
        on_step=lambda info: print(json.dumps({"step": info}, ensure_ascii=False), flush=True),
        effort=str(request.get("effort", "")),
        steers=steers,
        videos=request.get("videos") is True,
    )
    print(json.dumps({"web_state": snapshot_web_state(found)}, ensure_ascii=False), flush=True)
    print(json.dumps({"mode": mode}), flush=True)  # the mode the chat ends in, switched or not
    payload: dict[str, object] = {"done": reply}
    if stats:
        payload["stats"] = stats
    print(json.dumps(payload), flush=True)


if __name__ == "__main__":
    main()
