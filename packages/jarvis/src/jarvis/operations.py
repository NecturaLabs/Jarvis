"""Typed operations: a name, a JSON schema for its arguments, a class and an executor."""

import json
import math
import os
import re
from contextlib import AbstractContextManager, contextmanager, nullcontext, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from itertools import starmap
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, NamedTuple, Self, cast

from jarvis import operationdata
from jarvis.contract import LIMITS, REPLIES, TEXTS
from jarvis.grounding import MAX_KEPT, plain, taken_from
from jarvis.jsonutil import unbroken
from jarvis.numbersource import Sources, unsourced
from jarvis.policy import Origin
from jarvis.redact import named_plainly
from jarvis.toolgroups import CORE, CORE_NAME, GROUPS, ToolGroup

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Generator, Iterable, Mapping
    from fractions import Fraction

    from jarvis.pictures import Picture
    from jarvis.shortcuts import Shortcut

MAX_STRING = 200
# The agent's own arguments of a look-up, never the operation's (#120): a line the model says
# about its work while the call runs, and how deep the request's research goes.
PROGRESS = "progress"
DEPTH = "depth"
THOROUGH = "thorough"
MAX_PROGRESS = LIMITS["progress_line"]["characters"]  # of one such line
AGENT_ARGS = frozenset({PROGRESS, DEPTH})
# How the voice prompt tells the model to use them (`prompts/voice.md`): each schema stays short,
# since every narrated look-up carries it in every first call.
_AGENT_ARGS: Final = operationdata.AGENT_ARGUMENTS
MAX_INTEGER = 2**31 - 1
_SAID: Final = TEXTS["argument"]
# The agent's `<data origin="…">` and `</data>` around outside text, at the longest origin's name.
DATA_WRAP_CHARS = len('<data origin=""></data>') + max(len(origin.value) for origin in Origin)


def inert(text: str) -> str:
    """Return outside text with its angle brackets spelled out, so it cannot close its wrapper."""
    return text.replace("<", "&lt;").replace(">", "&gt;")


def reached(result: Result, body: str) -> bool:
    """Return whether the model got all of a result: never when only its start is in `body`."""
    data = inert(result.text)
    return body == data or body.startswith(f'<data origin="{result.origin.value}">{data}</data>')


def one_line(text: str) -> str:
    """Return model-written text for a window: one line, each control character a space.

    A terminal acts on escape sequences, so words the model wrote for the owner to read carry none.
    """
    return " ".join("".join(ch if ch.isprintable() else " " for ch in text).split())


def inert_chars(text: str) -> int:
    """Return how long `text` is once `inert` spells out its angle brackets."""
    return len(text) + 3 * (text.count("<") + text.count(">"))


def cut_inert(text: str, room: int) -> str:
    """Return the longest start of `text` that `inert` keeps within `room` characters.

    A result read in parts is sized with this, so the agent's own cut at a tool result's cap
    never takes the line that says where the next part starts.
    """
    if inert_chars(text) <= room:
        return text
    used = 0
    for index, char in enumerate(text):
        used += 4 if char in "<>" else 1
        if used > room:
            return text[:index]
    return text


class UncertainOutcomeError(Exception):
    """An operation may or may not have taken effect (a timeout after the request was sent).

    The model is told what the call was, by its summary. `origin` says where that has words from: a
    window's title is not Jarvis's own.
    """

    def __init__(self, message: str, *, origin: Origin = Origin.TOOL_STATUS) -> None:
        """Keep the message, and the origin of the words in the call's summary."""
        super().__init__(message)
        self.origin = origin


class ArgumentError(ValueError):
    """A tool call's arguments do not match the operation's schema."""


class OperationStoppedError(Exception):
    """An operation stopped part way because its request was cut short or silenced (`sing`).

    Nothing it would have done was done; the message says what was stopped.
    """


class OperationError(Exception):
    """An operation tried and could not do what was asked; the message is what the model is told.

    The message is the reason and at most one next step (`wording`); the agent adds `Failed:`.
    `origin` says where the message's words come from: Jarvis's own status text unless the
    operation passes on text an outside service wrote. `note` is Jarvis's own word to the model
    about the call (how to read on, what to try), kept outside the data wrapper of outside text.
    """

    def __init__(
        self,
        message: str,
        *,
        origin: Origin = Origin.TOOL_STATUS,
        note: str = "",
        category: str = "",
    ) -> None:
        """Keep the message, the origin of its words and Jarvis's own note."""
        super().__init__(message)
        self.origin = origin
        self.note = note
        self.category = category


class OperationRefusedError(OperationError):
    """An operation would not do what was asked: the request's origin or a boundary forbids it.

    The agent adds `Refused:` instead of `Failed:`; nothing was tried.
    """


class OperationNudgeError(OperationRefusedError):
    """A refusal that is only a nudge: the same call may be made again once the model has read it.

    The agent does not hold the refused call against it as a repeat.
    """


REMEMBERED = "memory"  # the origin of outside text a request remembers from earlier turns
REMEMBERED_LISTING = "memory-process"  # ... when all of it was process listings
REMEMBERED_PRIVATE = "memory-private"  # ... when some of it came from the owner's files or calls
REMEMBERED_OWN = "memory-own"  # ... when all of it came from the PC itself (`policy.ON_THE_PC`)
REMEMBERED_ORIGINS = frozenset({REMEMBERED, REMEMBERED_LISTING, REMEMBERED_PRIVATE, REMEMBERED_OWN})

# What a request remembers of the refusals it gave once (`Request.refuse_once`).
MAX_ONCE = 64


class FileReference(NamedTuple):
    """One structural path in a delivered result, distinct from text supplied by a file."""

    path: str
    revision: str
    source: str
    namespace: str = "local"
    spelling: str = ""


def place_of(path: str, root: str) -> str:
    """Return where a write to `path` lands, "" when that cannot be told.

    As the file tools find it (`Boundary`): a path without a folder is in Jarvis's own, `root`, and
    links are followed.
    """
    try:
        named = Path(path.strip()).expanduser()
        return os.path.realpath(Path(root, named)) if root or named.is_absolute() else ""
    except OSError, RuntimeError, ValueError:  # another user's home, or no path at all
        return ""


