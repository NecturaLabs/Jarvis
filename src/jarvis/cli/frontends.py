"""The typed front ends: `jarvis ask`, `jarvis chat` and `jarvis acp`."""

import logging
import os
import secrets
import sys
import threading
from pathlib import Path
from typing import TYPE_CHECKING, TextIO, cast

try:
    import fcntl
except ImportError:  # Windows has no fcntl; tester mode runs cross-platform
    fcntl = None  # type: ignore[assignment]

from jarvis import (
    __version__,
    acp,
    acpstore,
    config,
    control,
    handoff,
    modes,
    paths,
    services,
    t3push,
)
from jarvis.activity import AuditTail
from jarvis.agent import Hooks
from jarvis.app import (
    SetupError,
    build,
    chat_memory_file,
    chat_pictures,
    offered_registry,
    spotify_operations,
    system_prompt,
    with_remote_metadata,
)
from jarvis.audit import AuditLog
from jarvis.chat import clipboard
from jarvis.chat import project as chat_project
from jarvis.chat.archive import ChatArchive
from jarvis.chat.history import InputHistory
from jarvis.cli.common import (
    load_config,
    probe_strata,
    setup_logging,
    strata_client,
)
from jarvis.cli.settings import all_tool_settings, next_tool_setting
from jarvis.cli.shared import set_shared, shared_settings
from jarvis.cli.status import model_report, switch_model
from jarvis.cli.units import (
    RESTART_FAILED,
    RestartError,
    StrataUnits,
    restart_if_running,
    unit_state,
)
from jarvis.files import write_atomic
from jarvis.pc.screenshot import folders as screenshot_folders
from jarvis.pc.workspace import workspace_path, workspace_problem
from jarvis.services import JARVIS_UNIT, STRATA_UNIT, reads_pictures
from jarvis.sysinfo import Sampler
from jarvis.tester.gate import TrustPrompt, ensure_folder_trusted
from jarvis.tester.runtime import (
    TesterNotSignedInError,
    build_tester_runtime,
    is_tester_mode,
    run_tester_ask,
    tester_status_lines,
    tester_usage_lines,
)

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable, Mapping, Sequence

    from jarvis.agent import Agent
    from jarvis.app import AgentModes
    from jarvis.pictures import Picture
    from jarvis.todos import Todo

log = logging.getLogger(__name__)


def cmd_ask(args: argparse.Namespace) -> int:
    """Answer one typed request and print the reply."""
    if is_tester_mode():
        return run_tester_ask(" ".join(args.text), yolo=bool(getattr(args, "yolo", False)))
    setup_logging("ask", stderr="warnings")
    try:
        jarvis = build(load_config(), via="ask", session=secrets.token_hex(8), units=StrataUnits())
    except SetupError as exc:
        print(f"jarvis: {exc}", file=sys.stderr)
        return 2
    # On a terminal, the lines of a long answer in progress go to standard error, so the reply
    # on standard output stays what it was; piped, nothing shows them and the model is not
    # asked to stream.
    progress = (
        acp.Pace(lambda line: print(line, file=sys.stderr)).heard if sys.stderr.isatty() else None
    )
    reply = jarvis.agent.handle(
        " ".join(args.text),
        Hooks(waking=lambda: print("(waking up)"), progress=progress),
    )
    print(reply)
    return 0


def _chat_status(cfg: config.Config) -> str:
    voice = unit_state(JARVIS_UNIT)
    if cfg.strata.mode == "remote":
        return f"voice {voice} · {probe_strata(cfg).report(cfg.model.model)}"
    model = strata_client(cfg).status() if unit_state(STRATA_UNIT) == "active" else None
    line = f"voice {voice} · model {model or 'server not running'}"
    answer = control.send("status", timeout=1.0)
    if model == "loaded" and answer is not None and answer.get("paused") is True:
        line += " · paused: it unloads when no request is running"
    return line


