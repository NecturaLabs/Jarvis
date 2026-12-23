"""Answer Jarvis Web's requests with the Rust engine (ADR 0073).

A request that a restart cut goes on only from a checkpoint of this engine. Any other cut one ends
as interrupted, for nobody can say what it had done. Without a usable engine no request is answered.
"""

from __future__ import annotations

import contextlib
import logging
import os
import threading
import time
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Final

from jarvis import config, logfiles
from jarvis.audit import AuditLog
from jarvis.jsonutil import json_line, obj, objs, strings
from jarvis.logline import event, ms_since
from jarvis.model import ModelCancelledError, ModelError
from jarvis.operations import Request
from jarvis.policy import Origin
from jarvis.ratelimit import ActionRate
from jarvis.transcript import PICTURES, Transcript, index_note
from jarvis_host import enginelink, hostprogram, toolprogram
from jarvis_host.childlog import ChildLog
from jarvis_host.enginelink import LONGEST_LINE, NAME, PROTOCOL, data_url, timezone
from jarvis_host.hostprogram import log_level
from jarvis_host.webchat import filterswitch, toolhost
from jarvis_host.webchat.attachments import UNREAD_PICTURES, attachment_note
from jarvis_host.webchat.engine_chat import chat_data, marks
from jarvis_host.webchat.engine_model import ModelCalls, OwnCalls
from jarvis_host.webchat.engine_network import CommandNetwork
from jarvis_host.webchat.engine_sandbox import prepared
from jarvis_host.webchat.engine_scope import Lookups, RequestLimits
from jarvis_host.webchat.engine_shut import Shut
from jarvis_host.webchat.engine_tools import FINISH_S, Described, HostTools, fingerprint, named
from jarvis_host.webchat.engine_turn import HERE, SITES, EngineLines, Kept
from jarvis_host.webchat.memories import recalled
from jarvis_host.webchat.profile import settings
from jarvis_host.webchat.profilefiles import checked, held
from jarvis_host.webchat.proof import CHECKS, INTERRUPTED, TRANSIENT, WRITERS
from jarvis_host.webchat.runs import state_folder, transcript_folder
from jarvis_host.webchat.sandbox import (
    WRITE_S,
    Sandbox,
    WorkerEvents,
    ended,
    find_agent_browser,
    open_sandbox,
    read_reply,
    worker_command,
    write_within,
)
from jarvis_host.webchat.site_tools import INCOMPLETE
from jarvis_host.webchat.taskcheck import site_complete
from jarvis_host.webchat.turns import TurnRelay
from jarvis_host.webchat.videos import TurnVideos
from jarvis_host.webchat.web_state import clean_web_state
from jarvis_host.webchat.webconfig import (
    apply_limits,
    effort_limits,
    served_window,
    workspace_limits,
)
from jarvis_host.webchat.webfilter import Asks, Checks, Judge
from jarvis_host.webchat.wire import ENGINE_CHECKPOINT
from jarvis_host.webchat.workspaces import WorkspaceError

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping, Sequence
    from pathlib import Path

    from jarvis.model import StrataModel
    from jarvis.pictures import Picture
    from jarvis_host.webchat.sandbox import Process
    from jarvis_host.webchat.steering import Steering
    from jarvis_host.webchat.store import Message
    from jarvis_host.webchat.turns import Turns
    from jarvis_host.webchat.web_state import WebTurn
    from jarvis_host.webchat.workspaces import Workspaces

log = logging.getLogger(__name__)

NO_LIMIT_S: Final = 86_400.0  # the most the engine takes
STOP_S: Final = 3.0  # the engine ends its commands and says what was done
END_S: Final = 2.0


def settings_of(profile: Path) -> config.Config:
    """Return the profile's own settings, as its tools read them.

    Raises:
        WorkspaceError: they cannot be read. No request starts on settings nobody chose.
    """
    try:
        return settings(profile)
    except (config.ConfigError, OSError) as exc:
        raise WorkspaceError from exc


def earlier(profile: Path, session: str) -> str:
    """Return what the prompt says of the profile's earlier sessions but `session`.

    A folder of them that is a link is a `WorkspaceError`.
    """
    return index_note(checked(profile, transcript_folder(profile)), session).for_web().text


@dataclass(slots=True)
class _Program:
    """The engine's file as it was last looked at, if it was, and why it cannot be used, or ""."""

    file: tuple[int, ...] = ()
    why: str = ""


