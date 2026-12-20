"""The bottom layer of `Agent`: its wiring, limits and settings, and what it offers the model."""

import contextlib
import hashlib
import json
import logging
import threading
import time
from dataclasses import replace
from datetime import date
from typing import TYPE_CHECKING, Any, Protocol, cast

from jarvis.agent.constants import CALL_IDLE_S, CONTEXT_MARGIN, STILL_WAITING_S
from jarvis.agent.hooks import ContextUse
from jarvis.agent.limits import Limits, Modes, Setup
from jarvis.clock import boot_clock
from jarvis.config import PC_SPEAKERS
from jarvis.jsonutil import obj
from jarvis.memory import Conversation, Turn, shared_budget, tokens
from jarvis.model import date_line
from jarvis.operations import inert
from jarvis.ratelimit import ActionRate
from jarvis.toolgroups import USE_TOOLS
from jarvis.transcript import Index, Transcript

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from contextlib import AbstractContextManager
    from pathlib import Path

    from jarvis.audit import AuditLog
    from jarvis.config import AgentConfig
    from jarvis.longterm.ops import Recalled
    from jarvis.model import ChatModel
    from jarvis.operations import Registry, Request
    from jarvis.pictures import Picture
    from jarvis.policy import Origin


class SharedSession(Protocol):
    """Minimal shared conversation-session contract implemented by `jarvis_host.session.Session`."""

    @property
    def channel(self) -> str:
        """Name of the current channel."""
        ...

    @property
    def path(self) -> Path:
        """File backing this session."""
        ...

    def expire_outside(self, conversation: Conversation) -> int:
        """Expire turns outside the conversation window."""
        ...

    def pull(self, mine: Conversation) -> Conversation | None:
        """Read newer turns from another channel."""
        ...

    def push(self, mine: Conversation, new: Sequence[Turn]) -> Conversation:
        """Merge the new turns into the shared conversation."""
        ...

    def claim(self, mine: Conversation) -> bool:
        """Try to acquire the session for this conversation."""
        ...

    def replace(self, mine: Conversation) -> None:
        """Replace the shared conversation."""
        ...


log = logging.getLogger(__name__)


class _OneMode:
    """The modes of an agent that has only the one it was made with."""

    mode = "normal"

    def current(self) -> str:
        return self.mode

    def setup(self, mode: str) -> Setup:
        raise NotImplementedError(mode)

    def switch(self, to: str, say: Callable[[str], None]) -> str:
        del say
        return f"This Jarvis has no {to} mode, only the {self.mode} one."

    def used(self) -> None:
        pass

    def rest(self, say: Callable[[str], None]) -> None:
        pass

    @staticmethod
    def answering() -> AbstractContextManager[object]:
        return contextlib.nullcontext()