def _chat_details(cfg: config.Config) -> list[tuple[str, str]]:
    """Return what /status adds to the services: versions, the model and where things live."""
    mode = modes.current()
    if cfg.strata.mode == "remote":
        cfg = with_remote_metadata(cfg, probe_strata(cfg))
    served = modes.effective(cfg, mode)
    chat = served.chat
    return [
        ("jarvis", __version__),
        ("mode", f"{mode} (/model switches)"),
        ("model", f"{services.model_name(served)}, {served.strata.context:,} tokens of context"),
        ("replies", f"up to {chat.reply_tokens:,} tokens, {chat.max_steps} model calls"),
        (
            "memory",
            f"{chat.memory_detail}, "
            + (
                "as much as the window leaves"
                if chat.memory_tokens is None
                else f"up to {chat.memory_tokens:,} tokens"
            ),
        ),
        ("config", str(paths.config_file())),
        ("conversation", str(chat_memory_file())),
        ("archive", f"{chat_archive_dir()}, up to {cfg.chat.archive_keep} conversations"),
        ("audit log", str(paths.audit_file())),
    ]


APPLIES_WHEN_IDLE = (
    "Settings saved. They apply when Jarvis is idle: the voice service restarts then, "
    "even if this window is closed."
)


def _apply_from_chat() -> str:
    """Restart the voice service so it takes what the chat's settings changed; never cut a request.

    A restart ends a spoken request in flight. It is made while no voice request can begin
    (`modes.voice_idle`); with one under way, a note is left (`paths.restart_pending_file`) and
    the voice service restarts itself once it is idle (`restart_when_pending`), whether this
    window is still open or not, and later changes ride on the same restart. The answer is the
    line that says so, else "".

    Raises:
        RestartError: the restart failed, so the voice service runs on the old settings.
    """
    note = paths.restart_pending_file()
    with modes.voice_idle() as idle:
        if idle:
            note.unlink(missing_ok=True)
            if not restart_if_running():
                raise RestartError(RESTART_FAILED)
            return ""
    write_atomic(note, "settings changed\n", 0o600)
    return APPLIES_WHEN_IDLE


def chat_archive_dir() -> Path:
    """Return where the chat keeps every conversation for /resume and reading back."""
    return paths.chat_archive_dir()


def _chat_archive(keep: int, keep_days: int) -> ChatArchive | None:
    """Return the chat's archive, keeping `keep` conversations of at most `keep_days` days old.

    None when it keeps none (`keep` is 0); `keep_days` 0 keeps a conversation of any age.

    With 0, the conversations an earlier setting kept are deleted, as a lower cap deletes the
    oldest past it.
    """
    archive = ChatArchive(chat_archive_dir(), keep, keep_days=keep_days)
    if keep:
        return archive
    try:
        gone = archive.forget()
    except OSError as exc:
        log.warning("the chat archive could not be deleted: %s", exc)
    else:
        if gone:
            log.info("deleted %d archived chat conversations: chat.archive_keep is 0", gone)
    return None


def _save_chat_settings(
    chat: config.ChatConfig,
    followed: AgentModes | None = None,
    known: config.ChatConfig | None = None,
) -> None:
    """Write what the owner changed in the chat's settings into the config file, and audit it.

    `known` is the settings the window held before this change; only what `chat` changes from it
    is written, on top of the file as it is now, so another command's change to another setting
    stays. Without it, every setting that differs from the file is written.
    `followed`, the running chat's modes, takes the settings too, so a change of mode keeps them.
    """
    if followed is not None:
        followed.restyle(chat)
    current = config.load()
    held = current.chat if known is None else known
    changes = {
        key: getattr(chat, key)
        for key in config.ChatConfig.model_fields
        if getattr(chat, key) != getattr(held, key)
    }
    saved = current.chat.model_copy(update=changes)
    config.save(current.model_copy(update={"chat": saved}), base=current)
    was, now = current.chat.model_dump(), saved.model_dump()
    audit = AuditLog(paths.audit_file(), privacy=current.privacy)
    for key in sorted(k for k in now if now[k] != was.get(k)):
        audit.record(
            "setting_changed", setting=f"chat.{key}", was=was.get(key), to=now[key], source="chat"
        )


