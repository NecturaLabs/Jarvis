"""Answer Jarvis Web's requests with the Rust engine in place of the Python worker (ADR 0073).

`[webchat] engine` says which of the two answers, for everyone or for one account. `EngineSandbox`
takes the place of `Sandbox` in the chat service and decides for each request: a request a
restart cut goes on with the program that began it, any other with the one the settings name. A
request never changes from one to the other while it runs.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Final

from jarvis import config
from jarvis.audit import AuditLog
from jarvis.model import ModelCancelledError, ModelError
from jarvis.operations import Request
from jarvis.policy import Origin
from jarvis.transcript import Transcript
from jarvis_host.webchat.chat import state_folder, transcript_folder
from jarvis_host.webchat.engine_chat import chat_data
from jarvis_host.webchat.engine_model import ModelCalls
from jarvis_host.webchat.engine_network import CommandNetwork
from jarvis_host.webchat.engine_sandbox import prepared
from jarvis_host.webchat.engine_turn import LONGEST_LINE, EngineLines, Kept
from jarvis_host.webchat.front import unusable
from jarvis_host.webchat.sandbox import (
    WRITE_S,
    Sandbox,
    WorkerEvents,
    ended,
    open_sandbox,
    read_reply,
    write_within,
)
from jarvis_host.webchat.turns import TurnRelay
from jarvis_host.webchat.wire import ENGINE_CHECKPOINT
from jarvis_host.webchat.workspaces import WorkspaceError

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from jarvis.config_webchat import WebchatConfig
    from jarvis.model import StrataModel
    from jarvis.pictures import Picture
    from jarvis_host.webchat.sandbox import Process
    from jarvis_host.webchat.steering import Steering
    from jarvis_host.webchat.store import Message
    from jarvis_host.webchat.turns import Turns
    from jarvis_host.webchat.web_state import WebTurn
    from jarvis_host.webchat.workspaces import Workspaces

log = logging.getLogger(__name__)

PROTOCOL: Final = 1  # `VERSION` in cli-rs/process/src/messages.rs
BUILT = Path(__file__).parents[5] / "cli-rs" / "target" / "release" / "jarvis-engine"
STOP_S: Final = 3.0  # the engine ends its commands and says what was done
END_S: Final = 2.0
# What runs beside the workspace. Everything else the engine has is left out.
HERE: Final = (
    "calculate",
    "list_files",
    "read_file",
    "run_command",
    "search_files",
    "write_file",
    "no_action",
    "todo_write",
)


def program(settings: WebchatConfig) -> Path:
    """Return the engine to start: the one named in the settings, or the checkout's own build."""
    return Path(settings.engine_program).expanduser() if settings.engine_program else BUILT


def problem(path: Path) -> str:
    """Return why the engine at `path` cannot be used, or "" when it can."""
    return unusable(path, "jarvis-engine", ["(protocol", f"{PROTOCOL})"])


def privacy(profile: Path) -> config.PrivacyConfig:
    """Return what the profile's own settings say about its logs, as its worker reads them."""
    try:
        return config.load(profile / "config" / "jarvis" / "config.toml").privacy
    except config.ConfigError, OSError:
        return config.PrivacyConfig()


def timezone() -> str:
    """Return the name of this PC's time zone: the sandbox's own clock is in UTC."""
    with contextlib.suppress(OSError, ValueError):
        return str(Path("/etc/localtime").resolve().relative_to("/usr/share/zoneinfo"))
    return "UTC"


