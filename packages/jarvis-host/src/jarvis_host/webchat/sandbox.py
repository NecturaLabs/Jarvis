"""Run one browser turn with only its profile and workspace mounted."""

import base64
import json
import logging
import math
import os
import re
import select
import shutil
import subprocess
import sys
import threading
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

import jarvis
from jarvis import config, contract, logfiles
from jarvis.logline import event, ms_since
from jarvis.model import ModelCancelledError, ModelError
from jarvis_host.childlog import ChildLog
from jarvis_host.hostprogram import log_level
from jarvis_host.modes import MODES
from jarvis_host.services import SPEECH_UNIT
from jarvis_host.webchat.profilefiles import SHOWN, checked
from jarvis_host.webchat.reply_images import MAX_ENCODED_IMAGE, MAX_REPLY_IMAGES, clean_reply_image
from jarvis_host.webchat.shell import BWRAP, ISOLATED, SYSTEM
from jarvis_host.webchat.steps import CATEGORIES, COMPACTING, clean_operation_step
from jarvis_host.webchat.turn_memory import (
    clean_summary,
    clean_turn_memory,
    clean_work,
    sent_memory,
)
from jarvis_host.webchat.turns import TurnRelay, Turns
from jarvis_host.webchat.usage import Spent, clean_spent
from jarvis_host.webchat.usrview import view
from jarvis_host.webchat.videos import TurnVideos
from jarvis_host.webchat.web_state import clean_web_state
from jarvis_host.webchat.wire import (
    MAX_CHECKPOINT,
    clean_checkpoint,
    clean_compacted,
    clean_context,
    clean_todos,
)
from jarvis_host.webchat.workspaces import WorkspaceError

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Sequence

    from pydantic import BaseModel

    from jarvis.model import StrataModel
    from jarvis.pictures import Picture
    from jarvis_host.webchat.steering import Steering
    from jarvis_host.webchat.store import Message
    from jarvis_host.webchat.videos import VideoHost
    from jarvis_host.webchat.web_state import WebTurn
    from jarvis_host.webchat.workspaces import Workspaces

log = logging.getLogger(__name__)