def _chat_settings_saver(
    opened: config.ChatConfig, followed: AgentModes | None
) -> Callable[[config.ChatConfig], None]:
    """Return the chat window's save hook: each save writes what changed since the one before."""
    known = [opened]

    def save(chat: config.ChatConfig) -> None:
        _save_chat_settings(chat, followed, known[0])
        known[0] = chat  # only once it is saved, so a failed save is tried again with the next

    return save


def _screenshot_folders(home: Path, env: Mapping[str, str]) -> tuple[Path, ...]:
    """Return where Omarchy saves screenshots (its setting first), then the Pictures folder."""
    return screenshot_folders(home, env)


def _chat_prompt(chat: config.ChatConfig) -> str:
    """Render the chat's instructions for these settings, in the mode Jarvis is in now."""
    mode = modes.current()
    cfg = modes.effective(config.load().model_copy(update={"chat": chat}), mode)
    registry = offered_registry(
        cfg,
        spotify_operations(cfg),
        "chat",
        coding=mode == "coding",
        via="chat",
        can_switch=True,
    )
    return system_prompt(cfg, "chat", coding=mode == "coding", registry=registry)


def _claim_stdio() -> tuple[TextIO, TextIO]:
    """Return the protocol's input and output, and leave nothing else on those two descriptors.

    The protocol keeps private copies of standard input and output. Descriptor 0 then reads
    nothing and descriptor 1 is the error output, so a program a tool starts can neither take
    protocol lines nor write into the protocol.
    """
    source = os.fdopen(os.dup(0), "r", encoding="utf-8", errors="replace", newline="\n")
    out = os.fdopen(os.dup(1), "w", encoding="utf-8", newline="\n")
    sys.stdout.flush()
    nothing = os.open(os.devnull, os.O_RDONLY)
    os.dup2(nothing, 0)
    os.close(nothing)
    os.dup2(2, 1)
    return source, out


class _CodingFirst:
    """Puts the model server on the coding model before a `jarvis acp --coding` request.

    Once is enough while the server stays in coding mode; a request that finds it moved to
    another mode (`jarvis model normal`, coding mode's idle return) switches it back first, or
    answers with why it cannot, so no request is answered by the wrong model.
    """

    def __init__(self) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._ready: config.Config | None = None

    def ready(self, hooks: Hooks) -> tuple[config.Config | None, str]:
        """Return the config ready to use and any line from the first switch."""
        with self._lock:
            if hooks.cancelled():
                return self._ready, ""
            if self._ready is not None:
                state = modes.read_state()
                # Without a model of its own, coding mode leaves the server as it is.
                if not modes.own_model(self._ready) or (
                    state.mode == "coding" and state.pending is None
                ):
                    return self._ready, ""
                self._ready = None  # the server was moved off the coding model since
            cfg = config.load()
            if not modes.own_model(cfg):
                self._ready = cfg
                return cfg, ""
            hooks.waking()
            if hooks.cancelled():
                return None, ""
            # The same switch as the chat's /model coding, for the owner; nothing is said aloud.
            line = switch_model(
                cfg, "coding", lambda _line: None, "acp", only_if=lambda: not hooks.cancelled()
            )
            if hooks.cancelled():
                return None, ""
            if line.startswith(("Now in", "Already in")):
                self._ready = cfg
            return self._ready, line


def acp_models(cfg: config.Config, *, coding_first: bool) -> list[acp.ModelChoice]:
    """Return Jarvis's modes as a coding app lists them: model, what it is for, starting effort.

    The title is the model's short name (`modes.model_titles`), which an app's model menu shows
    whole; the description is the mode's purpose.
    """
    titles = modes.model_titles(cfg)
    choices = [
        acp.ModelChoice(
            mode, titles[mode], modes.PURPOSE[mode], modes.effective(cfg, mode).chat.thinking
        )
        for mode in modes.MODES
        if not (mode == "coding" and paths.profile() == paths.SANDBOX)  # ADR 0043
    ]
    return sorted(choices, key=lambda choice: choice.id != "coding") if coding_first else choices


