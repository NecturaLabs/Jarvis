"""The Rust agent for a test or a tool here, given its own tools, model and hooks.

`host-rs/agent` works out each request. Its example `stand` has no tool, model or hook of its own:
it asks this module for each over a socket.
"""

from __future__ import annotations

import contextlib
import copy
import dataclasses
import datetime as dt
import fcntl
import itertools
import json
import os
import queue
import re
import shutil
import socket
import subprocess
import tempfile
import termios
import threading
import time
import unittest
from contextvars import copy_context
from html import escape
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from jarvis import contract, operations, paths, profiles
from jarvis import model as models
from jarvis.config import PC_SPEAKERS
from jarvis.hooks import ContextUse, Hooks, Progress, Steer
from jarvis.limits import Limits
from jarvis.memory import Conversation, tokens
from jarvis.model import date_line
from jarvis.operations import (
    OperationError,
    OperationNudgeError,
    OperationRefusedError,
    OperationStoppedError,
    Request,
    UncertainOutcomeError,
)
from jarvis.policy import Origin
from jarvis.ratelimit import ActionRate

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping, Sequence
    from contextlib import AbstractContextManager

    from jarvis.audit import AuditLog
    from jarvis.model import ChatModel, Delta
    from jarvis.operations import Operation, Registry, Result
    from jarvis.pictures import Picture
    from jarvis.transcript import Transcript

ROOT = Path(__file__).parents[1]
PROGRAM = Path(os.environ.get("JARVIS_AGENT_STAND", ROOT / "host-rs/target/debug/examples/stand"))
NO_SOUND: str = contract.REPLIES["calls"]["no_sound"]
# The engine puts messages of the user that follow each other into one; a test looks at each.
APART = re.compile(r"\n+(?=\((?:The owner adds|Jarvis's note)|System check:)")
OF_A_THREAD = re.compile(r"^(?:State|(?:non)?voluntary_ctxt_switches):\s+(\w+)", re.MULTILINE)
GIVE_UP_S = 5.0  # it works on something of its own: go on, and let the test judge
LOOKS = 2  # that find nothing under way
WAIT_S = 20.0  # for all of a request: a test's model answers at once, a window takes 15 s to come
REAL_WAIT_S = 900.0  # the same with a real model, which has a limit of its own for each call
FAULTS = (
    (models.ModelCancelledError, "stopped"),
    (models.ModelContextError, "too_long"),
    (models.ModelMissingError, "missing"),
    (models.ModelMemoryError, "no_room"),
    (models.ModelOffError, "off"),
)
FIELDS = (
    *("side_effect", "audit_text", "concurrent", "contained", "sends_out", "slow", "narrated"),
    *("deepens", "first_note", "in_parts"),
)


@dataclasses.dataclass(frozen=True, slots=True)
class Setup:
    """What an agent works with in one mode."""

    system_prompt: str
    registry: Registry
    limits: Limits
    pictures: bool = False  # the mode's model can see pictures
    model: ChatModel | None = None  # the mode's own; None: the agent's


class Modes(Protocol):
    """The modes that Jarvis can be in."""

    def current(self) -> str: ...  # ruff: ignore[undocumented-public-method] - as they are named
    def setup(self, mode: str) -> Setup: ...  # ruff: ignore[undocumented-public-method]
    def switch(self, to: str, say: Callable[[str], None]) -> str: ...  # ruff: ignore[undocumented-public-method]
    def used(self) -> None: ...  # ruff: ignore[undocumented-public-method]
    def rest(self, say: Callable[[str], None]) -> None: ...  # ruff: ignore[undocumented-public-method]
    def answering(self) -> AbstractContextManager[object]: ...  # ruff: ignore[undocumented-public-method]


class _OneMode:
    """Jarvis without modes."""

    @staticmethod
    def current() -> str:
        return "normal"

    @staticmethod
    def setup(mode: str) -> Setup:
        raise ValueError(mode)

    @staticmethod
    def switch(to: str, say: Callable[[str], None]) -> str:
        del to, say
        return "Jarvis has no other mode here."

    @staticmethod
    def used() -> None: ...

    @staticmethod
    def rest(say: Callable[[str], None]) -> None:
        del say

    @staticmethod
    def answering() -> AbstractContextManager[object]:
        return contextlib.nullcontext()


class NoProgramError(unittest.SkipTest):
    """There is no program to work with, which skips a test."""


class LostError(AssertionError):
    """The program did not do what was asked, or cannot be asked it."""


def needs_program() -> None:
    """Look for the program, and raise when it is not there."""
    if PROGRAM.is_file():
        return
    why = f"{PROGRAM} is not built (cargo build -p jarvis-agent --example stand, in host-rs)"
    raise LostError(why) if os.environ.get("JARVIS_NEEDS_SANDBOX") else NoProgramError(why)