MAX_EVENT = 131072
MAX_IMAGE_EVENT = MAX_ENCODED_IMAGE + 8192
MAX_LINE = max(MAX_IMAGE_EVENT, MAX_CHECKPOINT + 8192)  # the longest line a worker may write
MAX_TPS = 100_000
# A long run's log is bounded by bytes, not by a count a run reaches: each kind of event has a
# generous count that only a runaway worker passes, and all of them share one byte budget.
MAX_STEP_EVENTS = 1_000_000  # calls, their outcomes and results, and thoughts
MAX_PROGRESS_EVENTS = 1_000_000  # ticks of the working line, apart from the steps
MAX_STEP_BYTES = 48 * 1024 * 1024  # all the steps and ticks one request may send on
CONTEXT_EVERY_S = 0.25  # a context estimate is sent on at most this often
_STEP_KINDS = frozenset({"tool", "tool_done", "tool_detail", "thought", "progress", "status"})
_COMPACTING = COMPACTING["memory_summarizing"]
WORKER_MARGIN_S = 120.0  # starting and stopping the worker, beyond the budgets it runs under
ALIVE_S = 60.0  # a worker that says nothing for this long (its heartbeat is every 10 s) is ended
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
WRITE_S = 10.0  # a line to the worker: one that does not read it for this long is ended
WORKER = "web-worker"  # its name in the logs
SOURCE = Path(__file__).resolve().parents[2]
TOOL_PROGRAM = "/jarvis/bin/jarvis-tools"  # inside the sandbox of `toolhost`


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

    The worker applies them over its own config (the profile's, which it can write), so the
    server's settings hold, and the server's time limit for the worker follows the longest
    budget the request may reach (`worker_s`).
    """

    chat: dict[str, float | int | str | None]
    coding: dict[str, float | int | str | None]
    shell_s: int = 300

    @classmethod
    def from_config(cls, cfg: config.Config, shell_s: int = 300) -> Limits:
        """Take the budgets from `cfg`."""
        return cls(_budgets(cfg.chat), _budgets(cfg.coding.chat), shell_s)

    def worker_s(self) -> float:
        """Bound the single Web turn by its longest configured budget and cleanup margin."""
        day = 86_400.0

        def longest(budgets: dict[str, float | int | str | None], *names: str) -> float:
            values = [budgets[name] for name in names if name in budgets]
            return max(
                (day if v is None else float(v) for v in values if not isinstance(v, str)),
                default=0.0,
            )

        return (
            max(
                longest(self.chat, "max_seconds", "thorough_seconds"),
                longest(self.coding, "max_seconds"),
            )
            + WORKER_MARGIN_S
        )

    def request(self) -> dict[str, object]:
        """Return what the worker is told (`worker.apply_limits` checks it again)."""
        return {"chat": self.chat, "coding": self.coding, "shell_s": self.shell_s}


@dataclass(frozen=True, slots=True)
class Sandbox:
    """Mount a single profile's storage and launch the normal written agent."""

    workspaces: Workspaces
    spotify_client_id: str = ""
    search_url: str = ""
    agent_browser: Path | None = None
    videos: VideoHost | None = None  # watches a video a worker asks for (`watch_video`)
    limits: Limits = field(default_factory=lambda: Limits.from_config(config.Config()))

    def reply(  # ruff: ignore[too-many-parameters, complex-structure] - one profile turn and its callbacks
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
        """Run the agent and relay its final reply after its last preview.

        `pictures` were checked and re-encoded by the server; their bytes go to the agent with
        the request, so no copy of them is written where the sandbox can reach before the
        agent's transcript keeps one. `effort` is the thinking effort the request starts at
        ("" for the config's). Words added to `steering` while it runs go to the worker as they
        come. `steered` hears how many the agent has taken.
        The worker asks `turns` for the model before each model call and gives it back after
        (None: it has the model whenever it asks); `model_wait` hears when the request waits long
        for one. `context`, `compacted`, `todos` and `checkpoint` hear what the worker reports of
        the request as it runs. A `resume` snapshot is the work of a run a restart cut, which the
        new worker goes on from. `window` is the context the model server serves (None: unknown),
        which the worker plans the request's memory with.

        Raises:
            WorkspaceError: the workspace or worker pipes are unavailable.
        """
        workspace = self.workspaces.mount(profile.name)
        prior = web_turn.prior_summary if web_turn is not None else None
        folded = (
            int(prior["folded"])
            if isinstance(prior, dict) and type(prior.get("folded")) is int and prior["folded"] > 0
            else 0
        )
        unfolded = history[folded * 2 :] if folded else history
        bias = model.logit_bias if model.bias_of is None else model.bias_of()
        request = json.dumps(
            {
                "model": model.config.model_dump(mode="json"),
                "key": model.api_key,
                "efforts": list(model.efforts.words),  # the served model's own, least first
                **({"logit_bias": dict(bias)} if bias else {}),
                "history": sent_memory(unfolded),  # with the newest kept turns (`turn_memory`)
                **({"summary": prior} if prior is not None else {}),
                "words": words,
                "shell": True,
                "sites": web_turn.sites if web_turn else [],
                "spotify": self.spotify_client_id,
                "search_url": self.search_url,
                "web_state": web_turn.previous if web_turn is not None else "",
                "web_owner": (owner := web_turn is not None and web_turn.web_owner),
                "web": owner,  # nothing judges what this worker sends (ADR 0079)
                "session": session,
                "run_id": web_turn.run_id if web_turn else "",
                "recovering": web_turn is not None and web_turn.recovering,
                "vision": vision,
                "effort": effort,
                "videos": owner and self.videos is not None and self.videos.offered(),
                "limits": self.limits.request(),
                "log_level": log_level(),
                **({"resume": resume} if resume is not None else {}),
                **({"window": window} if window is not None else {}),
                "pictures": [
                    {
                        "mime": pic.mime,
                        "data": base64.b64encode(pic.data).decode("ascii"),
                        "width": pic.width,
                        "height": pic.height,
                    }
                    for pic in pictures
                ],
            }
        ).encode()
        began = time.perf_counter()
        with (
            ChildLog(WORKER, trusted=False, labels=logfiles.current()) as said,
            subprocess.Popen(
                worker_command(
                    profile, workspace, agent_browser=find_agent_browser(self.agent_browser)
                ),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=said.fileno(),
            ) as process,
        ):
            said.started(process.pid)
            if process.stdin is None or process.stdout is None:
                raise WorkspaceError
            stdin = process.stdin
            writing = threading.Lock()  # steered words and a video's answer, never interleaved
            os.set_blocking(stdin.fileno(), False)

            def write(lines: bytes) -> None:
                with writing, suppress(OSError, ValueError):  # the worker or its input has ended
                    if not write_within(stdin.fileno(), lines, WRITE_S):
                        process.kill()  # a worker that stops reading its input is ended

            def feed() -> None:
                if steering is None:
                    return
                if words := steering.pending():  # an ended worker's words were not taken
                    write(b"".join(json.dumps({"steer": w}).encode() + b"\n" for w in words))

            videos = (
                TurnVideos(self.videos, workspace, write, cancelled)
                if self.videos is not None
                else None
            )
            relay = TurnRelay(turns, write, waiting=model_wait)

            def tick() -> None:
                feed()
                relay.tick()

            try:
                # The request is one line; the input stays open for the words added while it runs.
                write(request + b"\n")
                return read_reply(
                    process.stdout.fileno(),
                    cancelled,
                    WorkerEvents(
                        draft,
                        stats,
                        web_turn,
                        step=step,
                        steering=steering,
                        steered=steered,
                        videos=videos,
                        mode=mode,
                        relay=relay,
                        context=context,
                        compacted=compacted,
                        todos=todos,
                        checkpoint=checkpoint,
                    ),
                    timeout=self.limits.worker_s(),
                    feed=tick,
                )
            finally:
                relay.close()  # a worker that ended holding the model's turn gives it back
                if videos is not None:
                    videos.end()
                if process.poll() is None:  # ended first, so a write still waiting fails at once
                    try:
                        process.wait(timeout=0.2)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                with writing, suppress(OSError):
                    stdin.close()
                event(
                    log,
                    "sandbox.ended",
                    "The sandbox of a message ended",
                    exit=process.returncode,
                    duration_ms=ms_since(began),
                )


type Process = subprocess.Popen[bytes]


def open_sandbox(command: list[str], said: ChildLog, keep: Sequence[int] = ()) -> Process:
    """Start a sandbox whose input and output this server holds.

    `said` takes its log lines, and `keep` are its open files.

    Raises:
        OSError: it could not be started.
    """
    try:
        process = subprocess.Popen(
            command,
            pass_fds=tuple(keep),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=said.fileno(),
        )
    except OSError:
        said.close()
        raise
    said.started(process.pid)
    return process


def ended(process: Process, seconds: float) -> None:
    """Wait for a sandbox to end; one that takes longer than `seconds` is ended."""
    try:
        process.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


@contextmanager
def speech_wanted(cfg: config.Config) -> Generator[None]:
    """Have systemd keep the speech process up during the block, however this server was started.

    Its unit runs only while another wants it, so a scope of this server's own does. The `cat` in
    it waits, using no processor time, for a pipe that closes when this server ends, killed or not.
    Without the setting, its unit or systemd nothing happens, as when the process is down.
    """
    if not cfg.audio.speech_process:
        yield
        return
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
    keep = ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
    environment = {key: os.environ[key] for key in keep if key in os.environ}
    try:
        held = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, env=environment
        )
    except OSError as exc:
        log.warning("the speech process was not asked for: %s", exc)
        yield
        return
    with held:  # closes the pipe and waits
        yield


def worker_command(
    profile: Path,
    workspace: Path,
    *,
    agent_browser: Path | None = None,
    module: str = "jarvis_host.webchat.worker",
    tool_program: Path | None = None,
) -> list[str]:
    """Return the command that starts one turn's worker in its own scope and sandbox.

    `module` is the program: the worker, or `toolhost` beside the Rust engine. Only `toolhost` is
    given the `tool_program`: beside it no command of the user runs.

    Of the profile it sees the folders in `SHOWN`, each mounted by itself, so it cannot put a link
    in place of one for this server to follow.

    Raises:
        WorkspaceError: the shared files lead to a folder that is not `contracts`, or a folder of
            the profile is a link.
    """
    # The worker sees this whole folder. A link that leads elsewhere must not show it another one.
    if contract.FOLDER.name != "contracts":
        msg = f"{contract.FOLDER} is not the contracts folder"
        raise WorkspaceError(msg)
    shown = {name: checked(profile, profile / name) for name in SHOWN}
    resolver = Path("/etc/resolv.conf").resolve()
    browser_binds = (
        ("--ro-bind", str(agent_browser), "/jarvis/bin/agent-browser")
        if agent_browser is not None
        else ()
    )
    program_binds = (
        ("--ro-bind", str(tool_program), TOOL_PROGRAM) if tool_program is not None else ()
    )
    worker_path = "/jarvis/bin:/usr/bin" if agent_browser is not None else "/usr/bin"
    return [
        "/usr/bin/systemd-run",
        "--user",
        "--scope",
        "--quiet",
        "--collect",
        "--expand-environment=no",
        "-p",
        "MemoryMax=4G",  # the headless browser alone took 1.7 GiB reading news sites (2026-12-09)
        "-p",
        "MemorySwapMax=0",
        "-p",
        # The worker, its look-ups, the headless browser (about 340 tasks loading a page) and the
        # browser's proxy, a thread for each connection. No CPU quota: the run uses the cores it
        # needs, as the voice service does.
        "TasksMax=1024",
        "--",
        BWRAP,
        *ISOLATED,
        "--share-net",
        *SYSTEM,
        *view(),
        "--hostname",
        "jarvis-profile",
        "--ro-bind",
        str(SOURCE),
        "/jarvis/src",
        "--ro-bind",
        str(Path(jarvis.__file__).resolve().parents[1]),
        "/jarvis/packages/jarvis/src",
        # The package's links into `contracts/` hold where both keep their places in the checkout.
        "--ro-bind",
        str(contract.FOLDER),
        "/jarvis/contracts",
        "--ro-bind",
        sys.prefix,
        "/jarvis/venv",
        *browser_binds,
        *program_binds,
        "--ro-bind-try",
        str(resolver),
        "/etc/resolv.conf",
        "--ro-bind-try",
        "/etc/ssl",
        "/etc/ssl",
        "--ro-bind-try",
        "/etc/ca-certificates",
        "/etc/ca-certificates",
        "--ro-bind-try",
        "/etc/fonts",
        "/etc/fonts",
        "--ro-bind-try",
        "/etc/localtime",
        "/etc/localtime",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--size",
        "134217728",
        "--tmpfs",
        "/dev/shm",  # ruff: ignore[hardcoded-temp-file] - private sandbox mount
        "--size",
        "134217728",
        "--tmpfs",
        "/tmp",  # ruff: ignore[hardcoded-temp-file]
        "--tmpfs",
        "/run",
        *(part for name in SHOWN for part in ("--bind", str(shown[name]), f"/profile/{name}")),
        "--bind",
        str(workspace),
        "/workspace",
        "--chdir",
        "/workspace",
        "--setenv",
        "HOME",
        "/profile/home",
        "--setenv",
        "XDG_CONFIG_HOME",
        "/profile/config",
        "--setenv",
        "XDG_STATE_HOME",
        "/profile/state",
        "--setenv",
        "XDG_DATA_HOME",
        "/profile/data",
        "--setenv",
        "XDG_RUNTIME_DIR",
        "/run/profile",
        "--setenv",
        "PYTHONPATH",
        "/jarvis/src:/jarvis/packages/jarvis/src",
        "--setenv",
        "PATH",
        worker_path,
        "--setenv",
        "PULSE_SERVER",
        "unix:/nonexistent",
        "--setenv",
        "PIPEWIRE_REMOTE",
        "/nonexistent",
        "--setenv",
        "LANG",
        "C.UTF-8",
        "/jarvis/venv/bin/python",
        "-P",  # never import code from the writable working directory
        "-s",
        "-m",
        module,
    ]


def clean_stats(raw: object) -> dict[str, object]:
    """Keep only bounded numeric telemetry emitted by the sandboxed worker."""
    if not isinstance(raw, dict):
        return {}
    clean: dict[str, object] = {}
    tps = raw.get("tps")
    if isinstance(tps, int | float) and not isinstance(tps, bool):
        rate = float(tps)
        if math.isfinite(rate) and 0 < rate < MAX_TPS:
            clean["tps"] = round(rate, 1)
    ctx = raw.get("context")
    if isinstance(ctx, dict):
        used, window = ctx.get("used"), ctx.get("window")
        if type(used) is int and type(window) is int and used >= 0 and window > 0:
            entry: dict[str, int] = {"used": used, "window": window}
            turns = ctx.get("turns")
            if type(turns) is int and turns >= 0:
                entry["turns"] = turns
            if ctx.get("estimated") is True:
                entry["estimated"] = True
            clean["context"] = entry
    _work_stats(clean, raw)
    return clean


def _work_stats(clean: dict[str, object], raw: dict[str, object]) -> None:
    outcomes = raw.get("outcomes")
    if isinstance(outcomes, dict):
        counts = {
            key: value
            for key in CATEGORIES
            if type(value := outcomes.get(key)) is int and 0 < value <= 10**9
        }
        if counts:
            clean["outcomes"] = counts
    intent = raw.get("intent")
    if isinstance(intent, dict):
        status, finish = intent.get("status"), intent.get("finish")
        if (
            isinstance(status, str)
            and status
            in {
                "read",
                "command",
                "shell",
                "files",
                "change",
                "cutoff",
                "invalid",
                "cancelled",
                "timeout",
                "failed",
            }
            and isinstance(finish, str)
            and finish in {"tool_calls", "stop", "length", "other", "interrupted"}
        ):
            fields = ("calls", "elapsed_ms", "prompt_tokens", "completion_tokens")
            clean["intent"] = {
                "status": status,
                "finish": finish,
                **{
                    key: n
                    for key in fields
                    if type(n := intent.get(key)) is int and 0 <= n <= 10**9
                },
            }


def clean_step(raw: object) -> dict[str, object] | None:
    """Keep only versioned operation fields and fixed progress labels."""
    if not isinstance(raw, dict):
        return None
    kind = raw.get("kind")
    if not isinstance(kind, str) or kind not in _STEP_KINDS:
        return None
    if kind in {"tool", "tool_done", "tool_detail", "thought"}:
        return clean_operation_step(raw)
    if kind == "status":
        label = raw.get("label")
        return {"kind": kind, "label": label if label in COMPACTING.values() else _COMPACTING}
    label = "Thinking" if raw.get("label") == "Thinking" else "Preparing an action"
    clean: dict[str, object] = {"kind": kind, "label": label}
    tokens, rate = raw.get("tokens"), raw.get("rate")
    if isinstance(tokens, str) and re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]k)?", tokens):
        clean["tokens"] = tokens
    if isinstance(rate, str) and re.fullmatch(r"[0-9]{1,8} tok/s", rate):
        clean["rate"] = rate
    step_num = raw.get("step")
    if type(step_num) is int and 0 < step_num <= MAX_STEP_EVENTS:
        clean["step"] = step_num
    return clean