def shown_effort(agent: Agent | None) -> Callable[[str, config.ChatConfig], str]:
    """Return how the chat's footer learns the effort the next request in a mode starts at.

    The agent's own while it is in that mode (an `/effort` there included); else the mode's
    effective config with the chat's settings `chat`, as the agent is built when it switches.
    """

    def effort(mode: str, chat: config.ChatConfig) -> str:
        own = agent.thinking_effort(mode) if agent is not None else None
        if own is not None:
            return own
        known: modes.Mode = "coding" if mode == "coding" else "normal"
        return modes.effective(config.load().model_copy(update={"chat": chat}), known).chat.thinking

    return effort


def model_choices() -> dict[str, tuple[str, str]]:
    """Return each mode's model name and purpose for the chat's `/model` menu.

    Empty, so the menu offers the modes alone, while the config cannot be read.
    """
    try:
        cfg = config.load()
    except config.ConfigError, OSError, ValueError, RecursionError:
        return {}  # typing a command must not end the chat, whatever the file holds
    return {
        mode: (modes.list_name(cfg, mode), modes.PURPOSE[mode])
        for mode in modes.MODES
        if not (mode == "coding" and paths.profile() == paths.SANDBOX)  # ADR 0043
    }


def _at_effort(section: config.ChatConfig, level: str) -> config.ChatConfig:
    """Return `section` thinking at `level`, its ceiling raised to it when lower (as `/effort`)."""
    effort = cast("config.Effort", level)
    ceiling = section.thinking_max
    if config.EFFORTS.index(ceiling) < config.EFFORTS.index(effort):
        ceiling = effort
    return section.model_copy(update={"thinking": effort, "thinking_max": ceiling})


class _NormalSession:
    """A `jarvis acp` session's agent in the normal mode, which follows the owner's mode."""

    def __init__(self, cfg: config.Config, session_id: str) -> None:
        super().__init__()
        self._section = cfg.chat
        jarvis = build(cfg, via="acp", session=session_id, units=StrataUnits())
        self._agent, self._todos = jarvis.agent, jarvis.todos

    def follow_plan(self, listener: Callable[[tuple[Todo, ...]], None]) -> None:
        """Call `listener` with the todo list after every change."""
        if self._todos is not None:
            self._todos.subscribe(listener)

    def handle(self, text: str, hooks: Hooks, *, pictures: Sequence[Picture] = ()) -> str:
        """Answer `text`."""
        return self._agent.handle(text, hooks, pictures=pictures)

    def set_effort(self, level: str) -> None:
        """Think at `level` from the next request on."""
        self._agent.set_thinking(_at_effort(self._section, level))

    def set_folder(self, folder: str) -> None:
        """Tell the model the session's project folder."""
        self._agent.set_folder(folder)

    def save(self, path: Path) -> None:
        """Keep the conversation in `path`."""
        self._agent.memory.save(path)

    def load(self, path: Path) -> bool:
        """Go on from the conversation kept in `path`."""
        return self._agent.memory.load(path)

    def history(self) -> list[tuple[str, str]]:
        """Return the remembered turns as (request, reply)."""
        return [(turn.request, turn.reply) for turn in self._agent.memory.turns]

    def forget(self) -> None:
        """Start the conversation afresh (`/clear`)."""
        self._agent.forget()