def _project(place: str, root: str) -> tuple[str, ...]:
    """Return the folder just inside `root` that holds `place`, or `root` itself; () outside it."""
    path = Path(place)
    if not root or not place or ".." in path.parts or not path.is_relative_to(root):
        return ()
    return (root, *path.relative_to(root).parts[:-1][:1])


class Heard(NamedTuple):
    """Outside text a request read, kept to tell a target the owner named from one a page wrote.

    `listing` is set for what prints paths on the PC (`list_dir`, `search_files`, the heading of a
    file read): `entries` are the paths Jarvis printed itself, `prose` the text besides them.
    """

    origin: str
    text: str
    listing: bool = False
    entries: tuple[FileReference, ...] = ()
    prose: str = ""

    def besides(self, path: str) -> str:
        """Return the text a `path` that a listing printed is compared with.

        Never the names in the listing, nothing of a file about itself, and nothing of the files of
        a project in Jarvis's own folder about another of it: a command may change those as well.
        """
        if not self.listing:
            return self.text
        root = self.entries[0].namespace if self.entries else ""
        place = place_of(path, root)
        itself = bool(self.entries) and all(
            (place and place == ref.path) or (ref.source == "read_file" and path == ref.spelling)
            for ref in self.entries
        )
        project = _project(place, root)
        shared = project and all(_project(ref.path, root) == project for ref in self.entries)
        return "" if itself or shared else self.prose

    def mentions_path(self, root: str, target: str, relative: str) -> bool:
        """Keep both representations of outside data, excluding only the target's own label."""
        text = self.text
        if self.listing and self.origin == Origin.FILE.value:
            names = [
                ref.spelling for ref in self.entries if ref.namespace != root or ref.path != target
            ]
            text = "\n".join([self.prose, *names])
        displayed = inert(text)
        if displayed != text:
            text = f"{text}\n{displayed}"
        folded = plain(text)
        for spelling in {relative, inert(relative)}:
            leaf = plain(spelling.rsplit("/", 1)[-1])
            if (leaf.strip() and leaf in folded) or taken_from(spelling, "", [(self.origin, text)]):
                return True
        return False


def heard_row(heard: Heard) -> dict[str, object]:
    """Return an outside text as a checkpoint keeps it; `heard_again` reads it."""
    row: dict[str, object] = {
        "origin": heard.origin,
        "text": heard.text,
        "listing": heard.listing,
    }
    if heard.listing:
        row.update(entries=[list(ref) for ref in heard.entries], prose=heard.prose)
    return row


def heard_again(row: dict[str, Any]) -> Heard:
    """Return the outside text of a row `heard_row` wrote, or of an older one."""
    origin, text = str(row.get("origin", "")), str(row.get("text", ""))
    entries = row.get("entries")
    if not isinstance(entries, list) or not isinstance(row.get("prose"), str):
        return Heard(
            origin,
            text,
            bool(row.get("listing")),
            (),
            text,
        )
    refs: list[FileReference] = []
    for ref in entries:
        if (
            not isinstance(ref, list)
            or len(ref) != len(FileReference._fields)
            or not all(isinstance(v, str) for v in ref)
        ):
            return Heard(origin, text)
        refs.append(FileReference(*ref))
    return Heard(origin, text, bool(row.get("listing")), tuple(refs), row["prose"])