MAX_SITE_CHANGE = 4096


def _long_event(event: dict[str, object]) -> bool:
    """Whether an event may be longer than `MAX_EVENT`: a picture, a checkpoint or a reply."""
    keys = set(event)
    alone = ({"shown_image", "caption"}, {"checkpoint"}, {"checkpoint", "work"}, {"draft"})
    return keys in alone or "done" in keys


@dataclass(slots=True)
class WorkerEvents:
    """Collect bounded worker output until a reply completes."""

    draft: Callable[[str], None]
    stats: dict[str, object] | None
    web_turn: WebTurn | None
    web_state: str | None = None
    image_events: int = 0
    step: Callable[[dict[str, object]], None] | None = None
    step_events: int = 0
    progress_events: int = 0
    steering: Steering | None = None
    steered: Callable[[int], None] | None = None
    videos: TurnVideos | None = None
    mode: Callable[[str], None] | None = None  # hears the mode the chat moved to
    relay: TurnRelay | None = None  # answers the worker's turn lines
    context: Callable[[dict[str, int | bool]], None] | None = None
    compacted: Callable[[dict[str, int]], None] | None = None
    todos: Callable[[list[dict[str, str]]], None] | None = None
    checkpoint: Callable[[dict[str, object]], None] | None = None
    step_bytes: int = 0
    context_sent: tuple[dict[str, int | bool], float] | None = None
    memory: dict[str, Any] | None = None  # the turn the worker kept, sent with its reply

    def accept(self, line: bytes) -> str | None:
        """Accept one worker event and return text only on completion.

        Raises:
            WorkspaceError: the worker did not emit valid JSON.
        """
        try:
            event = json.loads(line)
        except ValueError as exc:
            raise WorkspaceError from exc
        if not isinstance(event, dict):
            raise WorkspaceError
        # A long reply is carried on past the length cap: its draft and its end may be
        # longer than any other event, up to the longest line a worker may write.
        if len(line) > MAX_EVENT and not _long_event(event):
            raise WorkspaceError
        if "shown_image" in event:
            self._image(event)
            return None
        if "step" in event:
            self._step(event["step"])
            return None
        if self._control(event):
            return None
        if "web_state" in event:
            self.web_state = clean_web_state(event["web_state"])
        if "done" in event:
            return self._done(event)
        if "draft" in event:
            self.draft(str(event["draft"]))
        return None

    def _control(self, event: dict[str, object]) -> bool:
        """Act on a steer count, video, mode, turn or report; say whether `event` was one."""
        if "mode" in event:
            self._mode(event["mode"])
            return True
        if "steered" in event:
            self._steered(event["steered"])
            return True
        if "watch" in event:
            if self.videos is not None:
                self.videos.asked(event["watch"])
            return True
        if "turn" in event:
            self._turn(event["turn"])
            return True
        return self._report(event)

    def _turn(self, value: object) -> None:
        """Answer a worker's `want` and `done` for the model's turn.

        Raises:
            WorkspaceError: the worker said something else.
        """
        if value == "want":
            if self.relay is not None:
                self.relay.want()
        elif value == "done":
            if self.relay is not None:
                self.relay.done()
        else:
            raise WorkspaceError

    def _report(self, event: dict[str, object]) -> bool:
        """Pass on what the worker reports of its request (meter, compaction, todos, checkpoint).

        A report that is not well formed is dropped, as is the heartbeat, which only shows the
        worker is alive. Returns whether `event` was one of them.
        """
        if "alive" in event:
            return True
        if "context" in event:
            self._context(clean_context(event["context"]))
        elif "compacted" in event:
            if (done := clean_compacted(event["compacted"])) is not None and self.compacted:
                self.compacted(done)
        elif "todos" in event:
            if (rows := clean_todos(event["todos"])) is not None and self.todos is not None:
                self.todos(rows)
        elif "checkpoint" in event:
            self._checkpoint(event)
        elif "spent" in event:
            self._spent(clean_spent(event["spent"]))
        else:
            return False
        return True

    def _checkpoint(self, event: dict[str, object]) -> None:
        """Pass a checkpoint on, with the work it covers: both are taken, or neither."""
        snapshot = clean_checkpoint(event["checkpoint"])
        if snapshot is None or self.checkpoint is None:
            return
        if self.web_turn is not None:
            self.web_turn.work = clean_work(event.get("work"))
        self.checkpoint(snapshot)

    def _spent(self, spent: Spent | None) -> None:
        """Add one model call's tokens to the request's own (`spent`, a Spent)."""
        if spent is not None and self.stats is not None:
            before = self.stats.get("spent")
            self.stats["spent"] = before + spent if isinstance(before, Spent) else spent

    def _context(self, reading: dict[str, int | bool] | None) -> None:
        """Pass the meter on: an estimate no faster than `CONTEXT_EVERY_S`, a repeat never."""
        if reading is None or self.context is None:
            return
        now = time.monotonic()
        if self.context_sent is not None:
            last, at = self.context_sent
            if reading == last or (reading["estimated"] and now - at < CONTEXT_EVERY_S):
                return
        self.context_sent = (reading, now)
        self.context(reading)

    def _mode(self, mode: object) -> None:
        """Keep a mode the worker reports, when it is one of Jarvis's, and pass it on."""
        if mode not in MODES or self.web_turn is None or mode == self.web_turn.mode:
            return
        self.web_turn.mode = str(mode)
        if self.mode is not None:
            self.mode(str(mode))

    def _done(self, event: dict[str, object]) -> str:
        self.memory = clean_turn_memory(event.get("memory"))
        summary = clean_summary(event.get("summary"))
        if self.web_turn is not None:
            self.web_turn.current = self.web_state
            self.web_turn.memory = self.memory
            if summary is not None:
                if not summary.get("clear"):
                    prior = self.web_turn.prior_summary
                    prior_folded = (
                        int(prior["folded"])
                        if isinstance(prior, dict) and type(prior.get("folded")) is int
                        else 0
                    )
                    summary["folded"] = prior_folded + int(summary["folded"])
                self.web_turn.summary = summary
        if self.stats is not None:
            self.stats.update(clean_stats(event.get("stats")))
        change = event.get("site_change")
        if self.web_turn and isinstance(change, dict) and len(json.dumps(change)) < MAX_SITE_CHANGE:
            self.web_turn.site_change = change
        return str(event["done"])

    def _step(self, raw: object) -> None:
        if self.step is None or (cleaned := clean_step(raw)) is None:
            return
        # Progress ticks have their own count, so a long request's ticks never crowd out a step;
        # all of them share one byte budget, which a long run's log is bounded by.
        size = len(json.dumps(cleaned, ensure_ascii=False))
        if self.step_bytes + size > MAX_STEP_BYTES:
            return
        if cleaned["kind"] == "progress":
            if self.progress_events >= MAX_PROGRESS_EVENTS:
                return
            self.progress_events += 1
        elif self.step_events >= MAX_STEP_EVENTS:
            return
        else:
            self.step_events += 1
        self.step_bytes += size
        self.step(cleaned)

    def _steered(self, count: object) -> None:
        if self.steering is None or (taken := self.steering.took(count)) is None:
            return
        if self.steered is not None:
            self.steered(taken)

    def _image(self, event: dict[str, object]) -> None:
        if self.web_turn is None or self.image_events >= MAX_REPLY_IMAGES:
            return
        self.image_events += 1
        picture = clean_reply_image(event["shown_image"], event.get("caption"))
        if picture is not None:
            self.web_turn.images.append(picture)