class _CodingSession:
    """An agent whose first request waits for the coding model, and says how that went."""

    def __init__(self, cfg: config.Config, session_id: str, first: _CodingFirst) -> None:
        super().__init__()
        self._config: config.Config = cfg
        self._session_id = session_id
        jarvis = build(cfg, via="acp", session=session_id, mode="coding")
        self._agent, self._todos = jarvis.agent, jarvis.todos
        self._plan_listeners: list[Callable[[tuple[Todo, ...]], None]] = []
        self._first = first
        self._effort = ""  # the effort the session chose, kept across a new agent
        self._folder = ""  # the session's project folder, kept across a new agent the same way

    def follow_plan(self, listener: Callable[[tuple[Todo, ...]], None]) -> None:
        """Call `listener` with the todo list after every change, a new agent's list too."""
        self._plan_listeners.append(listener)
        if self._todos is not None:
            self._todos.subscribe(listener)

    def set_effort(self, level: str) -> None:
        """Think at `level` from the next request on."""
        self._effort = level
        self._agent.set_thinking(_at_effort(modes.effective(self._config, "coding").chat, level))

    def set_folder(self, folder: str) -> None:
        """Tell the model the session's project folder."""
        self._folder = folder
        self._agent.set_folder(folder)

    def save(self, path: Path) -> None:
        """Keep the conversation in `path`."""
        self._agent.memory.save(path)

    def load(self, path: Path) -> bool:
        """Go on from the conversation kept in `path`."""
        return self._agent.memory.load(path)

    def history(self) -> list[tuple[str, str]]:
        """Return the remembered turns as (request, reply)."""
        return [(turn.request, turn.reply) for turn in self._agent.memory.turns]

    def forget(self) -> None:
        """Start the conversation afresh (`/clear`)."""
        self._agent.forget()

    def handle(self, text: str, hooks: Hooks, *, pictures: Sequence[Picture] = ()) -> str:
        """Answer `text` on the coding model; a switch that failed is the answer instead."""
        cfg, line = self._first.ready(hooks)
        if cfg is None or hooks.cancelled():
            return line
        if cfg != self._config:
            try:
                jarvis = build(cfg, via="acp", session=self._session_id, mode="coding")
            except SetupError as exc:
                return str(exc)
            agent = jarvis.agent
            agent.memory.adopt(self._agent.memory)  # a reopened session's talk is kept
            self._agent, self._config = agent, cfg
            self._todos = jarvis.todos
            if self._todos is not None:
                for listener in self._plan_listeners:
                    self._todos.subscribe(listener)
            if self._effort:
                self.set_effort(self._effort)
            if self._folder:
                self._agent.set_folder(self._folder)
        if line and hooks.draft is not None:
            hooks.draft(line)
        if hooks.cancelled():
            return ""
        return self._agent.handle(text, hooks, pictures=pictures)


def cmd_acp(args: argparse.Namespace) -> int:
    """Speak the Agent Client Protocol on standard input and output, for a coding app."""
    cfg = load_config()
    setup_logging("acp")
    first = _CodingFirst()
    coding = paths.profile() != paths.SANDBOX  # the sandbox takes none (ADR 0043)
    default: modes.Mode = "coding" if args.coding and coding else "normal"

    def make(session_id: str, model: str = "") -> acp.AgentSession:
        try:
            if (model or default) == "coding" and coding:
                return _CodingSession(cfg, session_id, first)
            return _NormalSession(cfg, session_id)
        except SetupError as exc:
            raise acp.StartError(str(exc)) from exc

    # Also made when nothing is pushed: it tells a forged message from a real one.
    pusher = t3push.T3Push(cfg.acp.t3_command, cfg.acp.t3_provider, enabled=cfg.acp.push_to_t3)
    if problem := pusher.missing_problem():
        log.warning("%s", problem)  # once, here; announcements then skip the push quietly
    source, out = _claim_stdio()
    return acp.serve(
        source,
        out,
        make,
        version=__version__,
        follow=control.subscribe,
        pusher=pusher,
        record=AuditLog(paths.audit_file(), tags={"via": "acp"}, privacy=cfg.privacy).record,
        models=acp_models(cfg, coding_first=args.coding and coding),
        store=_acp_store(cfg.chat.archive_keep),
    )


def _acp_store(keep: int) -> Path | None:
    """Return the folder T3 Code's sessions are kept in; None when `chat.archive_keep` is 0.

    With 0, the sessions an earlier setting kept are deleted, as the chat's archive is.
    """
    store = paths.acp_sessions_dir()
    if keep:
        return store
    try:
        gone = acpstore.forget_kept(store)
    except OSError as exc:
        log.warning("the kept T3 Code sessions could not be deleted: %s", exc)
    else:
        if gone:
            log.info("deleted %d kept T3 Code sessions: chat.archive_keep is 0", gone)
    return None