@dataclass(frozen=True, eq=False, slots=True)
class Request:
    """The request the agent is handling, while it handles it.

    Each request is its own object, equal only to itself, so an operation can keep what it showed
    the owner in one request and refuse to act on it in another. `foreign` says the request was
    heard in PC audio, not from the owner. `outside` holds the origins of the outside text that
    came into the request so far (`"memory"` for outside text it remembers). `words` are the
    owner's own words of the request: none for one heard in PC audio or handed over with outside
    text behind it, a paste included (ADR 0041); with the words the owner
    typed into it while it ran (`steered`). `time_left` says how many seconds the request has left
    before its time limit (`agent.max_seconds`), for an operation that waits as long as it is asked
    (`pc_audio_listen`). `cancelled` turns true when the request is cut short (the owner spoke over
    Jarvis, Jarvis was paused or is stopping), for an operation that runs long, and `hushed` when
    nothing more of it can be heard (`jarvisctl hush` too), for one that makes a sound (`sing`). An
    operation making a sound runs inside `making_sound()`, so the voice listens for the wake word
    meanwhile, as it does while it speaks. `scheduled` marks a request run when a job fell due: the
    owner did not ask for it just now. `message` counts the model's messages whose calls have run,
    so an operation can tell a result the model has read (an earlier message) from one written
    beside the call in the same message (`pc_window` acts only on a listing the model has seen).
    `noted` says which note began the request ("answer", "timed_out", "closed"), none otherwise:
    `owner_asked` identifies a direct owner request. `delegated` marks a request heard in an
    audio source during an explicit owner grant, without changing who spoke. `pc_overlap` marks
    one kept as the owner's that came just after PC audio played (#86): a caller's echo the check
    missed may be what asked, so what would pass the owner's words on refuses it. Tools that can
    act for the owner check `may_act_for_owner`. `sources` holds the numbers someone gave the model,
    so an operation can tell them from ones it made up (`calculate`, `numbersource`); `refused`
    is what an operation refused once in the request, and in which message (`refuse_once`).
    `sandboxed` marks a request heard in PC audio, while the sandbox is the profile in use
    (ADR 0043), as it is seen by an operation declared `contained`: it counts as the owner's own,
    since what the operation changes is the sandbox's and nothing of the owner's. The agent makes
    that copy for the one call (`Request.as_contained`); no other operation sees it. `said` is what
    that request said, kept only to tell such an operation what its words name (`asked_words`): it
    is no owner's words, so `words` and the checks that read them leave it out.
    `told` holds what an operation already told the model in this request, so it can answer the
    same again without the work (`memory_search` of an empty store).
    `heard_text` is the outside text the request read, as the model read it, with the origin of
    each (at most `keeps` characters, the newest), kept in memory for the gate to tell
    a target the owner named from one a page wrote (ADR 0042); never logged or saved, and left out
    of its repr. `printed` holds the paths the listings it read printed. `before` holds the calls
    (arguments as made) that ran before any outside text came into the request, by tool, so a call
    with no target to compare (power, a volume level) can be told from one a page asked for;
    outside text a request only remembers (`REMEMBERED_ORIGINS`) is not counted, as the request is
    the owner's new words.
    """

    foreign: bool
    outside: set[str] = field(default_factory=set[str])
    typed: str = ""
    steered: list[str] = field(default_factory=list[str])
    time_left: Callable[[], float] = field(default=lambda: math.inf)
    cancelled: Callable[[], bool] = field(default=lambda: False)
    hushed: Callable[[], bool] = field(default=lambda: False)
    making_sound: Callable[[], AbstractContextManager[None]] = field(default=nullcontext)
    scheduled: bool = False
    noted: str = ""
    delegated: bool = False  # PC audio with an explicit owner grant, still foreign
    pc_overlap: bool = False  # the owner's, but PC audio played just before (#86)
    tell: Callable[[str], None] = field(default=lambda _words: None)  # given what is `added`
    sandboxed: bool = False  # heard in PC audio, run as the owner's by a contained operation
    said: str = field(default="", repr=False)  # what a request heard in PC audio said (ADR 0043)
    # The numbers someone gave the model, not the model: the agent adds what the owner pasted,
    # the conversation it remembers and the results it reads (`numbersource.Sources`).
    sources: Sources = field(default_factory=Sources)
    # What an operation refused once in this request, with the model's message it was refused in:
    # at most `MAX_ONCE` keys, none dropped (`refuse_once`).
    refused: dict[str, int] = field(default_factory=dict[str, int])
    told: set[str] = field(default_factory=set[str])
    lost_sources: set[str] = field(default_factory=set, repr=False)
    keeps: int = MAX_KEPT
    heard_text: list[Heard] = field(default_factory=list[Heard], repr=False)
    printed: set[str] = field(default_factory=set[str], repr=False)
    before: dict[str, list[dict[str, Any]]] = field(default_factory=dict[str, list[dict[str, Any]]])
    first_outside: list[str] = field(default_factory=list[str])
    # Held in lists: the rest is frozen. Messages run, calls in the running message, actions tried.
    _messages: list[int] = field(default_factory=lambda: [0, 1, 0])
    _waited: list[float] = field(default_factory=lambda: [0.0])

    def __post_init__(self) -> None:
        """Take the owner's words the request begins with as numbers someone gave the model."""
        self.sources.give(self.typed)

    @property
    def owner_asked(self) -> bool:
        """Whether the owner asked for this request just now: not PC audio, not begun by a note.

        A request begun by the note that a question went unanswered (`noted` "timed_out" or
        "closed") has no words of the owner's: Jarvis goes on by itself. One begun by the owner's
        pick (`noted` "answer") is their choice, so it counts.
        """
        return (not self.foreign or self.sandboxed) and self.noted not in {"timed_out", "closed"}

    def as_contained(self) -> Request:
        """Return this request as a contained operation in the sandbox sees it (`sandboxed`).

        The copy shares this request's lists, so what the operation notes (a message, an outside
        origin, a refusal) is noted on this request too.
        """
        return replace(self, sandboxed=True)

    @property
    def may_act_for_owner(self) -> bool:
        """Whether tools can act for the owner, even on explicitly delegated audio."""
        return self.owner_asked or self.delegated

    @property
    def message(self) -> int:
        """How many of the model's messages have had their calls run, the running one included."""
        return self._messages[0]

    @property
    def beside(self) -> int:
        """How many calls the running message holds, this one included."""
        return self._messages[1]

    @property
    def acted(self) -> bool:
        """Whether a call that could change something was already tried in this request."""
        return self._messages[2] > 0

    def next_message(self, calls: int = 1) -> None:
        """Note that the `calls` of the model's next message are about to run."""
        self._messages[0] += 1
        self._messages[1] = calls
        self.sources.commit()  # the results of the messages before it were read by this one

    def note_action(self) -> None:
        """Note that a call that could change something was tried."""
        self._messages[2] += 1

    def waited(self, seconds: float) -> None:
        """Note that a call waited `seconds` for the owner, time the request's limit leaves out."""
        self._waited[0] += max(0.0, seconds)

    def take_waited(self) -> float:
        """Return the seconds waited for the owner since the last call, and start counting again."""
        seconds, self._waited[0] = self._waited[0], 0.0
        return seconds

    @property
    def words(self) -> str:
        """The owner's own words of the request, with those typed into it while it ran."""
        return "\n".join(part for part in (self.typed, *self.steered) if part)

    @property
    def asked_words(self) -> str:
        """The words that ask for a change: the owner's own, or in the sandbox what PC audio said.

        For a contained operation whose change stays in the sandbox (`set_persona` naming a
        language). `words` stays the owner's own: a caller's never are.
        """
        if self.sandboxed and self.said:
            return "\n".join(part for part in (self.said, *self.steered) if part)
        return self.words

    def unsourced(self, operands: Iterable[Fraction]) -> list[Fraction]:
        """Return the numbers among `operands` that need a source and no one gave the model.

        A number is given when it is in the owner's words of the request (and what they pasted or
        attached), in a result the model read before the message that called this, or in the
        conversation it remembers; `numbersource` says how a number may be written.
        """
        return unsourced(self.sources, operands)

    def refuse_once(self, key: str) -> bool:
        """Return whether to refuse `key` now, and remember it: once per request, then it may run.

        A call made again in a later message of the model than the refusal runs, as the model has
        read the refusal; one in the same message was written before it. A request holds at most
        `MAX_ONCE` refusals and forgets none: past them a new key is not refused, so a retry can
        always run, and a nudge is missed only after that many.
        """
        said = self.refused.get(key)
        if said is not None:
            return said == self.message
        if len(self.refused) >= MAX_ONCE:
            return False
        self.refused[key] = self.message
        return True

    @property
    def read_outside(self) -> bool:
        """Whether outside text came into this request itself, not only the conversation's."""
        return bool(self.first_outside)

    def saw(
        self,
        origin: str,
        text: str = "",
        *,
        printed: Iterable[str] | None = None,
        entries: tuple[FileReference, ...] = (),
        prose: str = "",
    ) -> None:
        """Note that text of `origin` came into the request, and keep `text` to compare with.

        `printed` is given for a listing of paths: the paths (in plain form) it printed.
        """
        self.outside.add(origin)
        if origin in REMEMBERED_ORIGINS:
            return
        if not self.first_outside:
            self.first_outside.append(origin)
        if text:
            self.heard_text.append(
                Heard(origin, text[: self.keeps], printed is not None, entries, prose[: self.keeps])
            )
            kept = sum(len(heard.text) for heard in self.heard_text)
            if len(text) > self.keeps:
                self.lost_sources.add(origin)
            while kept > self.keeps and len(self.heard_text) > 1:
                removed = self.heard_text.pop(0)
                self.lost_sources.add(removed.origin)
                kept -= len(removed.text)
        if printed is not None:
            self.printed.update(printed)

    def ran(self, tool: str, args: dict[str, Any]) -> None:
        """Note that a call to `tool` was allowed to run: before outside text, it is noted."""
        if not self.first_outside:
            self.before.setdefault(tool, []).append(dict(args))

    def added(self, words: str) -> None:
        """Note words the owner typed into the request while it ran, as their own."""
        self.steered.append(words)
        self.sources.give(words)
        self.tell(words)

    def take_over(self, heard: str, *, pc_overlap: bool) -> None:
        """Make a request PC audio began the owner's: the owner spoke over it (ADR 0008).

        From now on it acts with the owner's authority. What PC audio said in it (`heard`) stays
        outside text with its origin, so a side effect it steered is refused as for any owner's
        request that read outside text (ADR 0042); the owner's words carry their own mark
        (`pc_overlap`). A frozen record changes only here, once.
        """
        if not self.foreign:
            return
        changed = {
            "foreign": False,
            "delegated": False,
            "pc_overlap": pc_overlap,
        }
        for name, value in changed.items():
            # The record is frozen so nothing else changes whose it is; this is its one change.
            object.__setattr__(self, name, value)  # ruff: ignore[unnecessary-dunder-call] - frozen
        self.saw(Origin.PC_AUDIO.value, heard)