@dataclass(frozen=True, slots=True)
class EngineSandbox:
    """Answers with the engine at `program`, in the workspaces and with the settings of `setup`."""

    setup: Sandbox
    program: Path
    known: Described = field(default_factory=Described)
    tools: config.ToolsConfig = field(default_factory=config.ToolsConfig.without_program)
    filters: Asks | None = None  # what judges requests to the web; none: `jarvis-tools`
    looked: _Program = field(default_factory=_Program, init=False)

    @property
    def workspaces(self) -> Workspaces:
        """The workspaces of the profiles, as the chat service asks for them."""
        return self.setup.workspaces

    def reply(  # ruff: ignore[too-many-parameters] - one profile turn and its callbacks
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
        turns: Turns | None = None,
        model_wait: Callable[[int | None], None] | None = None,
        context: Callable[[dict[str, int | bool]], None] | None = None,
        compacted: Callable[[dict[str, int]], None] | None = None,
        todos: Callable[[list[dict[str, str]]], None] | None = None,
        checkpoint: Callable[[dict[str, object]], None] | None = None,
        resume: dict[str, object] | None = None,
        window: int | None = None,
    ) -> str:
        """Run one request and return its reply.

        `pictures` were checked and re-encoded by the server. `effort` is the thinking effort the
        request starts at ("" for the config's). Words added to `steering` while it runs go to the
        engine as they come, and `steered` hears how many it has taken. The engine asks `turns` for
        the model before each model call and gives it back after (None: it has the model whenever it
        asks). `model_wait` hears when the request waits long for one. `context`, `compacted`,
        `todos` and `checkpoint` hear what the engine reports of the request as it runs. A `resume`
        snapshot is the work of a run a restart cut. `window` is the context the model server
        serves (None: unknown).

        Raises:
            ModelError: there is no usable engine.
        """
        if resume is not None or (web_turn is not None and web_turn.recovering):
            begun = resume is not None and resume.get("version") == ENGINE_CHECKPOINT
            if not begun or not self.usable():
                return INTERRUPTED  # nobody knows what was done, and it is not to be done twice
        elif not self.usable():
            msg = "There is no usable engine."
            raise ModelError(msg)
        events = WorkerEvents(
            draft,
            stats,
            web_turn,
            step=step,
            steering=steering,
            steered=steered,
            context=context,
            compacted=compacted,
            todos=todos,
            checkpoint=checkpoint,
        )
        if pictures and not vision:
            return UNREAD_PICTURES
        run = _Run(self, profile, events, cancelled, resume, history, list(pictures))
        return run.reply(
            model,
            self._start(
                run, history, words, session=session, effort=effort, vision=vision, window=window
            ),
            turns=turns,
            model_wait=model_wait,
        )

    def checks(self, own: OwnCalls, request: Request, wake: Callable[[], None]) -> Checks:
        """Return what judges what a request of anybody but the owner sends to the web."""
        program = self.filters or toolprogram.shared(toolprogram.chosen(self.tools))
        judge = Judge(
            program,
            own.model,
            own.turn,
            lambda: "\n".join((request.typed, *request.steered)),
            filterswitch.off,
            request.cancelled,
        )
        return Checks(judge, wake)

    def tool_program(self) -> Path | None:
        """Return the program for the tools, or None when there is none that can be used.

        Pages of reports need it whatever the settings say. It is checked here, for its sandbox has
        no sources to compare it with.
        """
        path = toolprogram.chosen(self.tools)
        if why := toolprogram.problem(path):
            shown = hostprogram.nameless(why, path)
            log.warning("Jarvis Web's tools have no Rust program: %s.", shown)
            return None
        return path

    def described(self, tools: HostTools, profile: Path) -> dict[str, Any]:
        """Return the instructions and tools of a request, from the profile's own Jarvis."""
        key = fingerprint(profile, tools.setup)
        if (said := self.known.find(key)) is None:
            said = tools.describe()
            self.known.keep(key, said)
        tools.names = named(said.get("tools"))
        tools.acting = named(said.get("tools"), acting=True)
        return said

    def usable(self) -> bool:
        """Whether the engine can be started. Nothing else decides it, at the start or later.

        One that fits is looked at again when its file has changed, any other each time.
        """
        file = hostprogram.as_it_is(self.program)
        if not file or self.looked.why or file != self.looked.file:
            why = enginelink.problem(self.program)
            if why and why != self.looked.why:
                shown = hostprogram.nameless(why, self.program)
                log.error("Jarvis Web answers nobody: %s.", shown)
            self.looked.file, self.looked.why = file, why
        return not self.looked.why

    def budgets(self, effort: str, *, look: bool) -> tuple[config.ChatConfig, str]:
        """Return the budgets of a request and the effort it starts at.

        `look` says that it has pictures, which are never looked at with less than the most.
        """
        limits = self.setup.limits
        chat = workspace_limits(
            apply_limits(config.ChatConfig(), limits.chat),
            apply_limits(config.CodingChatConfig(), limits.coding),
        )
        chat = chat.model_copy(update={**effort_limits(chat, effort or "high")})
        return chat, chat.thinking_max if look else chat.thinking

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
        turn = run.events.web_turn
        budgets, starts_at = self.budgets(effort, look=bool(run.pictures))
        prior = turn.prior_summary if turn is not None else None
        run.window = served_window(window) or config.Config().strata.context
        run.session, run.words, run.effort = session, words, effort
        run.lookups = Lookups.of(budgets, run.window)
        folded = prior.get("folded") if isinstance(prior, dict) else 0
        unfolded = history[folded * 2 :] if type(folded) is int and folded > 0 else history
        waiting = run.steers if run.resume is not None and not run.resumed() else []
        run.chat = chat_data(unfolded, prior)
        return {
            "type": "start",
            "request": run.id,
            **({"log_request": known} if (known := logfiles.current().get("request")) else {}),
            "session": session or run.id,
            "parts": [{"text": text, "origin": "user"} for text in (words, *waiting)],
            "pictures": [data_url(picture) for picture in run.pictures],
            "checks": True,
            "mode": "yolo",
            "effort": starts_at,
            "window": run.window,
            "vision": vision,
            "abilities": {
                "channel": "web",
                "os": "Linux",
                "outside": Origin.WEB.value,
                "unattended": True,
                "waits": True,
                "streams": True,
                "steps": True,
                "checkpoints": True,
                "pictures": vision,
            },
            "limits": {
                **_whole(
                    reply_tokens=budgets.reply_tokens,
                    thinking_tokens=budgets.thinking_tokens,
                    # Never less than what a lower effort has (`limits.thinking_budget`).
                    thinking_raised_tokens=max(
                        budgets.thinking_tokens, budgets.thinking_raised_tokens
                    ),
                    max_steps=budgets.max_steps,
                    max_tool_calls=budgets.max_tool_calls,
                    no_progress_calls=budgets.no_progress_calls,
                    tool_text_chars=budgets.tool_text_chars,
                    memory_tokens=budgets.memory_tokens,
                    max_seconds=budgets.max_seconds or NO_LIMIT_S,
                    compact_percent=budgets.auto_compact_percent,
                ),
                "command_seconds": self.setup.limits.shell_s,
            },
            "chat": {"data": run.chat, "meta": {}},
            "timezone": timezone(),
            **run.resumed(),
        }