@dataclass(frozen=True, slots=True)
class EngineSandbox:
    """Answers with the engine or, by the settings, with the Python worker of `python`."""

    python: Sandbox
    program: Path
    engine: str = "rust"  # what answers a profile, or "python"
    others: frozenset[str] = frozenset()  # the profiles the other one answers

    @property
    def workspaces(self) -> Workspaces:
        """The workspaces of the profiles, as the chat service asks for them."""
        return self.python.workspaces

    def reply(  # ruff: ignore[too-many-parameters] - one profile turn and its callbacks, as `Sandbox.reply`
        self,
        profile: Path,
        model: StrataModel,
        history: list[Message],
        words: str,
        *,
        cancelled: Callable[[], bool],
        draft: Callable[[str], None],
        session: str = "",
        vision: bool = False,
        pictures: Sequence[Picture] = (),
        stats: dict[str, object] | None = None,
        web_turn: WebTurn | None = None,
        step: Callable[[dict[str, object]], None] | None = None,
        effort: str = "",
        steering: Steering | None = None,
        steered: Callable[[int], None] | None = None,
        mode: Callable[[str], None] | None = None,
        turns: Turns | None = None,
        model_wait: Callable[[int | None], None] | None = None,
        context: Callable[[dict[str, int | bool]], None] | None = None,
        compacted: Callable[[dict[str, int]], None] | None = None,
        todos: Callable[[list[dict[str, str]]], None] | None = None,
        checkpoint: Callable[[dict[str, object]], None] | None = None,
        resume: dict[str, object] | None = None,
        window: int | None = None,
    ) -> str:
        """Run one request and return its reply. The parameters are those of `Sandbox.reply`."""
        if not self._takes(profile.name, web_turn, resume):
            return self.python.reply(
                profile, model, history, words,
                cancelled=cancelled, draft=draft, session=session, vision=vision,
                pictures=pictures, stats=stats, web_turn=web_turn, step=step, effort=effort,
                steering=steering, steered=steered, mode=mode, turns=turns,
                model_wait=model_wait, context=context, compacted=compacted, todos=todos,
                checkpoint=checkpoint, resume=resume, window=window,
            )  # fmt: skip
        events = WorkerEvents(
            draft,
            stats,
            web_turn,
            step=step,
            steering=steering,
            steered=steered,
            mode=mode,
            context=context,
            compacted=compacted,
            todos=todos,
            checkpoint=checkpoint,
        )
        run = _Run(self, profile, events, cancelled, resume)
        return run.reply(
            model,
            self._start(
                run, history, words, session=session, effort=effort, vision=vision, window=window
            ),
            turns=turns,
            model_wait=model_wait,
        )

    def _takes(
        self, profile: str, web_turn: WebTurn | None, resume: Mapping[str, object] | None
    ) -> bool:
        """Whether the engine answers. A cut request stays with the program that began it."""
        if resume is not None:
            return resume.get("version") == ENGINE_CHECKPOINT
        if web_turn is not None and web_turn.recovering:
            return False  # the engine leaves a checkpoint before anything else
        return (self.engine == "rust") != (profile in self.others)

    def _start(  # ruff: ignore[too-many-parameters] - what the request is made of
        self,
        run: _Run,
        history: list[Message],
        words: str,
        *,
        session: str,
        effort: str,
        vision: bool,
        window: int | None,
    ) -> dict[str, object]:
        """Return the `start` message of a request."""
        limits = self.python.limits
        turn = run.events.web_turn
        prior = turn.prior_summary if turn is not None else None
        run.window = window or config.Config().strata.context
        run.session, run.words = session, words
        folded = prior.get("folded") if isinstance(prior, dict) else 0
        unfolded = history[folded * 2 :] if type(folded) is int and folded > 0 else history
        budgets = {**limits.chat, **{k: v for k, v in limits.coding.items() if v is not None}}
        return {
            "type": "start",
            "request": run.id,
            "session": session or run.id,
            "parts": [{"text": words, "origin": "user"}],
            "tools": [{"name": name, "runs": "here"} for name in HERE],
            "mode": "yolo",
            "effort": effort if effort in config.EFFORTS else "high",
            "window": run.window,
            "vision": vision,
            "abilities": {
                "channel": "web",
                "os": "Linux",
                "outside": Origin.WEB.value,
                "unattended": True,
                "waits": True,
                "streams": True,
                "activity": True,
                "checkpoints": True,
            },
            "limits": {
                **_whole(budgets, "reply_tokens", "thinking_tokens", "thinking_raised_tokens"),
                **_whole(budgets, "max_steps", "max_tool_calls", "memory_tokens", "max_seconds"),
                **_whole(
                    {"compact_percent": budgets.get("auto_compact_percent")}, "compact_percent"
                ),
                "command_seconds": limits.shell_s,
            },
            "chat": {"data": chat_data(unfolded, prior), "meta": {}},
            "timezone": timezone(),
            **run.resumed(),
        }


def _whole(budgets: Mapping[str, object], *names: str) -> dict[str, int]:
    """Return the budgets that are set, as the whole numbers the engine reads."""
    found = {name: budgets.get(name) for name in names}
    return {
        name: int(value)
        for name, value in found.items()
        if isinstance(value, int | float) and not isinstance(value, bool) and value > 0
    }