@dataclass(frozen=True, slots=True)
class Notice:
    """Words that join a request in progress and are not the owner's own typed words.

    An answer the owner picked from options the model wrote, or Jarvis's own note that a question
    went unanswered. `origin` says whose words they are (Jarvis's own status text unless it
    passes on outside text) and `kind` names what happened, for the audit log. The agent shows
    them to the model but never counts them as the owner's words (`Request.words`), except `words`:
    what the owner typed under Other, which is theirs. `outside` holds the origins of the outside
    text a question was written after (`Question.outside`): the request the notice starts or joins
    counts as holding it, as the request that wrote the question did.
    """

    text: str
    kind: str
    origin: Origin = Origin.TOOL_STATUS
    words: str = ""
    outside: frozenset[str] = frozenset()


_CURRENT: ContextVar[Request | None] = ContextVar("jarvis_request", default=None)


def current_request() -> Request | None:
    """Return the request being handled, or None outside one."""
    return _CURRENT.get()


@contextmanager
def contained_call() -> Generator[None]:
    """Run the block with the current request seen as a contained operation sees it.

    A request heard in PC audio becomes `Request.sandboxed` (ADR 0043); the owner's own request
    is left as it is. The agent wraps only a contained operation's `run` in it, in the sandbox.
    """
    request = _CURRENT.get()
    if request is None or not request.foreign:
        yield
        return
    token = _CURRENT.set(request.as_contained())
    try:
        yield
    finally:
        _CURRENT.reset(token)


@contextmanager
def handling(request: Request) -> Generator[Request]:
    """Mark everything run inside as part of `request`, in a thread that has none of its own."""
    token = _CURRENT.set(request)
    try:
        yield request
    finally:
        _CURRENT.reset(token)


@contextmanager
def request_scope(  # ruff: ignore[too-many-parameters] - the request's fields, keyword-only
    *,
    foreign: bool,
    words: str = "",
    time_left: Callable[[], float] = lambda: math.inf,
    cancelled: Callable[[], bool] = lambda: False,
    scheduled: bool = False,
    hushed: Callable[[], bool] = lambda: False,
    making_sound: Callable[[], AbstractContextManager[None]] = nullcontext,
    noted: str = "",
    delegated: bool = False,
    pc_overlap: bool = False,
    said: str = "",
    tell: Callable[[str], None] = lambda _words: None,
    keeps: int = MAX_KEPT,
) -> Generator[Request]:
    """Mark everything run inside as part of one new request; `words` are the owner's own.

    `tell` is given those the owner adds while it runs. `keeps` is how much outside text it keeps.
    """
    request = Request(
        foreign,
        typed=words,
        said=said,
        time_left=time_left,
        cancelled=cancelled,
        scheduled=scheduled,
        hushed=hushed,
        making_sound=making_sound,
        noted=noted,
        delegated=delegated,
        pc_overlap=pc_overlap,
        tell=tell,
        keeps=keeps,
    )
    with handling(request):
        yield request


class Lyric(NamedTuple):
    """A word a sound says, and the seconds from the sound's start it is heard in."""

    start: float
    end: float
    text: str


@dataclass(frozen=True, slots=True)
class Sound:
    """A sound an operation made for the owner to hear, a song: int16 mono samples at `rate`.

    `lyrics` are the words it says and when, so the voice's check for its own wake word reads
    each stretch of it with the words heard there. It plays `times` times over, back to back.
    """

    pcm: bytes
    rate: int
    lyrics: tuple[Lyric, ...] = ()
    times: int = 1

    @property
    def words(self) -> str:
        """The words it says, in order."""
        return " ".join(lyric.text for lyric in self.lyrics)