def apart(message: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the messages that the engine put into this one."""
    content = message["content"] if message["role"] == "user" else None
    if not isinstance(content, str):
        return [message]
    return [{**message, "content": part} for part in APART.split(content)]


def _tool(op: Operation) -> dict[str, Any]:
    """An operation without its code, as `jarvis_operations::Operation` reads it."""
    said = {name: getattr(op, name) for name in FIELDS}
    said |= {name: sorted(getattr(op, name)) for name in ("hashed", "clamped", "verbatim")}
    said["targets"] = None if op.targets is None else list(op.targets)
    said["prepares"], said["runs_cut"] = op.prepare is not None, op.cut_args is not None
    return said | {"name": op.name, "description": op.description, "parameters": op.parameters}


def _limits(limits: Limits) -> dict[str, Any]:
    said = {field.name: getattr(limits, field.name) for field in dataclasses.fields(limits)}
    level = lambda one: None if one is None else {"effort": one.effort, "tokens": one.tokens}  # ruff: ignore[lambda-assignment]
    return said | {
        "thinking": level(limits.thinking),
        "raised": [level(one) for one in limits.raised],
        "is_routed": limits.tools == "routed",
        "keeps_work": limits.memory_detail == "full",
    }


def _result(result: Result, hooks: Hooks) -> dict[str, Any]:
    looks = [*([result.look] if result.look else []), *result.looks]
    names = ("text", "ok", "spoken", "written", "picture", "caption", "acted", "quiet", "effort")
    names += ("mode", "note", "uncertain", "prose", "category", "truncated")
    said = {name: getattr(result, name) for name in names}
    said["origin"] = result.origin.value
    said["entries"] = [
        {
            "path": one.path,
            "source": one.source,
            "namespace": one.namespace,
            "spelling": one.spelling,
        }
        for one in result.entries
    ]
    said["looks"] = [{"name": one.name, "url": one.data_url()} for one in looks]
    if result.sound is not None:  # as `jarvis_host.voicetools` plays it
        if hooks.play is None:
            raise OperationError(NO_SOUND)
        if not hooks.cancelled():
            hooks.play(result.sound)
        said["sounded"] = True
    return said


def _failed(exc: Exception) -> dict[str, Any]:
    kinds = (
        (OperationNudgeError, "nudged"),
        (OperationRefusedError, "refused"),
        (OperationStoppedError, "stopped"),
        (UncertainOutcomeError, "uncertain"),
        (OperationError, "failed"),
    )
    how = next((name for kind, name in kinds if isinstance(exc, kind)), "broken")
    origin = getattr(exc, "origin", Origin.TOOL_STATUS).value
    why = type(exc).__name__ if how == "broken" else str(exc)
    said = {"how": how, "why": why, "origin": origin, "note": getattr(exc, "note", "")}
    return {"failed": said}


# What the program has by itself: its clocks, the user's files, and its own waits.
OWN = frozenset(
    ("clock", "earlier", "names", "notes", "recall", "still_waiting_s", "style", "today", "wall")
)
MARGIN = 512  # tokens that `host-rs/agent/src/room.rs` keeps free


class _Program:
    """The Rust agent of one `Agent`, in a home of its own."""

    def __init__(self, agent: Agent, first: dict[str, Any], state: Path | None) -> None:
        self.agent = agent
        self.home = Path(tempfile.mkdtemp(prefix="rust-agent-"))
        self.has_own_state = state is None
        self.state = self.home / "state/jarvis-host" if state is None else state
        if state is None and first["sandbox"]:
            self.state /= paths.SANDBOX
        ours, theirs = socket.socketpair()
        home = {name: str(self.home / name) for name in ("config", "state", "data")}
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.home),
            "LANG": "C.UTF-8",
            "TZ": os.environ.get("TZ", ""),
            "XDG_RUNTIME_DIR": str(self.home),
            **{f"XDG_{name.upper()}_HOME": path for name, path in home.items()},
        }
        self.err = (self.home / "err").open("w+")
        with theirs:
            self.process = subprocess.Popen(
                [str(PROGRAM)], stdin=theirs.fileno(), stderr=self.err, env=env
            )
        self.link = ours
        self._write = threading.Lock()
        self._done: dict[int, queue.SimpleQueue[dict[str, Any]]] = {}
        self._names = itertools.count(1)
        self.taken = threading.Semaphore(0)  # pieces of an answer that were dealt with
        self._fault: BaseException | None = None  # of the test, on one of the threads here
        self._read = 0  # of the audit log
        self._begun = self._dealt = 0  # questions that are not the model's
        self.tell(first)
        threading.Thread(target=self._listen, name="rust-agent", daemon=True).start()

    def tell(self, line: dict[str, Any]) -> None:
        with self._write, contextlib.suppress(OSError):
            self.link.sendall(json.dumps(line, default=str).encode() + b"\n")

    def _listen(self) -> None:
        with self.link.makefile("r", encoding="utf-8") as lines, contextlib.suppress(OSError):
            for line in lines:
                said = json.loads(line)
                if "ask" not in said:
                    self._done[said["id"]].put(said["done"])
                elif said["what"] == "taken":
                    self.taken.release()
                    self.tell({"to": said["ask"], "said": None})
                else:
                    if said["what"] != "model":
                        self._begun += 1
                    context = self.agent.context
                    run = threading.Thread(target=context.copy().run, args=(self._answer, said))
                    run.daemon = True
                    run.start()
        for waits in list(self._done.values()):
            waits.put({"lost": "the program ended"})

    def _threads(self) -> list[tuple[str, ...]]:
        """What `/proc` says of each thread: its state, and how often it ran."""
        tasks = Path(f"/proc/{self.process.pid}/task").iterdir()
        return [tuple(OF_A_THREAD.findall((task / "status").read_text())) for task in tasks]

    def _is_busy(self, before: list[tuple[str, ...]]) -> bool:
        size = bytearray(4)
        for which in (termios.TIOCOUTQ, termios.FIONREAD):  # what waits to be read, there and here
            fcntl.ioctl(self.link.fileno(), which, size)
            if any(size):
                return True
        now = self._threads()
        return now != before or any(one[0] != "S" for one in now) or self._begun != self._dealt

    def rests(self) -> None:
        """Wait until two looks in a row find nothing under way: then a piece was dealt with."""
        until, calm = time.monotonic() + GIVE_UP_S, 0
        before: list[tuple[str, ...]] = []
        while calm < LOOKS and time.monotonic() < until:
            with contextlib.suppress(FileNotFoundError, ProcessLookupError):  # a thread ended
                calm = 0 if self._is_busy(before) else calm + 1
                if not calm:
                    before = self._threads()
            time.sleep(0.00005)

    def _answer(self, asked: dict[str, Any]) -> None:
        try:
            said = self.agent.answers(asked)
        except BaseException as exc:  # ruff: ignore[catch-exception-or-base-exception] - the test's own thread raises it
            self._fault, said = exc, None
            for waits in list(self._done.values()):
                waits.put({"lost": "a tool of the test failed"})
        self.tell({"to": asked["ask"], "said": said})
        if asked["what"] != "model":
            with self._write:
                self._dealt += 1

    def do(self, job: str, /, **about: Any) -> dict[str, Any]:  # ruff: ignore[any-type] - as JSON
        name = next(self._names)
        waits = self._done[name] = queue.SimpleQueue()
        self.tell({"id": name, "do": job, **about})
        try:
            done = waits.get(timeout=self.agent.patience_s)
        except queue.Empty:
            done = {"lost": "it went on for too long"}
        if self._fault is not None:
            raise self._fault
        if "lost" in done:
            self.err.seek(0)
            raise LostError(f"{done['lost']}\n{self.err.read()[-3000:]}")
        return done

    def _lines(self) -> list[str]:
        found = sorted(self.state.glob("audit*.jsonl"))
        return [line for file in found for line in file.read_text().splitlines()]

    def skips(self) -> None:
        """What is in the audit log by now is another agent's."""
        self._read = len(self._lines())

    def events(self) -> list[str]:
        """What the audit log got since the last time."""
        lines = self._lines()
        new, self._read = lines[self._read :], len(lines)
        return new

    def sessions(self) -> list[dict[str, Any]]:
        """What the transcripts hold."""
        found = sorted((self.state / "transcripts").glob("*.jsonl"))
        return [json.loads(line) for file in found for line in file.read_text().splitlines()]

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self.link.shutdown(socket.SHUT_RDWR)
        try:
            self.process.wait(2)
        except subprocess.TimeoutExpired:  # it still waits for a tool of the test
            self.process.kill()
            self.process.wait()
        self.link.close()
        self.err.close()
        shutil.rmtree(self.home, ignore_errors=True)


RUNNING: list[_Program] = []


class Agent:
    """An agent of a test. Its program starts with the first request."""

    patience_s = WAIT_S  # `REAL_WAIT_S` with a real model
    program: _Program | None = None
    now: Hooks | None = None
    _is_heard = False  # the request was heard in PC audio
    _joined = True  # words said meanwhile join the request: nobody refused them
    _unread: Sequence[str] = ()  # those that the model was not given yet
    request: Request | None = None  # the one that its tools know

    def __init__(  # ruff: ignore[too-many-parameters] - what an agent is made of
        self,
        model: ChatModel,
        registry: Registry,
        system_prompt: str,
        audit: AuditLog,
        overrides: Mapping[str, str],
        *,
        pc_audio_source: str = PC_SPEAKERS,
        audio_authorized: Callable[[float | None], bool] = lambda _at: False,
        live_setup: bool = False,
        language: Callable[[], str] = lambda: "",
        limits: Limits | None = None,
        memory_file: Path | None = None,
        pictures: bool = False,
        actions: ActionRate | None = None,
        modes: Modes | None = None,
        shared: Any = None,  # ruff: ignore[any-type] - a `jarvis_host.session.Session`
        transcript: Transcript | None = None,
        **own: Any,  # ruff: ignore[any-type] - as below
    ) -> None:
        """Make it of what a test has, and leave out what the program has of `OWN`.

        Raises:
            TypeError: `own` has something else.
        """
        super().__init__()
        if unknown := own.keys() - OWN:
            msg = f"an agent is not made of {', '.join(sorted(unknown))}"
            raise TypeError(msg)
        needs_program()
        self._model, self._registry, self._system = model, registry, system_prompt
        self._audit, self._overrides = audit, overrides
        self._limits: Limits = limits or Limits()
        self._pictures, self._actions = pictures, actions or ActionRate(None)
        self._pc_audio_source, self._audio_authorized = pc_audio_source, audio_authorized
        self._language, self._transcript = language, transcript
        self._modes: Modes = modes or _OneMode()
        self._mode, self._live_setup = "normal", live_setup
        self._forget_next = False
        self._shared, self._memory_file = shared, None if shared is not None else memory_file
        self._memory = Conversation(self._room())
        if self._memory_file is not None:
            self._memory.load(self._memory_file)
        self._follow_mode()
        self.context = copy_context()
        # What calls were bound to: JSON keeps no difference between some values that they compare.
        self.bound: dict[str, dict[str, Any]] = {}
        # Who waits to hear what the model read of a result.
        self.brought: dict[str, Callable[[str], object]] = {}
        self.messages: list[int] = []  # how many calls each of the model's held
        self._has_changed = False  # the program's conversation, since it was read here
        self._handed = Conversation(self._memory.budget)  # as the program was given it

    def _follow_mode(self) -> None:
        """Work with the tools and limits of the mode that Jarvis is in."""
        mode = self._modes.current()
        if mode == self._mode and not self._live_setup:
            return
        made = self._modes.setup(mode)
        if mode == self._mode and made.registry is self._registry:
            return
        if mode != self._mode:
            self._registry.leave()
        self._mode, self._registry, self._system = mode, made.registry, made.system_prompt
        self._limits, self._pictures = made.limits, made.pictures
        self._model = made.model or self._model
        self._memory.budget = self._room()

    def _fixed(self) -> int:
        """The tokens that every question begins with, by the estimate of `jarvis.memory`."""
        schemas = json.dumps(self._registry.tool_schemas(every=True))
        return tokens(self._system + date_line(dt.datetime.now().astimezone().date())) + tokens(
            schemas
        )

    def _room(self) -> int:
        """The tokens that the conversation may take, before the server counted any."""
        limits = self._limits
        work = 2 * tokens("x" * limits.tool_text_chars)
        room = limits.context_tokens - MARGIN - limits.answer_tokens - self._fixed() - work
        wanted = room if limits.memory_tokens is None else limits.memory_tokens
        return max(0, min(wanted, room))

    def _state(self) -> Path | None:
        """The folder of the test that holds what Jarvis keeps, if it has one."""
        audit: Path | None = getattr(self._audit, "_path", None)
        files = [self._memory_file, audit]
        if self._shared is not None:
            files.insert(0, self._shared.path)
        found = next((file for file in files if file is not None), None)
        return None if found is None else found.parent

    def _setups(self) -> list[tuple[str, str, Registry, Limits, bool]]:
        """What it works with in each mode, the one it is in first."""
        found = [(self._mode, self._system, self._registry, self._limits, self._pictures)]
        for mode in {"normal", "coding"} - {self._mode}:
            with contextlib.suppress(Exception):  # most tests have one mode
                made = self._modes.setup(mode)
                found.append((mode, made.system_prompt, made.registry, made.limits, made.pictures))
        return found

    def starts(self) -> None:
        """Start its program now, as a service does before anyone asks something."""
        self._started()

    def _started(self) -> _Program:
        if self.program is None:
            state, shared = self._state(), None
            if self._shared is not None and state is not None:
                shared = getattr(self._shared, "_idle_s", 0.0)
            first = {
                "modes": {
                    mode: {
                        "tools": [_tool(op) for op in _all(registry) if self._is_on(op.name)],
                        "prompt": prompt,
                        "limits": _limits(limits),
                        "sees": sees,
                    }
                    for mode, prompt, registry, limits, sees in self._setups()
                },
                "state": None if state is None else str(state),
                "shared": shared,
                "sandbox": paths.profile() == paths.SANDBOX,
                "front": "voice",
                "settings": {
                    "boundaries": {
                        "max_actions": self._actions.limit,
                        "actions_window_s": self._actions.window_s,
                    },
                    "audio": {"pc_audio_apps": _apps(self._pc_audio_source)},
                },
            }
            self.program = _Program(self, first, state)
            RUNNING.append(self.program)
        self._hands_over()
        return self.program

    def handle(  # ruff: ignore[too-many-parameters] - what every agent is told of a request
        self,
        text: str,
        hooks: Hooks,
        origin: Origin = Origin.OWNER_SPEECH,
        pictures: Sequence[Picture] = (),
        pasted: Sequence[str] = (),
        *,
        steered_by: Collection[str] = (),
        scheduled: bool = False,
        spoken: bool = False,
        noted: str = "",
        typed: str = "",
        resume: Mapping[str, object] | None = None,
    ) -> str:
        """Have the program answer one request, and return the reply.

        Raises:
            LostError: it is one that no voice makes, or the program ended.
        """
        del pasted, spoken  # the program is told that by its own front ends alone
        if any((pictures, noted, typed, resume)):
            raise LostError("a request that no voice makes")
        program = self._started()
        _ = self.memory  # a tool may look at it, and the program answers nothing else meanwhile
        chosen = program.home / "state/jarvis-host/profile"
        chosen.parent.mkdir(parents=True, exist_ok=True)
        chosen.write_text(profiles.chosen())
        persona = program.state / "persona.json"
        persona.parent.mkdir(parents=True, exist_ok=True)
        if program.has_own_state or not persona.exists():
            persona.touch(0o600)  # one that others may read is not taken
            persona.write_text(json.dumps({"version": 1, "language": self._language()}))
        program.skips()
        self._counts_actions(program, before=True)
        self.now, self.context, self.request = hooks, copy_context(), None
        self._is_heard, self._unread = origin is Origin.PC_AUDIO, ()
        self.messages.clear()
        if hooks.steering is not Hooks.steering and not hooks.steer_cuts_answer:
            raise LostError("words that a window's user typed meanwhile")
        beside = None
        if hooks.pc_overlap is not None:
            beside = {"overlap": hooks.pc_overlap, "wake_gap_s": hooks.pc_wake_gap_s}
        wish = {
            "words": text,
            "recording": hooks.input_recording,
            "echo": hooks.pc_echo,
            "beside": beside,
            "commands": hooks.commands.value,
            # As `jarvis_host.voiceagent` tells whose they are.
            "origin": origin.value,
            "delegated": origin is Origin.PC_AUDIO
            and not scheduled
            and self._audio_authorized(hooks.pc_audio_at),
            "scheduled": scheduled,
            "steered_by": sorted(steered_by),
        }
        has = {
            "shows": hooks.speak is not None or hooks.draft is not None,
            "drafts": hooks.draft is not None,
            "progress": hooks.progress is not None,
            "records": True,
            "steers": hooks.steer is not tuple or hooks.steering is not Hooks.steering,
        }
        over = threading.Event()
        watch = threading.Thread(target=self._watch, args=(hooks, over), daemon=True)
        watch.start()
        try:
            done = program.do("answer", wish=wish, hooks=has)
        finally:
            over.set()
            watch.join()
            self.now = None
        self._counts_actions(program, before=False)
        self._keep_events()
        self._has_changed = True
        if self._memory_file is not None:  # the program's own file has other tests
            program.do("save", file=str(self._memory_file))
        with contextlib.suppress(Exception):
            hooks.finished(done["outcome"])
        return str(done["text"])

    def _counts_actions(self, program: _Program, *, before: bool) -> None:
        """Have the program count in the file of the test, or from what the test counted."""
        shared: Path | None = getattr(self._actions, "_path")  # ruff: ignore[getattr-with-constant] - only the test's own count has it
        own = program.state / "actions.json"
        if shared is not None:
            source, to = (shared, own) if before else (own, shared)
            if source.exists() and source != to:
                shutil.copy(source, to)
        elif before and (taken := getattr(self._actions, "_own")):  # ruff: ignore[getattr-with-constant] - as above
            own.write_text(json.dumps({"taken": taken}))
            own.chmod(0o600)

    def _keep_events(self) -> None:
        if self.program is not None:
            lines = self.program.events()
            self._audit.events += map(json.loads, lines)
            file: Path | None = getattr(self._audit, "_path", None)
            if file is not None and file.name != "audit.jsonl":  # the program writes that one
                with file.open("a", encoding="utf-8") as log:
                    log.writelines(f"{line}\n" for line in lines)
            if self._transcript is not None:
                self._transcript.records[:] = self.program.sessions()
                folder: Path | None = self._transcript.folder
                own = self.program.state / "transcripts"
                if folder is not None and folder != own and own.is_dir():
                    shutil.copytree(own, folder, dirs_exist_ok=True)

    def _watch(self, hooks: Hooks, over: threading.Event) -> None:
        while not over.wait(0.005):
            if hooks.cancelled() and self.program is not None:
                self.program.tell({"do": "stop"})
                return

    def forget(self) -> None:
        """Begin a new conversation."""
        self._started().do("forget")
        self._has_changed = True
        self._keep_events()
        if self._memory_file is not None and self.program is not None:
            self.program.do("save", file=str(self._memory_file))

    def forget_after_request(self) -> None:
        """Forget the conversation once the request that runs is over (`Forgetter`)."""
        self._forget_next = True

    @property
    def memory(self) -> Conversation:
        """The conversation as the program has it, or had it when the request that runs began."""
        if self.program is not None and self._has_changed and self.now is None:
            self._has_changed = False
            file = self.program.home / "conversation.json"
            self.program.do("save", file=str(file))
            self._memory.load(file)
            self._handed = copy.deepcopy(self._memory)
        return self._memory

    def _hands_over(self) -> None:
        """Give the program what the test put into the conversation."""
        if self.program is None or self._has_changed or self._memory == self._handed:
            return
        self._handed = copy.deepcopy(self._memory)
        file = self.program.home / "given.json"
        self._memory.save(file)
        self.program.do("load", file=str(file))

    def context_use(self) -> ContextUse:
        """Return how full the model's context is, by the estimate."""
        memory, fixed = self.memory, self._fixed()
        return ContextUse(
            used=fixed + memory.cost(),
            estimated=True,
            window=self._limits.context_tokens,
            fixed=fixed,
            memory=memory.cost(),
            memory_budget=memory.budget,
            turns=len(memory.turns),
            summarized=bool(memory.summary),
        )

    def glance(self, picture: Picture, condition: str) -> bool:
        """Ask the model whether a picture shows something.

        Raises:
            ModelError: nobody knows.
        """
        started = self._started()
        done = started.do("glance", picture=picture.data_url(), condition=condition)
        if "unknown" in done:
            raise models.ModelError(done["unknown"])
        return bool(done["shows"])

    def prime(self) -> bool:
        """Have the model read the prompt and the tools ahead."""
        return self._reads("prompt") is True

    def prime_if_changed(self) -> bool:
        """Have the model read them again if they changed."""
        return self._reads("if_changed") is True

    def prime_conversation(self) -> bool | None:
        """Have it read what the next request begins with. None when it did already."""
        return self._reads("conversation")

    def _reads(self, what: str) -> bool | None:
        if self.now is not None:
            return None  # `host-rs/agent/src/voice.rs`: the request reads what it needs
        read = self._started().do("ahead", what=what)["read"]
        self._keep_events()
        return read

    # --- what the program asks -------------------------------------------------------------------

    def answers(self, asked: dict[str, Any]) -> object:
        """Answer one question of the program."""
        what = asked["what"]
        if what == "model":
            answer = self._model_answers(asked)
            if calls := answer.get("tool_calls"):
                self.messages.append(len(calls))
            return answer
        if what == "loaded":
            return self._model.is_loaded()
        if what in {"heard", "gave", "left", "over", "kept"}:
            return self._tells_tools(what, str(asked.get("text", "")))
        if what == "mode":
            return self._switches(asked["does"], asked["to"])
        if what == "hook":
            return self._hook(asked["hook"], asked["about"])
        return self._tool_answers(what, asked)

    def _tells_tools(self, what: str, text: str) -> str | None:
        """Tell all tools of the test one thing about the conversation."""
        if what == "kept":
            for op in self.ops.values():
                text = text if op.kept_text is None else op.kept_text(text)
            return text
        tools = self._registry
        if what in {"heard", "gave"}:
            getattr(tools, what)(text)
        else:
            tools.leave()
            if what == "over":
                tools.reset()
        return None

    def _switches(self, does: str, to: str) -> dict[str, Any]:
        says, said = list[str](), None
        if does == "current":
            said = self._modes.current()
        elif does == "switch":
            said = self._modes.switch(to, says.append)
        elif does == "rest":
            self._modes.rest(says.append)
        else:
            self._modes.used()
        self._follow_mode()
        return {"says": says, "said": said}

    def _hook(self, name: str, about: list[Any]) -> object:
        hooks = self.now
        if hooks is None:
            return None
        if name == "before_a_step":
            if hooks.cancelled() and self.program is not None:
                self.program.tell({"do": "stop"})
            return None
        if name == "recorded":
            return hooks.recorded(about[0]) if hooks.recorded else None
        if name == "says":
            name = "speak"
        if name == "progress":
            about = [Progress(*about)]
        if name == "steer":
            return self._takes_words(hooks)
        hook: Callable[..., object] | None = getattr(hooks, name)
        with contextlib.suppress(Exception):  # it never ends the request
            return None if hook is None else hook(*about)
        return None

    def _takes_words(self, hooks: Hooks) -> list[dict[str, object]]:
        """Return the words that were said meanwhile, as `jarvis_host.voiceagent` tells them."""
        taken = [_over(one) for one in hooks.steer()]
        joins = list[str]()
        for one in taken:
            if one["origin"] != "pc_audio":
                self._is_heard = False  # its owner took the request over
            elif not self._is_heard:
                continue
            joins.append(str(one["text"]).strip())
        self._joined, self._unread = bool(joins), [*self._unread, *joins]
        return taken

    def _model_answers(self, asked: dict[str, Any]) -> dict[str, Any]:
        body, program = asked["body"], RUNNING[-1] if self.program is None else self.program
        hooks = self.now
        choice = body.get("tool_choice")
        require: bool | str = choice == "required"
        if isinstance(choice, dict):
            require = choice["function"]["name"]
        given: dict[str, Any] = {
            "require_tool": require,
            "timeout_s": asked["answer_s"],
            "max_tokens": body.get("max_tokens"),
            "load_s": asked["load_s"],
            "thinking": _thinking(body),
        }

        def tell(piece: Delta) -> None:
            said: dict[str, Any] = {"words": piece.text}
            if piece.thinking:
                said = {"thought": piece.thought}
            elif piece.call is not None:
                said = {"at": piece.call, "name": piece.name, "arguments": piece.arguments}
            program.tell({"to": asked["ask"], "piece": said})
            program.taken.acquire(timeout=5)
            program.rests()
            if hooks is not None and hooks.cancelled():
                program.tell({"do": "stop"})
                raise models.ModelCancelledError
            self._cut_by_words(hooks)

        chat: Any = self._model.chat
        names = getattr(getattr(chat, "__code__", None), "co_varnames", ())
        if "cancelled" in names:
            given["cancelled"] = lambda: False
        tools = body.get("tools") or []
        messages = [part for message in body["messages"] for part in apart(message)]
        try:
            self._cut_by_words(hooks)  # said before the model began
            self._reads_words(body["messages"])
            answer = chat(messages, tools, on_delta=tell if asked["streams"] else None, **given)
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - told to the program
            kind = next((name for sort, name in FAULTS if isinstance(exc, sort)), "lost")
            tokens = getattr(exc, "prompt_tokens", None)
            is_remote = isinstance(exc, models.RemoteModelError)
            return {"fault": kind, "text": str(exc), "tokens": tokens, "remote": is_remote}
        return answer

    def _cut_by_words(self, hooks: Hooks | None) -> None:
        """End the model's answer when words wait, once the program took them, which looks for them.

        Words that the program refuses leave the answer as it is.

        Raises:
            ModelCancelledError: they waited.
        """
        if hooks is None or not hooks.steering():
            return
        self._joined = True
        until = time.monotonic() + GIVE_UP_S
        while hooks.steering() and time.monotonic() < until:
            time.sleep(0.001)
        if self._words_joined():
            raise models.ModelCancelledError

    def _words_joined(self) -> bool:
        return self._joined  # the thread that took them says so

    def _reads_words(self, messages: list[dict[str, Any]]) -> None:
        """End an answer to a question from before the words that joined the request.

        Raises:
            ModelCancelledError: the program asks again, with them.
        """
        asked = "\n".join(str(message.get("content")) for message in messages)
        unread, self._unread = self._unread, ()
        # Words that others said come escaped.
        if any(w not in asked and escape(w, quote=False) not in asked for w in unread):
            raise models.ModelCancelledError

    def _tool_answers(self, what: str, asked: dict[str, Any]) -> object:
        op = self.ops[asked["tool"]]
        if what == "offered":
            return op.offered is None or op.offered()
        if what == "start_of":
            return None if op.cut_args is None else op.cut_args(asked["cut"])
        args = asked["args"]
        if what == "stays":
            return op.kept is not None and op.kept(args)
        if what == "withheld":
            return [] if op.withheld is None else sorted(op.withheld(args))
        if what == "looks_for":
            return "" if op.looks_for is None else op.looks_for(args)
        hooks = self.now or Hooks()
        self.request = _request(asked, hooks, self.request)
        for calls in self.messages[self.request.message :]:
            self.request.next_message(calls)
        with operations.handling(self.request):
            return self._does(what, op, args, asked, hooks)

    def _does(
        self,
        what: str,
        op: Operation,
        args: dict[str, Any],
        asked: dict[str, Any],
        hooks: Hooks,
    ) -> object:
        does: dict[str, Callable[[], object]] = {
            "facts": lambda: {
                "serious": "" if op.serious is None else op.serious(args),
                "unsteered": op.unsteered is not None and op.unsteered(args),
                "withheld": [] if op.withheld is None else sorted(op.withheld(args)),
            },
            "prepare": lambda: self._bound(op, args),
            "summary": lambda: op.spoken_summary(args),
            "delivered": lambda: self._delivered(op, args, asked["read"]),
            "run": lambda: self._ran(op, args, hooks),
        }
        try:
            return does[what]()
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - told as a tool's failure
            return _failed(exc)

    def _bound(self, op: Operation, args: dict[str, Any]) -> dict[str, Any]:
        bound = args if op.prepare is None else op.prepare(args)
        self.bound[_key(op, bound)] = bound
        return {"args": bound}

    def _delivered(self, op: Operation, args: dict[str, Any], read: str) -> None:
        delivered = self.brought.pop(_key(op, args), None)
        if delivered is not None:
            delivered(read)

    def _ran(self, op: Operation, args: dict[str, Any], hooks: Hooks) -> dict[str, Any]:
        result = op.run(self.bound.pop(_key(op, args), args))
        if self._forget_next:  # the program's own tools say so themselves
            self._forget_next = False
            return _result(result, hooks) | {"forgets": True}
        if result.delivered is not None:
            self.brought[_key(op, args)] = result.delivered
        return _result(result, hooks)

    def _is_on(self, name: str) -> bool:
        """Whether the settings offer the tool: one that is switched off is not there."""
        return self._overrides.get(name) != "deny"

    @property
    def ops(self) -> dict[str, Operation]:
        """The tools of the test, by name."""
        return {op.name: op for op in _all(self._registry)}


def _all(registry: Registry) -> list[Operation]:
    found = [registry.get(name) for name in registry.names()]
    return [op for op in found if op is not None]


def _apps(source: str) -> list[str]:
    """Return the programs that PC audio is heard from, by how the agent names them."""
    if source == PC_SPEAKERS:
        return []
    several = re.search(r"\((.+)\)$", source)
    return several[1].split(", ") if several else [source]


def _over(steer: str | Steer) -> dict[str, object]:
    said = steer if isinstance(steer, Steer) else Steer(steer)
    about = {"origin": said.origin.value, "heard": said.heard, "overlap": said.pc_overlap}
    return {"text": said.text, **about}


def _key(op: Operation, args: dict[str, Any]) -> str:
    return f"{op.name} {json.dumps(args, sort_keys=True, default=str)}"


def _thinking(body: dict[str, Any]) -> models.Thinking | None:
    effort = body.get("reasoning_effort") or body.get("chat_template_kwargs", {}).get("effort")
    tokens = body.get("reasoning_budget_tokens")
    if not effort or effort == "none" or tokens is None:
        return None
    return models.Thinking(effort, tokens)


def _request(asked: dict[str, Any], hooks: Hooks, known: Request | None) -> Request:
    """The request as the program has it now, which is the same object for all of its tools."""
    said, until = asked["request"], time.monotonic() + asked["left"]
    first, *more = said["words"] or [""]
    request = known or Request(
        foreign=said["foreign"],
        typed=first,
        cancelled=hooks.cancelled,
        hushed=hooks.hushed,
        making_sound=hooks.making_sound,
        scheduled=said["scheduled"],
        noted=said["noted"],
        delegated=said["delegated"],
        pc_overlap=said["overlap"],
    )
    request.outside.update(said["outside"])
    request.steered[:] = more
    now = {
        "time_left": lambda: until - time.monotonic(),
        "sandboxed": asked["contained"],
        "said": asked["heard"],
    }
    for name, value in now.items():
        object.__setattr__(request, name, value)  # ruff: ignore[unnecessary-dunder-call] - it is frozen, and each of its tools is told anew
    return request


def ends_programs() -> None:
    """End the programs that a test started."""
    while RUNNING:
        RUNNING.pop().close()