@dataclass(slots=True)
class _Run:
    """One request on the engine: its process, its line and what is left when it ends."""

    sandbox: EngineSandbox
    profile: Path
    events: WorkerEvents
    cancelled: Callable[[], bool]
    resume: dict[str, object] | None
    id: str = field(default_factory=lambda: os.urandom(16).hex())
    window: int = 0
    session: str = ""
    words: str = ""
    process: Process | None = None
    _writing: threading.Lock = field(default_factory=threading.Lock)

    def __post_init__(self) -> None:
        if self.events.web_turn is not None and self.events.web_turn.run_id:
            self.id = self.events.web_turn.run_id

    @property
    def steers(self) -> list[str]:
        """The words added to a request before a restart cut it, which the engine had taken."""
        kept = (self.resume or {}).get("steers")
        return [w for w in kept if isinstance(w, str)] if isinstance(kept, list) else []

    def resumed(self) -> dict[str, object]:
        """Return `start.resume` for a request a restart cut, else nothing."""
        if self.resume is None or self.resume.get("state") is None:
            return {}
        return {
            "resume": {
                "checkpoint": self.resume.get("state"),
                "finished": self.resume.get("finished", {}),
                "steers": self.steers,
            }
        }

    def write(self, message: Mapping[str, object]) -> None:
        """Send one line; an engine that does not read its input is ended."""
        process = self.process
        if process is None or process.stdin is None:
            return
        line = json.dumps(message, ensure_ascii=False).encode() + b"\n"
        with self._writing, contextlib.suppress(OSError, ValueError):
            if not write_within(process.stdin.fileno(), line, WRITE_S):
                process.kill()

    def answer(self, message: Mapping[str, object]) -> None:
        """Send one line of this request."""
        self.write({"request": self.id, **message})

    def reply(
        self,
        model: StrataModel,
        start: dict[str, object],
        *,
        turns: Turns | None,
        model_wait: Callable[[int | None], None] | None,
    ) -> str:
        """Start the engine, answer it until the reply, and leave nothing running.

        Raises:
            WorkspaceError: the sandbox could not be made.
        """
        workspace = self.sandbox.python.workspaces.mount(self.profile.name)
        request = Request(foreign=False, typed=self.words, steered=self.steers)
        kept = Kept(
            Transcript(transcript_folder(self.profile), "web"),
            AuditLog(
                state_folder(self.profile) / "audit.jsonl",
                tags={"via": "web"},
                privacy=privacy(self.profile),
            ),
            self.session,
        )
        with (
            prepared(self.sandbox.program, self.profile, workspace) as ready,
            CommandNetwork(ready.shared, request),
            open_sandbox(ready.command, ready.keep) as process,
        ):
            if process.stdin is None or process.stdout is None:
                raise WorkspaceError
            self.process = process
            os.set_blocking(process.stdin.fileno(), False)
            calls = ModelCalls(
                replace(model, pin_prefix=False, on_answer=None), lambda: relay, self.answer
            )
            relay = TurnRelay(turns, lambda _go: calls.begin(), waiting=model_wait)
            self.events.relay = relay
            lines = EngineLines(
                self.id,
                self.events,
                calls,
                request,
                kept,
                self.write,
                self.cancelled,
                self.window,
                steering=self.events.steering,
                steers=self.steers,
            )
            if self.resume is None:
                origin = Origin.OWNER_SPEECH.value
                kept.transcript.user(self.session, self.words, origin=origin, words=self.words)
            lines.begin(self.resume)
            began = time.monotonic()
            self.write({"type": "hello", "versions": [PROTOCOL]})
            self.write(start)
            try:
                reply = self._read(process, lines, relay)
            finally:
                calls.close()
                relay.close()
                self._end(process)
            kept.transcript.reply(self.session, reply, seconds=time.monotonic() - began)
            return reply

    def _read(self, process: Process, lines: EngineLines, relay: TurnRelay) -> str:
        def tick() -> None:
            lines.tick()
            relay.tick()

        fd = process.stdout.fileno() if process.stdout is not None else -1
        limit = self.sandbox.python.limits.worker_s()
        try:
            return read_reply(
                fd, self.cancelled, lines, timeout=limit, feed=tick, longest=LONGEST_LINE
            )
        except ModelCancelledError:
            if not lines.outcome:
                self._stop(fd, lines)
            raise

    def _stop(self, fd: int, lines: EngineLines) -> None:
        """Have the engine end its commands and take what it says was done."""
        self.write({"type": "stop", "request": self.id})
        lines.stopping = True
        with contextlib.suppress(ModelError, WorkspaceError):
            read_reply(fd, lambda: False, lines, timeout=STOP_S, longest=LONGEST_LINE)

    def _end(self, process: Process) -> None:
        """End the engine and with it, by its sandbox, every command it started."""
        with self._writing, contextlib.suppress(OSError, ValueError):
            if process.stdin is not None:
                process.stdin.close()
        ended(process, END_S)