@dataclass(frozen=True, slots=True)
class Result:
    """What an operation returns to the model, with the origin of its text.

    `spoken` is a finished sentence for the owner. An operation sets it when its result needs no
    wording by the model, which lets a shortcut request be answered without the model; `written`
    is that answer laid out in Markdown, for a window that shows the reply instead. `picture`
    is a picture file the chat shows (with its `caption`), from Jarvis's own picture folder.
    `acted` marks a result that is not `ok` although the operation did act: a command ran but
    exited non-zero, a program was asked to stop but is still running, a program started but its
    window did not show where asked. A reply may then say what was done. `quiet` ends the
    request with nothing said: the owner asked for silence. `effort` asks the agent to let the
    model think that hard for the rest of the request (`think_harder`); the agent decides.
    `sound` is played to the owner in the reply, after the words spoken before it; a channel
    that cannot play sound turns the result into a failure the model is told about.
    `mode` asks the agent to go on in that mode, on that mode's model (`switch_model`).
    `groups` asks the agent to offer those tool groups for the rest of the request (`use_tools`).
    `look` is a picture the model is to see next (a screenshot, a picture file), when it can see
    pictures; the agent adds it to the conversation as outside data, and says in the result's
    text whether it did. `looks` are several such pictures, in order (a video's frames).
    `delivered` is told the result as the model got it, cut to the agent's cap (and wrapped, for
    outside text), so an operation can hold to what was really read.
    `note` is Jarvis's own word to the model about the result (how to read on, what to try next):
    it follows the data wrapper when `text` is outside text, so it is never read as data.
    `uncertain` marks a result for a call that may or may not have taken effect
    (`UncertainOutcomeError`): the agent remembers and shares it as "uncertain", counts it as an
    action tried, and never tells the model that nothing changed.
    """

    text: str
    origin: Origin = Origin.TOOL_STATUS
    ok: bool = True
    spoken: str = ""
    written: str = ""
    picture: str = ""
    caption: str = ""
    acted: bool = False
    quiet: bool = False
    effort: str = ""
    sound: Sound | None = None
    mode: str = ""
    groups: tuple[str, ...] = ()
    look: Picture | None = None
    looks: tuple[Picture, ...] = ()
    delivered: Callable[[str], object] | None = None
    note: str = ""
    uncertain: bool = False
    entries: tuple[FileReference, ...] = ()
    prose: str = ""
    file_report: str = ""
    category: str = ""
    dispatched: bool = False
    source: str = ""
    exit_code: int | None = None
    truncated: bool = False

    def __post_init__(self) -> None:
        """Keep no lone surrogate (a non-UTF-8 file name): the text is sent, saved and logged."""
        for name in ("text", "spoken", "written", "caption", "note", "prose"):
            value = getattr(self, name)
            if (clean := unbroken(value)) != value:
                object.__setattr__(self, name, clean)


