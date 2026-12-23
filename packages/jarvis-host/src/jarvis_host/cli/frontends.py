"""Direct local-Strata host front ends: `jarvisctl -p` (one-shot) and `jarvisctl acp`."""

from __future__ import annotations

import logging
import os
import secrets
import sys
import threading
from typing import TYPE_CHECKING, TextIO, cast

from jarvis import __version__, config, contract, paths
from jarvis.agent import Hooks
from jarvis.audit import AuditLog
from jarvis_host import acp, acpstore, control, modes, t3push
from jarvis_host.app import SetupError, build
from jarvis_host.cli.common import load_config
from jarvis_host.cli.status import switch_model
from jarvis_host.cli.units import StrataUnits
from jarvis_host.logsetup import log_start, setup_logging
from jarvis_host.settingscheck import compare_in_background

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from jarvis.pictures import Picture
    from jarvis.todos import Todo

log = logging.getLogger(__name__)

_PRINT: dict[str, str] = contract.jarvisctl()["print"]


def _read_prompt(prompt_arg: str) -> str:
    """Combine `-p` prompt text with piped stdin when stdin is not a TTY."""
    piped = ""
    if not sys.stdin.isatty():
        piped = sys.stdin.read().strip()
    given = prompt_arg.strip()
    if given and piped:
        return f"{given}\n\n{piped}"
    return given or piped


def cmd_print(prompt_arg: str) -> int:
    """Answer one typed request directly against local Strata (`jarvisctl -p`)."""
    text = _read_prompt(prompt_arg)
    if not text:
        print(f"jarvisctl: {_PRINT['no_words']}", file=sys.stderr)
        return 2
    setup_logging("print", stderr="warnings")
    try:
        jarvis = build(
            load_config(),
            via="ask",
            session=secrets.token_hex(8),
            units=StrataUnits(),
            model_off=StrataUnits.turned_off,
        )
    except SetupError as exc:
        print(f"jarvisctl: {exc}", file=sys.stderr)
        return 2
    progress = (
        acp.Pace(lambda line: print(line, file=sys.stderr)).heard if sys.stderr.isatty() else None
    )
    reply = jarvis.agent.handle(
        text,
        Hooks(waking=lambda: print(_PRINT["waking"], file=sys.stderr), progress=progress),
    )
    print(reply)
    return 0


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
    """Puts the model server on the coding model before a `jarvisctl acp --coding` request."""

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
                if not modes.own_model(self._ready) or (
                    state.mode == "coding" and state.pending is None
                ):
                    return self._ready, ""
                self._ready = None
            cfg = config.load()
            if not modes.own_model(cfg):
                self._ready = cfg
                return cfg, ""
            hooks.waking()
            if hooks.cancelled():
                return None, ""
            line = switch_model(
                cfg, "coding", lambda _line: None, "acp", only_if=lambda: not hooks.cancelled()
            )
            if hooks.cancelled():
                return None, ""
            if line.startswith(("Now in", "Already in")):
                self._ready = cfg
            return self._ready, line


def acp_models(cfg: config.Config, *, coding_first: bool) -> list[acp.ModelChoice]:
    """Return Jarvis's modes as a coding app lists them: model, what it is for, starting effort."""
    titles = modes.model_titles(cfg)
    choices = [
        acp.ModelChoice(
            mode, titles[mode], modes.PURPOSE[mode], modes.effective(cfg, mode).chat.thinking
        )
        for mode in modes.MODES
        if not (mode == "coding" and paths.profile() == paths.SANDBOX)  # ADR 0043
    ]
    return sorted(choices, key=lambda choice: choice.id != "coding") if coding_first else choices


def _at_effort(section: config.ChatConfig, level: str) -> config.ChatConfig:
    """Return `section` thinking at `level`, its ceiling raised to it when lower."""
    effort = cast("config.Effort", level)
    ceiling = section.thinking_max
    if config.EFFORTS.index(ceiling) < config.EFFORTS.index(effort):
        ceiling = effort
    return section.model_copy(update={"thinking": effort, "thinking_max": ceiling})


class _NormalSession:
    """A `jarvisctl acp` session's agent in the normal mode, which follows the owner's mode."""

    def __init__(self, cfg: config.Config, session_id: str) -> None:
        super().__init__()
        self._section = cfg.chat
        jarvis = build(
            cfg,
            via="acp",
            session=session_id,
            units=StrataUnits(),
            model_off=StrataUnits.turned_off,
        )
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
        jarvis = build(
            cfg, via="acp", session=session_id, mode="coding", model_off=StrataUnits.turned_off
        )
        self._agent, self._todos = jarvis.agent, jarvis.todos
        self._plan_listeners: list[Callable[[tuple[Todo, ...]], None]] = []
        self._first = first
        self._effort = ""
        self._folder = ""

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
                jarvis = build(
                    cfg,
                    via="acp",
                    session=self._session_id,
                    mode="coding",
                    model_off=StrataUnits.turned_off,
                )
            except SetupError as exc:
                return str(exc)
            agent = jarvis.agent
            agent.memory.adopt(self._agent.memory)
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


def acp_session(
    cfg: config.Config, session_id: str, coding: _CodingFirst | None
) -> acp.AgentSession:
    """Return a conversation of an editor: in Normal, or in Coding once `coding` made it ready."""
    if coding is None:
        return _NormalSession(cfg, session_id)
    return _CodingSession(cfg, session_id, coding)


def cmd_acp(args: argparse.Namespace) -> int:
    """Speak the Agent Client Protocol on standard input and output, directly on local Strata."""
    cfg = load_config()
    setup_logging("acp")
    log_start()
    compare_in_background()
    first = _CodingFirst()
    coding = paths.profile() != paths.SANDBOX
    default: modes.Mode = "coding" if args.coding and coding else "normal"

    def make(session_id: str, model: str = "") -> acp.AgentSession:
        try:
            in_coding = (model or default) == "coding" and coding
            return acp_session(cfg, session_id, first if in_coding else None)
        except SetupError as exc:
            raise acp.StartError(str(exc)) from exc

    pusher = t3push.T3Push(cfg.acp.t3_command, cfg.acp.t3_provider, enabled=cfg.acp.push_to_t3)
    if problem := pusher.missing_problem():
        log.warning("%s", problem)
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
    """Return the folder T3 Code's sessions are kept in; None when `chat.archive_keep` is 0."""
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