def _export_folder(cfg: config.Config) -> Path:
    """Where the chat saves an exported conversation: the workspace, else ~/Documents or home."""
    folder = workspace_path(cfg.files, Path.home())
    if not workspace_problem(folder, create=True):
        return folder
    documents = Path.home() / "Documents"
    return documents if documents.is_dir() else Path.home()


CHAT_LOCK = "chat-window.lock"  # in the state folder


def chat_window_open() -> bool:
    """Return whether a chat window is open, without making its lock or the state folder.

    A lock that is there but cannot be opened or locked is an `OSError`.
    """
    if fcntl is None:
        return False
    lock_mod = fcntl
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(paths.state_dir() / CHAT_LOCK, flags)
    except FileNotFoundError:
        return False  # a window makes it when it opens
    try:
        lock_mod.flock(fd, lock_mod.LOCK_EX | lock_mod.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


def chat_window_lock() -> int | None:
    """Take the chat-window lock, or return None if another window holds it.

    Every window saves the one conversation file after each request, so a second would write
    over the first's. The caller closes the descriptor when the window closes.

    Raises:
        OSError: the state directory or lock could not be opened or locked.
    """
    folder = paths.state_dir()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(folder / CHAT_LOCK, flags, 0o600)
    if fcntl is None:
        return fd
    lock_mod = fcntl
    try:
        lock_mod.flock(fd, lock_mod.LOCK_EX | lock_mod.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except OSError:
        os.close(fd)
        raise
    return fd


def cmd_chat(args: argparse.Namespace) -> int:
    """Open the chat window: typed requests, and everything Jarvis does, live."""
    if is_tester_mode():
        return _run_tester_chat_window(yolo=bool(getattr(args, "yolo", False)))
    lock = chat_window_lock()
    if lock is None:
        print("jarvis: a chat window is already open; use that one.", file=sys.stderr)
        return 1
    try:
        return _run_chat_window()
    finally:
        os.close(lock)


def _run_tester_chat_window(*, yolo: bool = False) -> int:
    """Run the chat TUI backed by the tester gateway, with `/usage` and local folder trust."""
    from jarvis.chat.app import ChatApp, Services

    folder = Path.cwd().resolve()
    cfg = load_config()
    audit = AuditLog(paths.audit_file(), privacy=cfg.privacy)
    if not ensure_folder_trusted(folder, yolo=yolo, io=TrustPrompt(audit=audit)):
        return 2
    lock = chat_window_lock()
    if lock is None:
        print("jarvis: a chat window is already open; use that one.", file=sys.stderr)
        return 1
    try:
        setup_logging("chat", stderr="none")
        session_id = secrets.token_hex(8)
        agent = None
        unavailable = ""
        usage_fn: Callable[[], list[str]] | None = None

        def _default_status() -> str:
            return "gateway not signed in"

        def _default_details() -> list[tuple[str, str]]:
            return [("jarvis", f"{__version__} (tester)")]

        status_fn: Callable[[], str] = _default_status
        details_fn: Callable[[], list[tuple[str, str]]] = _default_details
        runtime = None
        try:
            runtime = build_tester_runtime(folder, yolo=yolo, cfg=cfg)
        except TesterNotSignedInError as exc:
            unavailable = str(exc)
        if runtime is not None:
            agent = runtime.agent
            active = runtime

            def _usage() -> list[str]:
                return tester_usage_lines(active.session)

            def _status() -> str:
                return tester_status_lines(active.session, active.model)[0]

            def _details() -> list[tuple[str, str]]:
                return tester_status_lines(active.session, active.model)[1]

            usage_fn = _usage
            status_fn = _status
            details_fn = _details
        project_line = chat_project.ProjectLine(folder)
        chat_services = Services(
            status=status_fn,
            details=details_fn,
            usage=usage_fn,
            project=project_line.read,
            close_project=project_line.close,
            history=InputHistory(paths.chat_history_file(), cfg.chat.history_size),
            archive=_chat_archive(cfg.chat.archive_keep, cfg.privacy.keep_days),
            export_dir=_export_folder(cfg),
            twelve_hour=cfg.clock.twelve_hour,
        )
        window = ChatApp(
            AuditTail(paths.audit_file()),
            agent,
            unavailable=unavailable,
            name=cfg.persona.name,
            settings=cfg.chat,
            services=chat_services,
            session_id=session_id,
        )
        window.run()
        return 0
    finally:
        os.close(lock)


def _run_chat_window() -> int:
    """Run the chat and its spoken handoff listener with its conversation locked."""
    from jarvis.chat.app import ChatApp, Services

    setup_logging("chat", stderr="none")  # the window draws on the terminal: no log lines there
    cfg = load_config()
    session_id = secrets.token_hex(8)
    agent = None
    followed = None
    todos = questions = None
    unavailable = ""
    pictures = reads_pictures(cfg)
    try:
        built = build(cfg, via="chat", session=session_id, units=StrataUnits())
        agent, followed = built.agent, built.modes
        todos, questions = built.todos, built.questions
        if cfg.strata.mode == "remote":
            pictures = built.pictures
    except SetupError as exc:
        unavailable = str(exc)
    project_line = chat_project.ProjectLine(Path.cwd())
    services = Services(
        status=lambda: _chat_status(cfg),
        details=lambda: _chat_details(cfg),
        stats=Sampler().sample,
        temperature_unit=cfg.weather.temperature_unit,
        save_settings=_chat_settings_saver(cfg.chat, followed),
        system_prompt=_chat_prompt,
        tools=lambda: all_tool_settings(config.load()),
        next_tool_setting=next_tool_setting,
        # The config as it is now: `jarvis setup` or /config may have changed coding mode since.
        model_report=lambda: model_report(config.load()),
        switch_model=lambda to, say, only_if: switch_model(
            config.load(), to, say, "chat", only_if=only_if
        ),
        model_choices=model_choices,
        mode=lambda: str(modes.current()),
        effort=shown_effort(agent),
        project=project_line.read,
        close_project=project_line.close,
        shared=shared_settings,
        set_shared=set_shared,
        apply=_apply_from_chat,
        history=InputHistory(paths.chat_history_file(), cfg.chat.history_size),
        archive=_chat_archive(cfg.chat.archive_keep, cfg.privacy.keep_days),
        export_dir=_export_folder(cfg),
        paste=clipboard.read,
        pictures=pictures,
        show_voice=cfg.channels.shared,
        screenshots=_screenshot_folders(Path.home(), os.environ),
        shown=chat_pictures(),
        twelve_hour=cfg.clock.twelve_hour,
        announcements=control.subscribe,
        sing=control.hand_over_song,
        sing_stops=control.song_stops,
        todos=todos,
        questions=questions,
    )
    window = ChatApp(
        AuditTail(paths.audit_file()),
        agent,
        unavailable=unavailable,
        name=cfg.persona.name,
        settings=cfg.chat,
        services=services,
        session_id=session_id,
    )
    audit = AuditLog(
        paths.audit_file(), tags={"via": "chat", "session": session_id}, privacy=cfg.privacy
    )

    def take(words: str) -> handoff.State:
        # Written first: the request it starts follows it in the log, marked as spoken.
        audit.record("chat_handoff_received", text=words)
        state = window.take_handoff(words)
        audit.record("chat_handoff_placed", state=state.value)
        return state

    listener = handoff.ChatListener(
        session_id, take, refused=lambda why: audit.record("chat_handoff_refused", reason=why)
    )
    try:
        listener.start()  # the voice service hands spoken instructions over here
    except OSError as exc:
        log.warning("the chat cannot take spoken hand-offs: %s", exc)
    try:
        window.run()
    finally:
        listener.close()
    return 0