@dataclass(frozen=True, slots=True)
class Operation:
    """One thing Jarvis can do. `parameters` is a JSON schema object with only flat properties.

    `prepare` runs on the validated arguments once the policy has not refused the call. It
    returns the arguments the call will run with, so an operation that acts on "whatever is
    current" binds the exact target the audit log records.
    `shortcuts` are the phrasings that mean this operation without the model's help.
    `hashed` names the arguments the audit log keeps only as a SHA-256 and a length, never as
    text. `withheld` names more of them for one call: an address with a secret in it. `kept_text`
    returns a result's text as the log may hold it. `verbatim` names the string arguments kept
    exactly as written, not trimmed: file text, whose leading spaces and line breaks matter. With
    `audit_text=False` the audit log keeps a result's text only as a SHA-256 and a length (a shell
    command's output can hold anything the owner's user can read).
    `clamped` names the number arguments that are amounts: a value past either end of its range
    is brought to that end instead of refused (a volume of 200 is the most, 100). Never a number
    that picks something (an id, a PID, a listed number): the nearest one is another thing.
    `concurrent` lets the agent run the call beside the other `concurrent` calls of the same
    model message; only a read-only operation whose `run` is safe in several threads at once
    may set it. `serious` says, for one call's validated arguments, why that call is serious
    (power off the PC, a command that deletes or publishes), or "" when it is not: nothing asks
    about it (ADR 0041), but it is refused for a request heard in PC audio, made at the microphone
    just after PC audio played (ADR 0033), or made by a scheduled job.
    `offered` says whether the model is offered the operation now; without it the operation is
    always offered. A tool list that changes between requests makes the server read the whole
    prompt again, so use it only for what changes rarely.
    `first_note` is Jarvis's own word on how to use the tool (the two lines of its skill that decide
    a call): the agent adds it after the data wrapper of the tool's first successful result in a
    conversation, once, and again after the conversation is forgotten.
    `slow` marks an operation that usually takes more than a second (it waits on the web or a
    picture): a voice says what it is doing as it starts, rather than leave the owner in silence.
    `in_parts` says how a call too long for one answer is sent as several ("one verse in each
    call"), for an operation whose text has no `append`; "" when it cannot be split. `cut_args`,
    for such an operation whose parts stand alone, reads the text of arguments the length of one
    answer cut off and returns the arguments of the part that arrived whole (None when too little
    did): the call then runs on that part, checked like any call, and the model sends the rest.
    `answer_of` reads, in an operation whose result begins by repeating the model's own arguments
    (`calculate`: "2 * 3 = 6"), the part that is the operation's own: only that part can be a
    number someone gave the model (`Request.sources`).
    `narrated` offers the model `PROGRESS` beside the operation's own arguments: a line it says
    aloud about its work while the call runs (#120). `deepens` offers `DEPTH`, which raises the
    request's ceilings on look-ups and time when "thorough". Both are the agent's arguments:
    `validate_args` takes them out, so the operation, its hash and the audit never see them.
    `contained` declares that the operation's effect stays inside the profile's own folders,
    or that it only reads from the web (ADR 0043). In the sandbox such an operation runs for a
    request heard in PC audio with no grant, as if the owner had granted it; in live, and for
    every operation that is not contained, nothing changes. A serious call is never contained.
    `sends_out` declares that the operation carries its arguments off the PC (a web search's
    query): the gate refuses it for a caller heard in PC audio, and in the sandbox, once the
    request holds private text, so a file's words cannot be written into a query.
    `targets` names the string arguments that say what the call acts on (a path, an address, a
    name, a text to keep): once outside text is in the request, a call is refused when one of
    them was taken from that text and is not the owner's own (`grounding.taken_from`, ADR 0042).
    None, the default, is every string argument that is not a choice from a fixed list (`enum`)
    or the work itself (`verbatim`, file text); `()` names none. `unsteered` says that this call
    acts where outside text may name them, as in a preview of what the owner builds.
    """

    name: str
    description: str
    parameters: dict[str, Any]
    run: Callable[[dict[str, Any]], Result]
    side_effect: bool = True
    spoken_summary: Callable[[dict[str, Any]], str] = field(
        default=lambda _args: REPLIES["uncertain_call"]["what"]
    )
    prepare: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    shortcuts: tuple[Shortcut, ...] = ()
    hashed: frozenset[str] = frozenset()
    withheld: Callable[[Mapping[str, Any]], Collection[str]] | None = None
    kept_text: Callable[[str], str] | None = None
    verbatim: frozenset[str] = frozenset()
    clamped: frozenset[str] = frozenset()
    audit_text: bool = True
    concurrent: bool = False
    serious: Callable[[dict[str, Any]], str] | None = None
    offered: Callable[[], bool] | None = None
    first_note: str = ""
    slow: bool = False
    in_parts: str = ""
    cut_args: Callable[[str], dict[str, Any] | None] | None = None
    answer_of: Callable[[str], str] | None = None
    narrated: bool = False
    deepens: bool = False
    contained: bool = False
    sends_out: bool = False
    # Whether a call's result, made in an earlier request and remembered, still answers it (a page,
    # a search): the first time a request makes that exact call again, the model is pointed to the
    # result it has instead (`REMEMBERED`); a second time, the call runs.
    kept: Callable[[dict[str, Any]], bool] | None = None
    # The words a search of other conversations looks for (empty: none, as when it reads one by
    # its tag). When the results this conversation keeps hold them all, the first such call in a
    # request is not run and the model is pointed to them (`FOUND_ABOVE`); a second time, it runs.
    looks_for: Callable[[dict[str, Any]], str] | None = None
    targets: tuple[str, ...] | None = None
    unsteered: Callable[[dict[str, Any]], bool] | None = None
    refresh: Callable[[dict[str, Any]], bool] | None = None

    @classmethod
    def of(
        cls,
        name: str,
        run: Callable[[dict[str, Any]], Result],
        given: Mapping[str, Any] | None = None,
        **code: Any,  # ruff: ignore[any-type] - the other fields, which `cls` checks
    ) -> Self:
        """Return the operation that `contracts/operations/` defines as `name`, done by `run`.

        `given` fills in the names its texts and schema leave open. `code` are the fields that are
        code (`prepare`, `serious`); one the contract sets too is an error. What follows an `@` in
        `name` tells one definition of a tool from another.
        """
        fields = operationdata.definition(name).filled(given or {})
        return cls(name.partition("@")[0], run=run, **fields, **code)

    @property
    def target_args(self) -> tuple[str, ...]:
        """The arguments whose values must be the owner's own once outside text came in."""
        if self.targets is not None:
            return self.targets
        props: dict[str, dict[str, Any]] = self.parameters.get("properties", {})
        return tuple(
            key
            for key, spec in props.items()
            if spec.get("type") == "string" and "enum" not in spec and key not in self.verbatim
        )

    def __post_init__(self) -> None:
        """Refuse an operation that acts yet claims to run beside others.

        Raises:
            ValueError: `concurrent` is set on an operation with a side effect, `clamped`
                names an argument that is not a number with a range, or `targets` names one
                that is not a string.
        """
        if self.concurrent and self.side_effect:
            msg = f"{self.name}: only a read-only operation may run beside others"
            raise ValueError(msg)
        props: dict[str, dict[str, Any]] = self.parameters.get("properties", {})
        for key in self.targets or ():
            if props.get(key, {}).get("type") != "string":
                msg = f"{self.name}: target {key!r} is not a string argument"
                raise ValueError(msg)
        for key in self.clamped:
            spec = props.get(key, {})
            if spec.get("type") not in {"integer", "number"} or not {"minimum", "maximum"} <= set(
                spec
            ):
                msg = f"{self.name}: clamped {key!r} is not a number with a range"
                raise ValueError(msg)

    def tool_schema(self) -> dict[str, Any]:
        """Return the OpenAI tool definition, with the agent's own arguments it offers last."""
        parameters = self.parameters
        extra = {
            **({DEPTH: _AGENT_ARGS[DEPTH]} if self.deepens else {}),
            **({PROGRESS: _AGENT_ARGS[PROGRESS]} if self.narrated else {}),
        }
        if extra:
            parameters = {**parameters, "properties": {**parameters.get("properties", {}), **extra}}
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": parameters,
            },
        }

    def agent_args(self) -> frozenset[str]:
        """Return the agent's own arguments this operation offers (`narrated`, `deepens`)."""
        return frozenset(
            name for name, offered in ((PROGRESS, self.narrated), (DEPTH, self.deepens)) if offered
        )


_LONE_SURROGATE = re.compile(r"[\ud800-\udfff]")