def _whole(**budgets: float | None) -> dict[str, int]:
    """Return the budgets that are set, as the whole numbers the engine reads."""
    return {name: int(value) for name, value in budgets.items() if value}


def _acting(start: Mapping[str, object]) -> set[str]:
    """Return the tools of a request that change something."""
    given = (obj(tool.get("definition")) for tool in objs(start.get("tools")))
    names = {
        str(obj(obj(one.get("schema")).get("function")).get("name"))
        for one in given
        if one.get("effect")
    }
    return names - TRANSIENT


def _made_good(seen: Mapping[str, object], limits: RequestLimits) -> bool:
    """Whether the engine saw nothing of the work asked for fail, stay open or end unknown."""
    failed = [action for action in objs(seen.get("failed")) if not limits.beyond_a_site(action)]
    return not (failed or seen.get("uncertain") or seen.get("open_tasks"))


@dataclass(slots=True)
class _Wake:
    """Has the thread that reads the engine's lines look at once at what came from elsewhere."""

    fd: int
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def ring(self) -> None:
        """Wake it. Does nothing once the request is over."""
        with self._lock:
            if self.fd >= 0:
                os.eventfd_write(self.fd, 1)

    def close(self) -> None:
        """Close the eventfd: its number may soon be another file's."""
        with self._lock:
            os.close(self.fd)
            self.fd = -1