class AgentBase:
    """The agent's wiring, limits and settings, and what it offers the model."""

    def __init__(  # ruff: ignore[too-many-parameters] - collaborators and keyword-only settings
        self,
        model: ChatModel,
        registry: Registry,
        system_prompt: str,
        audit: AuditLog,
        overrides: Mapping[str, str],
        *,
        clock: Callable[[], float] = boot_clock,
        pc_audio_source: str = PC_SPEAKERS,
        audio_authorized: Callable[[float | None], bool] = lambda _at: False,
        live_setup: bool = False,
        names: Sequence[str] = (),
        style: Callable[[], str] = lambda: "",
        notes: Callable[[], str] = lambda: "",
        language: Callable[[], str] = lambda: "",
        still_waiting_s: float = STILL_WAITING_S,
        limits: Limits | None = None,
        memory_file: Path | None = None,
        pictures: bool = False,
        actions: ActionRate | None = None,
        modes: Modes | None = None,
        shared: SharedSession | None = None,
        today: Callable[[], date] = date.today,
        transcript: Transcript | None = None,
        wall: Callable[[], float] = time.time,
        earlier: Callable[[str], Index] = lambda _skip: Index(),
        recall: Callable[[str], Recalled] | None = None,
    ) -> None:
        """Wire the agent to its model, operations, prompt, audit log and the owner's classes.

        `clock` counts time asleep (the boot clock), so the memory's idle time runs on through a
        suspend. `names` are what the
        assistant is called, so "Jarvis, pause" is the plain command "pause". `still_waiting_s` is
        how long a model load may take before the owner hears a second waiting line. `memory_file`
        keeps the conversation across sessions: it is read now and written after every request.
        `pictures` says whether the model can see pictures (Strata's picture reader is on).
        Nothing is asked before an action (ADR 0041): a call runs unless its tool is switched off
        (`deny`) or who asked may not make it.
        `actions` caps the side-effecting actions in a window (`boundaries.max_actions`); without
        it this agent counts its own, 30 in a minute. With `modes`, the agent follows the mode
        Jarvis is in (the prompt, operations and limits given here are the normal mode's), and
        the model may ask to switch it. With
        `shared` (`[channels] shared`), the other channel's turns join this conversation before
        each request, and this one's go to it. `today` gives the date the prompt's date line says.
        With `transcript`, every request, model answer, tool result and reply is kept in the
        session's transcript as it happens (ADR 0036). `wall` is the wall clock turns are dated by.
        `earlier` gives the index of earlier sessions but the one named (ADR 0037): it goes into
        the owner's own requests' prompt only, worked out once a conversation (`_follow_index`).
        `recall` looks the owner's own words up in long-term memory (ADR 0040): what it finds
        follows them in that request alone (`_recall`).
        """
        super().__init__()
        self._model = model
        self._registry = registry
        self._system = system_prompt
        self._audit = audit
        self._overrides = overrides
        self._limits = limits or Limits()
        self._schemas = tokens(json.dumps(registry.tool_schemas(every=True)))
        # The note naming the project folder the conversation is about, and the index of earlier
        # sessions with the session it was worked out for (`_follow_index`).
        self._folder, self._index = "", cast("tuple[str, Index] | None", None)
        self._style = (
            style  # the passing style's prompt note (`jarvis_host.persona`), read each request
        )
        # The owner's notes' prompt note (`jarvis_host.notes`), read each request, and the code
        # of the
        # language replies are in ("" for English).
        self._notes, self._language = notes, language
        self._style_seen = ""  # the style note alone, as last taken up
        # The last two: the index of earlier sessions, and long-term memory's lookup for a
        # request's words.
        self._today, self._transcript, self._wall, self._earlier, self._look_up = (
            today,
            transcript,
            wall,
            earlier,
            recall,
        )
        # The style note the prompt holds now, the system prompt the model last read
        # (`prime_if_changed`), and a lock held while a request runs, so no prime runs under it.
        # `_read_digest`: the prompt the model last read at a request's start (`_prompt_digest`).
        self._styled, self._read_digest, self._answering = "", "", threading.RLock()
        # Held while the model reads a request's start ahead (`prime_conversation`), and a digest
        # of what it read, "" once anything else was read since.
        self._priming, self._primed = threading.Lock(), ""
        # Forget the conversation once this request ends, and what the prompt and tools take.
        self._forget_next, self._fixed = False, tokens(system_prompt) + self._schemas
        # How many tokens the server counted for each estimated one (`_calibrate`).
        self._ratio = 1.0
        # Every mode's operations this agent worked with, and the tools whose `first_note` this
        # conversation has had.
        self._used: list[Registry] = [registry]
        self._introduced: set[str] = set()
        # One conversation with the chat (`shared`) is a session: it has no idle reset (ADR 0035).
        self._memory = Conversation(
            self._memory_budget(),
            0.0 if shared is not None else self._limits.memory_idle_s,
            reader=shared.channel if shared is not None else "",
        )
        # What was said in a call heard in PC audio, apart from the owner's conversation and
        # only in RAM: it is never saved or shared, and never read by the owner's requests.
        self._call = Conversation(self._memory_budget(), CALL_IDLE_S)
        self._memory_file = None if shared is not None else memory_file
        if self._memory_file is not None:
            self._memory.load(self._memory_file)
        self._last_used = 0
        # The tool groups the last remembered request had loaded (routed): the conversation's own.
        self._groups: tuple[str, ...] = ()
        self._call_groups: tuple[str, ...] = ()  # the same, for a call's conversation
        self._clock = clock
        self._pc_audio_source = pc_audio_source
        self._audio_authorized = audio_authorized
        self._names = tuple(names)
        self._still_waiting_s = still_waiting_s
        self._pictures = pictures
        self._written = [0, 0.0]  # tokens the model wrote this request, and the milliseconds
        self._actions = actions or ActionRate(None)
        self._modes: Modes = modes or _OneMode()
        self._live_setup = live_setup
        self._mode: str = "normal"
        self._switched = False  # this request already moved to another mode
        self._spoken = False  # the request in flight was handed over from speech
        # ... or began with Jarvis's own note of an answer, or is a job the owner set up earlier
        self._noted, self._scheduled = "", False
        self._ends = 0.0  # when the request in flight runs out of time
        # What wraps each of its model calls (`Hooks.model_turn`), while a request runs.
        self._turn_hook: Callable[[], AbstractContextManager[object]] | None = None
        self._shared_pictures = False  # the request in flight came with pictures
        self._shared = shared  # the conversation kept with the other channel, if any
        # The turns as last read from or written to it, kept so `_save_memory` knows its new ones.
        self._pulled: dict[int, Turn] = {}
        self._settling = False  # a reply still plays: the shared file waits for what was heard
        self._pull()
        self._follow_mode()

    def _follow_mode(self) -> None:
        """Use the current mode and refresh its setup when live settings changed."""
        mode = self._modes.current()
        same_mode = mode == self._mode
        if same_mode and not self._live_setup:
            return
        setup = self._modes.setup(mode)
        if same_mode and setup.registry is self._registry:
            return
        if not same_mode:
            self._registry.leave()  # what the mode left kept running (a dev server) ends with it
        self._mode = mode
        self._registry = setup.registry
        self._system = setup.system_prompt
        self._limits = setup.limits
        self._pictures = setup.pictures
        self._model = setup.model or self._model
        self._schemas = tokens(json.dumps(setup.registry.tool_schemas(every=True)))
        self._fixed = tokens(self._instructions()) + self._schemas
        self._set_budgets()
        self._last_used = 0
        if all(used is not setup.registry for used in self._used):
            self._used.append(setup.registry)

    def _set_budgets(self) -> None:
        """Give the conversations their budgets: a call and this side's view this side's own.

        The conversation shared with the other channel is kept to the larger of the two sides'
        budgets, so a side with less room never condenses what the other still reads; it reads
        its own view instead (`memory.view_of`).
        """
        own = self._memory_budget()
        self._call.budget = own
        if self._shared is None:
            self._memory.budget = own
            return
        channel = self._shared.channel
        self._memory.budgets[channel] = own
        others = {name: size for name, size in self._memory.budgets.items() if name != channel}
        self._memory.budget = shared_budget(replace(self._memory, budgets=others), own)

    def _memory_budget(self) -> int:
        """Return the room for the conversation: the setting, within what the window leaves.

        Unset, the setting is all the window leaves.

        The window must also hold the prompt and tool definitions, one reply and the request's
        own work (at least two tool results at their cap).
        """
        limits = self._limits
        work = 2 * tokens("x" * limits.tool_text_chars)
        window = int(
            max(0, limits.context_tokens - CONTEXT_MARGIN - limits.answer_tokens) / self._ratio
        )  # in estimated tokens
        room = window - self._fixed - work
        wanted = room if limits.memory_tokens is None else int(limits.memory_tokens / self._ratio)
        return max(0, min(wanted, room))

    def _model_turn(self) -> AbstractContextManager[object]:
        """Return what a model call of the request in flight runs inside (`Hooks.model_turn`)."""
        return self._turn_hook() if self._turn_hook is not None else contextlib.nullcontext()

    def set_system(self, prompt: str) -> None:
        """Give the model `prompt` as its instructions from the next request on."""
        self._system = prompt
        self._fixed = tokens(self._instructions()) + self._schemas
        self._set_budgets()

    def set_folder(self, folder: str) -> None:
        """Tell the model, from the next request on, which project folder the conversation is in.

        A coding app opens each conversation in a project; its requests ("the tests", "this
        repo") are about that folder. Whether Jarvis may read or write there is still the file
        boundary's to decide.
        """
        # The path is the coding app's (ACP's cwd), not the owner's words: data, made inert.
        self._folder = (
            f'\n\nThis conversation was opened in the project folder <data origin="client">'
            f"{inert(folder)}</data>: requests about the project, its code or its files mean "
            "that folder unless they name another."
            if folder
            else ""
        )
        self._fixed = tokens(self._instructions()) + self._schemas
        self._set_budgets()

    def _instructions(self, *, owner: bool = True) -> str:
        """Return the prompt, today's date, the folder's and style's notes, then the index.

        The index of earlier sessions is for the `owner`'s own request only, none for anyone else's.

        The server keeps pinned everything before the date line (`date_line`): what changes, the
        date each day and the notes whenever the owner changes them, comes after it, so a change
        reads only those lines again, never the prompt and the tools.
        """
        index = self._index[1].text if owner and self._index is not None else ""
        return self._system + date_line(self._today()) + self._folder + self._styled + index

    def _follow_index(self) -> None:
        """Work out the index of earlier sessions once a conversation, and keep it as it is.

        Kept byte for byte while the conversation goes on, so a session started elsewhere does
        not change the prompt in the middle of one; worked out again whenever the session
        changes: forgotten, expired, or begun (one worked out at a prime, before the session had
        an id, is worked out again for it, the same unless a session ended meanwhile).
        """
        session = self._memory.session
        if self._index is not None and self._index[0] == session:
            return
        index = self._earlier(session)
        if self._registry.web_root and index.text:
            _, tag, body = index.text.partition('<data origin="transcript">')
            index = Index(
                "\n\nEarlier chats by tag. Use only on explicit reference.\n" + tag + body,
                index.sessions,
            )
        changed = self._index is None or self._index[1].text != index.text
        self._index = (session, index)
        if changed:
            self._fixed = tokens(self._instructions()) + self._schemas
            self._set_budgets()

    def _follow_style(self) -> None:
        """Take up the style and notes the owner set since the last request (`jarvis_host.persona`).

        A new style makes a call heard in PC audio forget what it heard: its remembered replies
        are in the old style, and the model copies them over the new note. New notes do not.
        """
        style = self._style()
        note = style + self._notes()
        if note != self._styled:
            if style != self._style_seen and self._call.turns:
                self._call.clear()
                self._audit.record("call_memory_cleared", reason="style")
            self._style_seen = style
            self._styled = note
            self._fixed = tokens(self._instructions()) + self._schemas
            self._set_budgets()

    def thinking_effort(self, mode: str) -> str | None:
        """Return the effort the next request starts at in `mode`, or None when not in it now.

        In the mode it is in, it is this agent's own (`set_thinking` included); another mode's is
        known only from its config, so None says to work it out there.
        """
        if mode != self._mode:
            return None
        thinking = self._limits.thinking
        return "none" if thinking is None else thinking.effort

    def set_context_window(self, tokens: int) -> None:
        """Recompute the history budget when a remote model reports a different window."""
        if tokens > 0 and tokens != self._limits.context_tokens:
            self._limits = replace(self._limits, context_tokens=tokens)
            self._set_budgets()

    def set_thinking(self, section: AgentConfig) -> None:
        """Think as `section` says (its effort, caps and ceiling) from the next request on."""
        fresh = Limits.of(section, self._limits.context_tokens)
        self._limits = replace(self._limits, thinking=fresh.thinking, raised=fresh.raised)
        # An answer's room includes its thinking.
        self._set_budgets()

    @property
    def memory(self) -> Conversation:
        """The remembered conversation (read it; change it through `forget` and `compact`)."""
        return self._memory

    def context_use(self) -> ContextUse:
        """Return how full the model's context is."""
        memory = self._memory.cost()
        return ContextUse(
            used=self._last_used or round((self._fixed + memory) * self._ratio),
            estimated=not self._last_used,
            window=self._limits.context_tokens,
            fixed=self._fixed,
            memory=memory,
            memory_budget=self._memory.budget,
            turns=len(self._memory.turns),
            summarized=bool(self._memory.summary),
        )

    def _keep_request(
        self,
        session: str,
        text: str,
        source: tuple[Origin, Request, int],
        pictures: Sequence[Picture],
    ) -> None:
        """Start the request's record in its session's transcript, with its pictures.

        With the owner's own words of it apart (`Request.words`) and how it came: scheduled,
        begun by a note, or holding `pasted` characters (a paste of any length).
        """
        if self._transcript is None:
            return
        origin, request, pasted = source
        self._transcript.user(
            session,
            text,
            origin=origin.value,
            words=request.words,
            pictures=pictures,
            how={"scheduled": request.scheduled, "noted": request.noted, "pasted": pasted},
        )

    def release_operations(self) -> None:
        """Stop resources that the registries own, without forgetting a conversation."""
        for registry in self._used:
            registry.leave()

    def _reset_operations(self) -> None:
        """Make the operations of every mode used forget what they kept from the conversation."""
        self._introduced.clear()
        for registry in self._used:
            registry.reset()

    def _pull(self) -> None:
        if self._shared is None:
            return
        self._set_budgets()  # this side's room, recorded in the shared file with its next write
        try:
            theirs = self._shared.pull(self._memory)
        except OSError as exc:
            log.warning("the shared conversation could not be read: %s", exc)
            return
        if theirs is None:
            return
        if theirs is self._memory:  # the file could not be read: this side's was written over it
            self._pulled = {id(turn): turn for turn in theirs.turns}
            return
        unwritten = self._unwritten()  # a write that failed: they go after the other side's
        # Another conversation: the other side forgot this one or resumed an older one.
        replaced = theirs.era != self._memory.era
        self._pulled = {id(turn): turn for turn in theirs.turns}
        for turn in unwritten:
            theirs.add(turn)
        self._memory = theirs
        self._set_budgets()
        if replaced:
            # What this side's operations kept (the addresses its searches found) belonged to
            # the conversation that is gone, as when this side forgets it itself.
            self._reset_operations()
        self._audit.record("conversation_read", turns=len(theirs.turns))

    def _unwritten(self) -> list[Turn]:
        """Return the turns of this side's conversation the shared file does not have yet."""
        return [turn for turn in self._memory.turns if id(turn) not in self._pulled]

    def _after_prime(self, wait_s: float) -> None:
        """Wait, at most `wait_s`, for a read-ahead under way: the call then reads only the rest.

        Any call after it changes what the server holds, so the next wake word reads again.
        """
        if self._priming.acquire(timeout=min(threading.TIMEOUT_MAX, max(0.0, wait_s))):
            self._priming.release()
        self._primed = ""

    def _prompt_digest(self) -> str:
        """Return a digest of what a request's first call starts with, as it would be sent now.

        The instructions with the style and notes the owner set since (not yet taken up), the
        mode's tools and how hard the model thinks: a change to any makes the server read it
        all again.
        """
        thinking = self._limits.thinking
        head = [
            self._system,
            date_line(self._today()),
            self._folder,
            self._style() + self._notes(),
            self._index[1].text if self._index is not None else "",
            self._offered(()),
            None if thinking is None else thinking.effort,
        ]
        return hashlib.sha256(json.dumps(head, sort_keys=True).encode()).hexdigest()

    @property
    def _routed(self) -> bool:
        """Whether a request starts with only the core tools (`tools = "routed"`)."""
        return self._limits.tools == "routed" and self._registry.get(USE_TOOLS) is not None

    def _offered(self, loaded: tuple[str, ...]) -> list[dict[str, Any]]:
        """Return the tools a model call is offered: all of them, or, routed, the core and `loaded`.

        The order never depends on the order the groups were asked for (`Registry.tool_schemas`),
        so the calls of a request, and of the next one that asks for the same groups, share the
        longest start the server can reuse.
        """
        return self._registry.tool_schemas(loaded if self._routed else None)

    @staticmethod
    def _arguments(function: Mapping[str, Any]) -> object:
        """Return a call's arguments as JSON data, read from text when the model sent text.

        Text that is not JSON, holds a number too long to read or nests too deeply raises what
        `json.loads` raises (`ValueError`, `RecursionError`).
        """
        raw = function.get("arguments")
        if raw is None:
            return {}
        return json.loads(raw or "{}") if isinstance(raw, str) else raw

    @staticmethod
    def _repeated(calls: list[dict[str, Any]]) -> bool:
        """Whether a lone `no_action` call asks for its reply more than once (`repeat`)."""
        if len(calls) != 1:
            return False
        try:
            args = obj(AgentBase._arguments(obj(calls[0].get("function"))))
        except ValueError, RecursionError:
            return False
        count = args.get("repeat", 1)
        return isinstance(count, int) and count > 1