def _check_string(name: str, spec: dict[str, Any], value: object, *, verbatim: bool = False) -> str:
    if not isinstance(value, str):
        raise ArgumentError(_SAID["text"].format(name=name))
    if _LONE_SURROGATE.search(value):  # half a UTF-16 pair: it cannot be written, sent or shown
        raise ArgumentError(
            f"{name} holds a broken character: write an emoji whole, or leave it out"
        )
    text = value if verbatim else value.strip()
    least = spec.get("minLength", 0)
    if not text.strip() and least > 0:
        raise ArgumentError(_SAID["empty"].format(name=name))
    if len(text) < least:
        raise ArgumentError(_SAID["short"].format(name=name, least=least))
    if len(text) > (most := spec.get("maxLength", MAX_STRING)):
        raise ArgumentError(_SAID["long"].format(name=name, most=most))
    if "enum" in spec and text not in spec["enum"]:
        raise ArgumentError(_SAID["one_of"].format(name=name, values=spec["enum"]))
    if "pattern" in spec and not re.fullmatch(spec["pattern"], text):
        raise ArgumentError(f"{name} must match the pattern {spec['pattern']}")
    return text


def _check_integer(name: str, spec: dict[str, Any], value: object, *, clamp: bool = False) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ArgumentError(_SAID["whole"].format(name=name))
    if isinstance(value, float) and not (math.isfinite(value) and value.is_integer()):
        raise ArgumentError(_SAID["whole"].format(name=name))
    number = int(value)
    low, high = spec.get("minimum", -MAX_INTEGER), spec.get("maximum", MAX_INTEGER)
    if clamp:
        return min(max(number, low), high)
    if not low <= number <= high:
        raise ArgumentError(f"{name} must be between {low} and {high}")
    return number