@dataclass(slots=True)
class _Run:
    """One request on the engine: its process, its line and what is left when it ends."""

    sandbox: EngineSandbox
    profile: Path
    events: WorkerEvents
    cancelled: Callable[[], bool]
    resume: dict[str, object] | None
    history: list[Message]
    pictures: list[Picture]
    id: str = field(default_factory=lambda: os.urandom(16).hex())
    window: int = 0
    session: str = ""
    effort: str = ""
    words: str = ""
    lookups: Lookups = field(default_factory=Lookups)
    chat: dict[str, Any] = field(default_factory=dict[str, Any])  # as the engine is given it
    process: Process | None = None
    pending: bytearray = field(default_factory=bytearray)  # the start of a line of the engine
    _writing: threading.Lock = field(default_factory=threading.Lock)

    def __post_init__(self) -> None:
        if self.events.web_turn is not None and self.events.web_turn.run_id:
            self.id = self.events.web_turn.run_id

    @property
    def steers(self) -> list[str]:
        """The words added to a request before a restart cut it, which the engine had taken."""
        return strings((self.resume or {}).get("steers"))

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
        line = json_line(message)
        with self._writing, contextlib.suppress(OSError, ValueError):
            if not write_within(process.stdin.fileno(), line, WRITE_S):
                process.kill()

    def _owner(self) -> bool:
        turn = self.events.web_turn
        return turn is not None and turn.web_owner

    def answer(self, message: Mapping[str, object]) -> None:
        """Send one line of this request."""
        self.write({"request": self.id, **message})

    def _asking(
        self, model: StrataModel, request: Request, bell: _Wake, relay: Callable[[], TurnRelay]
    ) -> tuple[OwnCalls, Checks | None]:
        """Return who asks the model, and what judges requests to the web but the owner's own."""
        exact = replace(model, pin_prefix=False, on_answer=None)
        own = OwnCalls(ModelCalls(exact, relay, self.answer, wake=bell.ring))
        return own, None if self._owner() else self.sandbox.checks(own, request, bell.ring)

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
        workspace = self.sandbox.setup.workspaces.mount(self.profile.name)
        request = Request(
            foreign=False, typed=self.words, steered=self.steers, cancelled=self.cancelled
        )
        shut = Shut.of(settings_of(self.profile).files.deny, workspace)
        start["shut"] = shut.told()
        wake = os.eventfd(0, os.EFD_NONBLOCK | os.EFD_CLOEXEC)
        bell = _Wake(wake)
        own, checks = self._asking(model, request, bell, lambda: relay)
        with (
            contextlib.closing(bell),
            self._records() as kept,
            prepared(self.sandbox.program, self.profile, workspace, shut) as ready,
            CommandNetwork(ready.shared, request, checks.judge if checks else None) as network,
            ChildLog(NAME, trusted=False, labels=logfiles.current()) as said,
            open_sandbox(ready.command, said, ready.keep) as process,
        ):
            if process.stdin is None or process.stdout is None:
                raise WorkspaceError
            self.process = process
            os.set_blocking(process.stdin.fileno(), False)
            limits = RequestLimits(
                workspace, self.session, self.id, request, self.history, own, kept.checks
            )
            tools = self._tools(workspace, own, limits, start, checks)
            relay = TurnRelay(turns, lambda _go: own.calls.begin(), waiting=model_wait)
            self.events.relay = relay
            lines = EngineLines(
                self.id,
                self.events,
                own.calls,
                own,
                limits,
                tools,
                request,
                kept,
                self.write,
                self.cancelled,
                self.window,
                steering=self.events.steering,
                steers=self.steers,
                chat=self.chat,
                lookups=self.lookups,
                commands=ready.commands,
                runs=network.runs,
                reworded=network.reworded,
                checks=checks,
            )
            for mark in marks(self.chat):
                request.saw(mark)
            if self.pictures:
                request.saw(Origin.PICTURE.value)
            if self.resume is None:
                kept.audit.record("request", text=self.words, origin=Origin.OWNER_SPEECH.value)
                kept.transcript.user(
                    self.session,
                    self.words,
                    origin=Origin.OWNER_SPEECH.value,
                    words=self.words,
                    pictures=self.pictures,
                )
            tools.setup["began"] = lines.began
            lines.begin(self.resume)
            began = time.monotonic()
            finished = False
            try:
                self.write({"type": "hello", "versions": [PROTOCOL], "log_level": log_level()})
                self._complete(start, lines, workspace)
                lines.receipts.acting = _acting(start)
                self.write(start)
                reply = self._read(process, lines, relay, wake)
                finished = lines.outcome == "completed" and _made_good(lines.seen, limits)
                reply = lines.close(*self._told(lines, relay, reply, complete=finished))
            finally:
                own.calls.close()
                relay.close()
                if self.events.videos is not None:
                    self.events.videos.end()
                tools.close()
                self._end(process)
                event(
                    log,
                    "sandbox.ended",
                    "The sandbox of a message ended",
                    exit=process.returncode,
                    duration_ms=ms_since(began),
                )
                limits.ended(complete=finished)
                lines.lost()
            took = time.monotonic() - began
            kept.audit.record("reply", text=reply, seconds=round(took, 2))
            kept.transcript.reply(self.session, reply, seconds=took)
            return reply

    @contextlib.contextmanager
    def _records(self) -> Generator[Kept]:
        settings, profile = settings_of(self.profile), self.profile
        with (
            held(profile, state_folder(profile)) as state,
            held(profile, transcript_folder(profile)) as transcripts,
            held(profile, transcript_folder(profile) / PICTURES),
            held(profile, state_folder(profile) / "checks") as checks,
        ):
            audit = AuditLog(state / "audit.jsonl", tags={"via": "web"}, privacy=settings.privacy)
            actions = ActionRate(
                state / "actions.json",
                limit=settings.boundaries.max_actions,
                window_s=settings.boundaries.actions_window_s,
            )
            kept = Kept(Transcript(transcripts, "web"), audit, self.session, actions, checks)
            try:
                yield kept
            finally:
                kept.end()

    def _tools(
        self,
        workspace: Path,
        own: OwnCalls,
        limits: RequestLimits,
        start: Mapping[str, object],
        checks: Checks | None,
    ) -> HostTools:
        """Return what runs the tools that need the network or the profile, not yet started."""
        setup, turn = self.sandbox.setup, self.events.web_turn
        browser = find_agent_browser(setup.agent_browser)
        tools = HostTools(
            lambda: worker_command(
                self.profile,
                workspace,
                agent_browser=browser,
                tool_program=self.sandbox.tool_program(),
            ),
            {
                "in_rust": [
                    name
                    for name in (*toolhost.GROUPS, toolhost.GATE)
                    if getattr(self.sandbox.tools, name) != "python"
                ],
                "spotify": setup.spotify_client_id,
                "search_url": setup.search_url,
                "vision": start.get("vision"),
                "videos": setup.videos is not None and setup.videos.offered(),
                "limits": setup.limits.request(),
                "window": self.window,
                "effort": self.effort,
                "run_id": self.id,
                "session": self.session,
                "web_state": turn.previous if turn is not None else "",
                "web_owner": self._owner(),
                "sites": turn.sites if turn is not None else [],
                "chat_site": turn.chat_site if turn is not None else "",
                "chat_went_on": turn is not None and turn.chat_went_on,
                "words": "\n".join((self.words, *self.steers)),
            },
            limits.scope,
            lambda reply: site_complete(own.model, own.turn, self.words, reply),
            wake=own.calls.wake,
        )
        if checks is not None:
            tools.follow = checks.judge.links
        if setup.videos is not None:
            self.events.videos = TurnVideos(
                setup.videos, workspace, tools.write_line, self.cancelled
            )
        if turn is not None:
            self.events.web_state = clean_web_state(turn.previous)
        return tools

    def _complete(self, start: dict[str, object], lines: EngineLines, workspace: Path) -> None:
        """Add to `start` what the profile's own Jarvis is told and may do."""
        said = self.sandbox.described(lines.tools, self.profile)
        words, without = obj(said.get("described")), obj(said.get("without"))
        start["tools"] = [
            *(
                {
                    "name": name,
                    "runs": "here",
                    **({"description": d} if (d := words.get(name)) else {}),
                }
                for name in HERE
                if name not in without
            ),
            *(
                {"name": name, "runs": "there", "definition": definition}
                for definition in objs(said.get("tools"))
                if (name := obj(obj(definition.get("schema")).get("function")).get("name"))
            ),
        ]
        told = earlier(self.profile, self.session)
        start["instructions"] = {"system": f"{said.get('prompt', '')}{told}"}
        if not self.resumed():
            beside = [attachment_note(workspace, self.pictures)]
            if "memory_search" in lines.tools.names:
                found = recalled(self.profile, self.words, self.sandbox.tools)
                if found.text:
                    beside.append(found.text)
                    lines.kept.audit.record("memory_recall", ids=list(found.ids))
            lines.beside = [text for text in beside if text]
        parts = [{"text": text, "origin": "own"} for text in lines.beside]
        start["parts"] = [*objs(start["parts"]), *parts]

    def _told(
        self, lines: EngineLines, relay: TurnRelay, reply: str, *, complete: bool
    ) -> tuple[str, object]:
        """Return the reply with what the user is told of the work, and the change to a site."""
        turn = self.events.web_turn
        begun = turn is not None and turn.site_begun  # whoever asks tells how that ended
        told, change = self._told_by_tools(lines, relay, reply, complete=complete, begun=begun)
        if lines.lost_change and not (begun or change or INCOMPLETE in told):
            told += INCOMPLETE
        return told, change

    def _told_by_tools(
        self, lines: EngineLines, relay: TurnRelay, reply: str, *, complete: bool, begun: bool
    ) -> tuple[str, object]:
        tools, changed = lines.tools, lines.seen.get("changed")
        pages = any(str(path).endswith(".html") for path in changed) if changed else False
        staged = SITES in lines.asked and not begun
        site = (staged or pages or lines.seen.get("built") is True) and (
            SITES in tools.names and lines.outcome == "completed" and not begun
        )
        if staged and not site:  # the request failed, so nobody can say that the site is done
            reply += INCOMPLETE
        if not site and lines.asked.isdisjoint(WRITERS | CHECKS):
            return lines.receipts.told(reply), None
        try:
            tools.finish(reply, complete=complete, site=site)
            said = self._outcome(lines, relay)
        except WorkspaceError:
            log.warning("What became of the tools' work in a web request is unknown.")
            return lines.receipts.told(reply) + (INCOMPLETE if site and staged else ""), None
        notes = [str(note) for note in said.get("notes") or ()]
        whole = str(said.get("reply", reply))
        told = lines.receipts.told(whole, notes, checked=said.get("checked") is True)
        return told, said.get("site_change")

    def _outcome(self, lines: EngineLines, relay: TurnRelay) -> dict[str, Any]:
        """Wait for the tools' word on their work, with the model's turn if they ask for it.

        Raises:
            ModelCancelledError: the request was stopped meanwhile.
            WorkspaceError: they did not say.
        """
        began, waited = time.monotonic(), relay.waited_s
        while (said := lines.tools.finished(0.05)) is None:
            if self.cancelled():
                raise ModelCancelledError
            if relay.asking:  # another request has the model: that wait is not theirs
                lines.tick()
                relay.tick()
                continue
            if time.monotonic() - began - (relay.waited_s - waited) > FINISH_S:
                raise WorkspaceError
            lines.tick()
            relay.tick()
        return said

    def _read(self, process: Process, lines: EngineLines, relay: TurnRelay, wake: int) -> str:
        def tick() -> None:
            lines.tick()
            relay.tick()

        fd = process.stdout.fileno() if process.stdout is not None else -1
        limit = self.sandbox.setup.limits.worker_s()
        try:
            return read_reply(
                fd,
                self.cancelled,
                lines,
                timeout=limit,
                feed=tick,
                longest=LONGEST_LINE,
                wake=wake,
                pending=self.pending,
            )
        except ModelCancelledError:
            if not lines.outcome:
                self._stop(fd, lines)
            raise

    def _stop(self, fd: int, lines: EngineLines) -> None:
        """Have the engine end its commands and take what it says was done."""
        lines.tools.stop()
        self.write({"type": "stop", "request": self.id})
        lines.stopping = True
        with contextlib.suppress(ModelError, WorkspaceError):
            read_reply(
                fd,
                lambda: False,
                lines,
                timeout=STOP_S,
                longest=LONGEST_LINE,
                pending=self.pending,
            )

    def _end(self, process: Process) -> None:
        """End the engine and with it, by its sandbox, every command it started."""
        with self._writing, contextlib.suppress(OSError, ValueError):
            if process.stdin is not None:
                process.stdin.close()
        ended(process, END_S)