def write_within(fd: int, data: bytes, seconds: float) -> bool:
    """Write all of `data` to the non-blocking `fd` within `seconds`; return whether it did."""
    end = time.monotonic() + seconds
    view = memoryview(data)
    while view:
        left = end - time.monotonic()
        if left <= 0 or not select.select([], [fd], [], left)[1]:
            return False
        try:
            view = view[os.write(fd, view) :]
        except BlockingIOError:
            continue
    return True


def _waited(events: ReplyLines) -> float:
    """Return the seconds a request was not working: watching videos, waiting for model turns."""
    return (events.videos.spent() if events.videos else 0) + (
        events.relay.waited_s if events.relay is not None else 0.0
    )


class ReplyLines(Protocol):
    """What reads the lines of a sandbox: `WorkerEvents`, or the engine's (`engine_turn`)."""

    @property
    def videos(self) -> TurnVideos | None:
        """The videos the request watches."""
        ...

    @property
    def relay(self) -> TurnRelay | None:
        """The model's turn the request asks for."""
        ...

    def accept(self, line: bytes) -> str | None:
        """Accept one line and return text only on completion."""
        ...


def _heard(wake: int | None, ready: list[int]) -> None:
    """Note that the reader was woken; it looks at everything that waits before it sleeps again."""
    if wake is not None and wake in ready:
        os.eventfd_read(wake)