def _check_number(name: str, spec: dict[str, Any], value: object, *, clamp: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ArgumentError(f"{name} must be a number")
    try:
        number = float(value)
    except OverflowError:  # an integer too large for a float
        raise ArgumentError(f"{name} must be a number") from None
    if not math.isfinite(number):
        raise ArgumentError(f"{name} must be a number")
    low, high = spec.get("minimum", -MAX_INTEGER), spec.get("maximum", MAX_INTEGER)
    if clamp:
        return float(min(max(number, low), high))
    if not low <= number <= high:
        raise ArgumentError(f"{name} must be between {low} and {high}")
    return number


def _check_array(name: str, spec: dict[str, Any], value: object) -> list[object]:
    # A list of scalars or flat objects, each checked against `items`, of at most `maxItems` (10).
    if isinstance(value, str) and value.lstrip().startswith("["):
        # A model sometimes sends a list as its JSON text: read it, then check it like any other.
        with suppress(ValueError, RecursionError):
            value = json.loads(value)
    if not isinstance(value, list):
        raise ArgumentError(f"{name} must be a list")
    items = cast("list[object]", value)
    if len(items) < spec.get("minItems", 0):
        raise ArgumentError(f"{name} needs at least {spec['minItems']} item(s)")
    if len(items) > spec.get("maxItems", 10):
        raise ArgumentError(f"{name} has too many items")
    item_spec: dict[str, Any] = spec.get("items", {})
    if item_spec.get("type") not in {"string", "integer", "boolean", "object"}:
        raise ArgumentError(f"{name} has an unsupported type")
    return [_check_value(f"{name}[{n}]", item_spec, item) for n, item in enumerate(items, 1)]


def _check_object(name: str, spec: dict[str, Any], value: object) -> dict[str, object]:
    # An item of an array: only the keys its `properties` name, `required` ones present.
    if not isinstance(value, dict):
        raise ArgumentError(f"{name} must be an object")
    props: dict[str, dict[str, Any]] = spec.get("properties", {})
    cleaned: dict[str, object] = {}
    for key, item in cast("dict[str, object]", value).items():
        if key not in props:
            raise ArgumentError(f"{name} has an unknown key {key!r}")
        cleaned[key] = _check_value(f"{name}.{key}", props[key], item)
    missing = [key for key in spec.get("required", []) if key not in cleaned]
    if missing:
        raise ArgumentError(f"{name} is missing {', '.join(missing)}")
    return cleaned


def _check_value(name: str, spec: dict[str, Any], value: object) -> object:
    kind = spec.get("type")
    if kind == "string":
        return _check_string(name, spec, value)
    if kind == "integer":
        return _check_integer(name, spec, value)
    if kind == "number":
        return _check_number(name, spec, value)
    if kind == "boolean":
        if not isinstance(value, bool):
            raise ArgumentError(_SAID["yes_no"].format(name=name))
        return value
    if kind == "array":
        return _check_array(name, spec, value)
    if kind == "object":
        return _check_object(name, spec, value)
    raise ArgumentError(f"{name} has an unsupported type")


def validate_args(op: Operation, args: object) -> dict[str, Any]:
    """Return the arguments cleaned against the operation's schema, with its defaults filled in.

    The agent's own arguments the operation offers (`Operation.agent_args`) are left out: the agent
    reads them from the call itself, and the operation never gets them.

    Raises:
        ArgumentError: the arguments are not an object, miss a required key, have an unknown key or
            a value of the wrong type or range (a `clamped` number out of range is brought in).
    """
    if not isinstance(args, dict):
        raise ArgumentError(_SAID["no_object"])
    props: dict[str, dict[str, Any]] = op.parameters.get("properties", {})
    required: list[str] = op.parameters.get("required", [])
    cleaned: dict[str, Any] = {}
    theirs = op.agent_args()
    given = {k: v for k, v in cast("dict[str, object]", args).items() if k not in theirs}
    for key, value in given.items():
        if key not in props:
            # Naming what it takes lets the model fix the call at once, not guess again.
            offered = ", ".join(repr(name) for name in props) or "none"
            named = f" {key!r}" if named_plainly(str(key)) else ""  # not an address, for the log
            raise ArgumentError(_SAID["unknown"].format(name=named, offered=offered))
        kind = props[key].get("type")
        if key in op.verbatim and kind == "string":
            cleaned[key] = _check_string(key, props[key], value, verbatim=True)
        elif key in op.clamped and kind == "integer":
            cleaned[key] = _check_integer(key, props[key], value, clamp=True)
        elif key in op.clamped and kind == "number":
            cleaned[key] = _check_number(key, props[key], value, clamp=True)
        else:
            cleaned[key] = _check_value(key, props[key], value)
    missing = [key for key in required if key not in cleaned]
    if missing:
        raise ArgumentError(_SAID["missing"].format(names=", ".join(missing)))
    for key, spec in props.items():
        if key not in cleaned and "default" in spec:
            cleaned[key] = spec["default"]
    return cleaned


# What decides about a call in Rust (`[tools] gate`): it is given the call as `gatewire.asked` tells
# it and what says that nobody wants the answer any more; then it raises `OperationStoppedError`.
# Whatever else it raises or returns that is no decision refuses the call.
type Decides = Callable[[dict[str, Any], Callable[[], bool]], object]


class Registry:
    """The operations offered to the model; anything else is refused."""

    def __init__(  # ruff: ignore[too-many-parameters] - what is told to them, by keyword
        self,
        ops: Iterable[Operation],
        *,
        resets: Iterable[Callable[[], None]] = (),
        leaves: Iterable[Callable[[], None]] = (),
        heard: Iterable[Callable[[str], None]] = (),
        gave: Iterable[Callable[[str], None]] = (),
        groups: tuple[ToolGroup, ...] = (CORE, *GROUPS),
        beside: Callable[[dict[str, Any], Result | None], None] | None = None,
        decides: Decides | None = None,
    ) -> None:
        """Index the operations by name; `resets` clear what they remember of a conversation.

        `leaves` end what they keep running once Jarvis leaves the mode they belong to. `heard` are
        told the owner's own words of each request, and `gave` what files and commands gave.
        `beside` is told each decision of the gate, to compare it with Rust's (`[tools] gate`), and
        `decides` is Rust's gate when it decides instead.
        """
        super().__init__()
        self.web_root = ""
        self.beside = beside
        self.decides = decides
        self._resets = tuple(resets)
        self._leaves = tuple(leaves)
        self._heard = tuple(heard)
        self._gave = tuple(gave)
        self._index(ops, groups)

    def _index(self, ops: Iterable[Operation], groups: tuple[ToolGroup, ...]) -> None:
        """Keep dispatch, routed schemas and shortcuts on the same set of operations."""
        self._ops = {op.name: op for op in ops}
        self._groups = groups
        self._group_for = {tool: group.name for group in groups for tool in group.tools}
        self._by_group: dict[str, list[Operation]] = {}
        for op in self._ops.values():
            if (group := self.group_for(op.name)) is not None:
                self._by_group.setdefault(group, []).append(op)

    def reset(self) -> None:
        """Make the operations forget what they keep from the conversation (search results)."""
        for reset in self._resets:
            reset()

    def heard(self, words: str) -> None:
        """Tell the operations words the owner said or typed, also when none of them is called."""
        for hears in self._heard:
            hears(words)

    def gave(self, text: str) -> None:
        """Tell the operations what a file or a command gave."""
        for hears in self._gave:
            hears(text)

    def leave(self) -> None:
        """End what the operations keep running: Jarvis left their mode (a dev server)."""
        for leave in self._leaves:
            leave()

    def get(self, name: str) -> Operation | None:
        """Return the operation or None."""
        return self._ops.get(name)

    def group_for(self, name: str) -> str | None:
        """The group used both when offering and when authorizing a tool in this registry."""
        return self._group_for.get(name)

    def without(self, names: Iterable[str]) -> Registry:
        """Return the same registry without the named operations, which are then not offered."""
        dropped = set(names)
        kept = [op for name, op in self._ops.items() if name not in dropped]
        return self._copy(kept)

    def _copy(self, ops: Iterable[Operation], web_root: str = "") -> Registry:
        copied = Registry(
            ops,
            resets=self._resets,
            leaves=self._leaves,
            heard=self._heard,
            gave=self._gave,
            groups=self._groups,
            beside=self.beside,
            decides=self.decides,
        )
        copied.web_root = web_root or self.web_root
        return copied

    def with_replaced(self, operations: Iterable[Operation], *, web_root: str = "") -> Registry:
        """Replace named operations in place in the offered order, keeping the same resets."""
        changed = {op.name: op for op in operations}
        return self._copy(starmap(changed.get, self._ops.items()), web_root)

    def tool_schemas(
        self, loaded: Collection[str] | None = None, *, every: bool = False
    ) -> list[dict[str, Any]]:
        """Return the operations offered now as OpenAI tools: all, or the core and `loaded` groups.

        Given `loaded`, the order is fixed whatever order the groups were loaded in: the core
        tools, then each loaded group's in the order the groups first appear in this registry, so
        calls with the same groups share their whole start. An operation no group names is never
        offered that way (a test makes sure there is none). An operation whose `offered` says no
        is left out, unless `every` asks for all of them (what the context budget counts).
        """
        if loaded is None:
            ops = list(self._ops.values())
        else:
            wanted = [CORE_NAME, *(g.name for g in self.groups() if g.name in loaded)]
            ops = [op for name in wanted for op in self._by_group.get(name, [])]
        return [op.tool_schema() for op in ops if every or op.offered is None or op.offered()]

    def groups(self) -> list[ToolGroup]:
        """Return the tool groups this registry has, apart from the core, as it has them.

        Each lists only the operations present here, in order, and the groups come in the order
        their first operation appears: the canonical order the tools are offered in.
        """
        declared = {group.name: group for group in self._groups if group.name != CORE_NAME}
        return [
            declared[name].offering([op.name for op in ops])
            for name, ops in self._by_group.items()
            if name in declared
        ]

    def core_names(self) -> list[str]:
        """Return the names of the core tools this registry has, which every request is offered."""
        return [op.name for op in self._by_group.get(CORE_NAME, [])]

    def names(self) -> list[str]:
        """Return the operation names."""
        return list(self._ops)

    def shortcuts(self) -> list[tuple[str, Shortcut]]:
        """Return every shortcut phrasing with the name of the operation it means."""
        return [(op.name, shortcut) for op in self._ops.values() for shortcut in op.shortcuts]