def read_reply(  # ruff: ignore[too-many-parameters] - the worker's pipe and what limits it
    fd: int,
    cancelled: Callable[[], bool],
    events: ReplyLines,
    *,
    timeout: float,
    feed: Callable[[], None] = lambda: None,
    silent_s: float = ALIVE_S,
    longest: int = MAX_LINE,
    wake: int | None = None,
    pending: bytearray | None = None,
) -> str:
    """Read the worker's events from `fd` until its reply is done; return the reply.

    The worker has `timeout` seconds, and the time its videos took to watch and its turns took to
    come besides. One that writes nothing for `silent_s` (its heartbeat comes every 10 s) is ended.
    `feed` runs at least five times a second, and at once when the eventfd `wake` is written to.
    `pending` is given to go on later in the middle of a line.

    Raises:
        ModelCancelledError: the turn was stopped.
        ModelError: the worker ended, or ran out of time, before its reply.
        WorkspaceError: it wrote a line too long.
    """
    start = seen = time.monotonic()
    pending = bytearray() if pending is None else pending
    relay = events.relay
    sources = [fd] if wake is None else [fd, wake]
    # The time a video takes to watch, or the request waits for the model's turn, is the turn's
    # waiting, as it is the request's own in the worker.
    while time.monotonic() < start + timeout + _waited(events):
        if cancelled():
            raise ModelCancelledError
        feed()
        soon = 0.05 if relay is not None and relay.asking else 0.2
        ready = select.select(sources, [], [], soon)[0]
        if fd not in ready:
            _heard(wake, ready)
            if time.monotonic() - seen > silent_s:
                break  # no line, not even the heartbeat: the worker hangs
            continue
        seen = time.monotonic()
        chunk = os.read(fd, 65536)
        if not chunk or len(pending) > longest:
            break
        pending += chunk
        if b"\n" not in chunk:  # a long line is not copied again for each piece of it
            continue
        lines = bytes(pending).split(b"\n")
        pending[:] = lines.pop()
        for line in lines:
            if len(line) > longest:
                raise WorkspaceError
            if (reply := events.accept(line)) is not None:
                return reply
    msg = "The profile's agent stopped before finishing its reply."
    raise ModelError(msg)
