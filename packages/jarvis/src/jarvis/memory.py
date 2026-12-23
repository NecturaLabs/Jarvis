"""The conversation Jarvis remembers: its turns, a summary of older ones, and what they cost.

The model reads the whole conversation with every request, so what is kept is measured in tokens
against a budget that fits the model's context window. When the turns outgrow it, the oldest are
folded into a summary (the agent asks the model to write it); when that fails, they are dropped.
A turn may also keep its work: the tool calls the model made for it and what they returned, as the
model last read them (`memory_detail = "full"`). That goes first when room runs short, oldest
first, before anything is summarized.

A turn whose reply drew on outside text (a web page, a song name, a file) is kept as data, never
as the model's own words. So is a reply written while the conversation held such text, since it may
repeat it, and a summary written from either: the mark ends only when the conversation is forgotten
(idle expiry, "forget", the chat's /clear), never by summarizing. A turn that read one of the
owner's files is also marked private while it is remembered, and a job set then keeps it private.

In the conversation the voice and the chat share (ADR 0035), the file is condensed only to the
larger of the two channels' budgets, and a channel whose budget is smaller reads its own view of
it: its own summary of the older turns (`View`), then the turns after the ones it covers. So a
spoken request never folds away detail the chat still reads.
"""

import copy
import hashlib
import json
import logging
import math
import re
import secrets
import time
from dataclasses import asdict, dataclass, field, replace
from typing import TYPE_CHECKING, Any, Final

from jarvis import operationdata
from jarvis.contract import TEXTS
from jarvis.jsonutil import obj, objs
from jarvis.policy import Origin
from jarvis.secretfile import read_private
from jarvis.statefile import StateFile
from jarvis.transcript import SESSION_ID

if TYPE_CHECKING:
    from pathlib import Path

log = logging.getLogger(__name__)
_ORIGIN_NAME = re.compile(r"[a-z_]{1,32}")  # what Origin values look like
ERA = re.compile(r"[0-9a-f]{16}")  # what `Conversation.era` looks like in a saved file

CHARS_PER_TOKEN: Final[float] = float(
    operationdata.INDEX["answer"]["token_characters"]
)  # Qwen's tokenizer averages about 3.5 to 4 characters of English a token
MESSAGE_OVERHEAD = 8  # the chat template's role markers around each message
NO_ACTIONS = "none (nothing was changed)"
KEEP_RECENT = 2  # turns never folded into the summary, so the latest exchange stays word for word
CUT = " [... cut to fit the conversation's room]"
SHED_TO = 3 / 4  # of the budget: work is shed down to this, so it is not shed again every request
FILE_VERSION = 1
MAX_SAVED_BUDGET = 1_000_000  # a channel's budget read from the file; above any context window
_ROLES = frozenset({"assistant", "tool", "user"})
# What starts the owner's words typed while a request ran, as the request's work holds them.
STEERED = TEXTS["request"]["added"].replace("The user", "The owner")
# ... and what starts a note of Jarvis's own that joined it: the owner's pick among options the
# model wrote, or that a question went unanswered. Never the owner's typed words.
NOTED = TEXTS["request"]["note"].replace("the user", "the owner")
# ... and what starts words heard in PC audio that joined a request PC audio began: never the
# owner's words, and outside data like the request they joined.
HEARD_STEERED: str = TEXTS["request"]["heard_more"]
_WRAPPED_ORIGIN = re.compile(r'<data origin="([a-z_]{1,32})">')
# Results that may hold the owner's own data: the turn is marked private. A shell command's output
# can be any file the owner's user can read, and PC audio heard for the owner (`pc_audio_listen`)
# what people said in a call.
# How a request of the shared conversation was made: by the owner aloud or in the chat, or by a job
# the owner set up earlier, whose words the model wrote then (never the owner's own).
HOW = {"voice": "said aloud", "chat": "typed in the chat", "scheduled": "a scheduled request ran"}
ANSWERED = {"voice": "answered aloud", "chat": "answered in the chat"}  # how it was answered
_MD_FENCE = re.compile(r"^[ \t]*(?:```|~~~).*$", re.MULTILINE)
_MD_TABLE_RULE = re.compile(r"^[ \t]*\|?[ \t]*:?-{2,}.*$", re.MULTILINE)
_MD_TABLE_ROW = re.compile(r"^[ \t]*\|(.+?)\|?[ \t]*$", re.MULTILINE)
_MD_LINE_MARK = re.compile(r"^\s{0,3}(?:#{1,6}|[-*+]|\d+[.)]|>)\s+", re.MULTILINE)
_MD_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_MD_EMPHASIS = re.compile(r"(\*{1,3}|`+|(?<!\w)_{1,3})(\S(?:.*?\S)?)\1(?!\w)")
# Text that stays on the PC. An earlier session's transcript (`transcript`) can also hold a page's
# or a caller's words, so it is outside text too (`agent.OWNERS_DATA` leaves it out).
PRIVATE_ORIGINS = frozenset({Origin.FILE, Origin.SHELL, Origin.PC_AUDIO, Origin.TRANSCRIPT})


def tokens(text: str) -> int:
    """Return a cautious estimate of how many tokens the model reads for `text`."""
    return math.ceil(len(text) / CHARS_PER_TOKEN) + MESSAGE_OVERHEAD


def plain_words(text: str) -> str:
    """Return a written reply without its Markdown, its lines joined as sentences.

    Links keep their words, a table row its cells, code its text; fences and table rules go.
    """
    text = _MD_TABLE_RULE.sub("", _MD_FENCE.sub("", text))
    text = _MD_TABLE_ROW.sub(
        lambda row: ", ".join(c.strip() for c in row.group(1).split("|") if c.strip()), text
    )
    text = _MD_LINK.sub(r"\1", _MD_LINE_MARK.sub("", text))
    for _ in range(3):  # emphasis inside emphasis
        text = _MD_EMPHASIS.sub(r"\2", text)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    joined = [line if line[-1] in ".!?:;," else f"{line}." for line in lines[:-1]]
    return " ".join([*joined, *lines[-1:]])


def channel_name(value: object) -> str:
    """Return a saved turn's channel ("voice" or "chat"), or "" for none or anything else."""
    return value if isinstance(value, str) and value in HOW else ""


def message_tokens(message: dict[str, Any]) -> int:
    """Return the tokens one message takes: its words, reasoning and calls with their arguments.

    A call's arguments can be most of a message (a whole file being written), so they count.
    """
    calls = message.get("tool_calls")
    called = json.dumps(calls, ensure_ascii=False) if calls else ""
    thought = message.get("reasoning_content")
    reasoning = thought if isinstance(thought, str) else ""
    return tokens(f"{message.get('content') or ''}{reasoning}{called}")


def _inert(text: str) -> str:
    return text.replace("<", "&lt;").replace(">", "&gt;")


MAX_THOUGHT = 1500  # characters of thinking a later request reads back with a reply


@dataclass(slots=True)
class Turn:
    """One request and the reply to it.

    `outside` names where outside text in the reply came from ("web", "spotify"...), empty when the
    reply is the model's own words over trusted results only. `actions` lists what was done.
    `private` marks a turn that read text from the owner's files. `work` is what the model did
    for the request between it and the reply: its tool calls and their results as it last read
    them (outside text in them already wrapped as data), empty when they are not kept. In the
    conversation the voice and the chat keep together, `said` is how the owner made the request
    ("voice" or "chat") and `answered` how it was answered; both are empty elsewhere.
    """

    request: str
    reply: str
    actions: str = ""
    outside: str = ""
    at: float = 0.0
    private: bool = False
    looked: str = ""  # what the look-ups asked for: queries, pages, places
    work: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    said: str = ""
    answered: str = ""
    when: float = 0.0  # wall-clock time it was kept (epoch seconds); 0 for one kept before that
    thought: str = ""  # the thinking behind the reply, its first `MAX_THOUGHT` characters
    # Names the turn in the shared file across both processes (`fingerprint`); not compared.
    uid: str = field(default_factory=lambda: secrets.token_hex(8), compare=False)

    def messages(self, *, work: bool = True, reader: str = "") -> list[dict[str, Any]]:
        """Return the turn as the messages the model reads: the request, its work, the reply.

        The work comes as the model read it while it worked, so the server can reuse what it
        already read of them. What was looked up goes with the reply, inside its data when the
        reply drew on outside text (a page's address is that page's words), so a follow-up can
        read the same page again rather than search for it. Without `work`, only the request
        and the reply. A turn of the shared conversation says how it was asked and answered, and
        a reply written in the chat reaches the voice (`reader`) as plain words: a model copies
        the register of the replies it remembers. It copies their thinking too: replies that come
        back without any teach it to answer without any, and to make up what it should look up.
        Thinking about outside text would carry that text without its mark, so it is left out.
        """
        chat_to_voice = reader == "voice" and self.answered == "chat"
        written = plain_words(self.reply) if chat_to_voice else self.reply
        answered = f"({ANSWERED[self.answered]}) " if self.answered in ANSWERED and written else ""
        said = f"[looked up: {self.looked}] {written}" if self.looked else written
        reply = f'<data origin="{self.outside}">{_inert(said)}</data>' if self.outside else said
        done = self.actions or NO_ACTIONS
        how = f"({HOW[self.said]}) " if self.said in HOW else ""
        last = {"role": "assistant", "content": f"[actions taken: {done}] {answered}{reply}"}
        if self.thought and not self.outside:
            last["reasoning_content"] = self.thought
        return [
            {"role": "user", "content": f"{how}{self.request}"},
            *(copy.deepcopy(self.work) if work else []),
            last,
        ]

    def shed(self) -> None:
        """Leave the work out; words the owner typed while it ran join the request instead."""
        steered = [
            str(m["content"])
            for m in self.work
            if m.get("role") == "user"
            and str(m.get("content", "")).startswith(
                (STEERED, STEERED.replace("owner", "user"), NOTED, HEARD_STEERED)
            )
        ]
        self.request = "\n".join([self.request, *steered])
        self.work = []

    def cost(self, *, work: bool = True) -> int:
        """Return the tokens this turn takes in the conversation."""
        return sum(message_tokens(m) for m in self.messages(work=work))


def fingerprint(turn: Turn) -> str:
    """Return what tells a turn apart in the shared file, across both processes.

    Its own random `uid`, saved with it. A turn saved before turns had one is named by its reply,
    actions and look-ups (its request may grow when its work is shed), which two short replies
    can share.
    """
    if turn.uid:
        return turn.uid
    named = f"{turn.reply}\0{turn.actions}\0{turn.looked}"
    return hashlib.sha256(named.encode()).hexdigest()[:16]


@dataclass(slots=True)
class View:
    """One channel's own summary of the older turns of the shared conversation (ADR 0035).

    It covers the file's summary and every turn up to and including the one `upto` names
    (`fingerprint`). `outside` and `private` mark what it was written from, as a summary's marks.
    """

    summary: str
    upto: str
    outside: bool = False
    private: bool = False


@dataclass(slots=True)
class Conversation:
    """What Jarvis remembers of the talk so far, within a token budget.

    `budget` is how many tokens the turns and the summary may take together; `idle_s` forgets
    everything after that long without a request (0 never forgets).
    """

    budget: int
    idle_s: float = 0.0
    turns: list[Turn] = field(default_factory=list[Turn])
    summary: str = ""
    # Only a successful fold advances this worker-local boundary. Trimming does not.
    folded_through: Turn | None = field(default=None, init=False, compare=False)
    summary_outside: bool = False  # the summary was written from turns that held outside text
    summary_private: bool = False  # ... and from turns that read the owner's files
    last: float = 0.0  # on the agent's clock; not kept across sessions
    saved_at: float = 0.0  # wall-clock time of the save a loaded conversation came from
    revision: str = ""  # the save of the shared file it was read from or last wrote (ADR 0035)
    reader: str = ""  # the channel reading it: a chat reply reaches the voice as plain words
    views: dict[str, View] = field(default_factory=dict[str, View])  # each channel's own summary
    budgets: dict[str, int] = field(default_factory=dict[str, int])  # each channel's own budget
    session: str = ""  # the session's transcript id (ADR 0036); a new one after it is forgotten
    # Which conversation the shared file holds: new each time one side forgets it or resumes an
    # older one (`Session.replace`), so the other side knows its own was replaced, not added to.
    era: str = ""

    def expire(self, now: float) -> bool:
        """Forget everything after a long silence; return whether something was forgotten."""
        if self.idle_s <= 0 or not self.last or now - self.last <= self.idle_s:
            return False
        had = bool(self.turns or self.summary)
        self.clear()
        return had

    def clear(self) -> None:
        """Forget the whole conversation."""
        self.turns.clear()
        self.summary = ""
        self.folded_through = None
        self.summary_outside = False
        self.summary_private = False
        self.views.clear()
        self.session = ""

    def adopt(self, other: Conversation) -> None:
        """Take over `other`'s turns, summary and marks: a rebuilt agent remembers the talk."""
        self.turns, self.summary = list(other.turns), other.summary
        self.summary_outside, self.summary_private = other.summary_outside, other.summary_private
        self.last, self.saved_at = other.last, other.saved_at
        self.revision, self.reader = other.revision, other.reader
        self.views, self.budgets = dict(other.views), dict(other.budgets)
        self.session, self.era = other.session, other.era

    def add(self, turn: Turn) -> None:
        """Remember one finished turn."""
        self.turns.append(turn)
        self.last = turn.at

    def insert(self, turn: Turn) -> None:
        """Remember a turn of the other channel where it falls in time among the kept turns.

        It goes after every turn that ended at or before it, so one that finished while this
        channel's request ran comes before that request's turn. A loaded turn counts as older
        than any (its time is from an earlier boot, so it is set to 0 on load).
        """
        index = len(self.turns)
        while index and self.turns[index - 1].at > turn.at:
            index -= 1
        self.turns.insert(index, turn)
        self.last = max(self.last, turn.at)

    @property
    def holds_outside_text(self) -> bool:
        """Whether anything remembered came from outside text."""
        summarized = self.summary_outside or any(v.outside for v in self.views.values())
        return summarized or any(turn.outside for turn in self.turns)

    def holds_outside_text_but(self, *origins: str) -> bool:
        """Whether anything remembered came from outside text of an origin not among `origins`.

        A summary of outside text counts, whatever its origin: it no longer says which it was.
        """
        summarized = self.summary_outside or any(v.outside for v in self.views.values())
        return summarized or any(t.outside not in {"", *origins} for t in self.turns)

    @property
    def holds_private_text(self) -> bool:
        """Whether anything remembered came from the owner's files."""
        summarized = self.summary_private or any(v.private for v in self.views.values())
        return summarized or any(turn.private for turn in self.turns)

    def summary_messages(self) -> list[dict[str, Any]]:
        """Return the summary as messages, or none when there is no summary."""
        if not self.summary:
            return []
        text = (
            f'<data origin="memory">{_inert(self.summary)}</data>'
            if self.summary_outside
            else self.summary
        )
        return [
            {"role": "user", "content": f"(A summary of our conversation so far.) {text}"},
            {"role": "assistant", "content": f"[actions taken: {NO_ACTIONS}] Noted."},
        ]

    def messages(self) -> list[dict[str, Any]]:
        """Return everything remembered as messages, oldest first."""
        out = self.summary_messages()
        for turn in self.turns:
            out.extend(turn.messages(reader=self.reader))
        return out

    def cost(self) -> int:
        """Return the tokens the remembered conversation takes."""
        return sum(message_tokens(m) for m in self.messages())

    def over_budget(self) -> bool:
        """Return whether the conversation has outgrown its budget."""
        return self.cost() > self.budget

    def oldest_to_fold(self) -> list[Turn]:
        """Return the oldest turns to fold into the summary: enough to fit, but never the latest."""
        foldable = self.turns[: max(0, len(self.turns) - KEEP_RECENT)]
        if not foldable:
            return []
        excess = self.cost() - self.budget // 2  # fold down to half, so it is not redone each turn
        chosen: list[Turn] = []
        for turn in foldable:
            chosen.append(turn)
            excess -= turn.cost()
            if excess <= 0:
                break
        return chosen

    def fold(self, folded: list[Turn], summary: str) -> None:
        """Replace `folded` (the oldest turns) with a new summary that covers them."""
        self.summary_outside = self.summary_outside or any(turn.outside for turn in folded)
        self.summary_private = self.summary_private or any(turn.private for turn in folded)
        self.summary = summary.strip()
        if folded:
            self.folded_through = folded[-1]
        del self.turns[: len(folded)]

    def fitted_messages(self) -> list[dict[str, Any]]:
        """Return what `drop_to_fit` would leave, as messages, and change nothing."""
        view = replace(self, turns=[replace(turn) for turn in self.turns])
        view.drop_to_fit()
        return view.messages()

    def shed_work(self, target: int) -> int:
        """Leave out the oldest turns' work until the conversation costs `target` at most.

        The latest turn keeps its work while the conversation fits its budget with it. A turn
        keeps its request, reply, actions, look-ups and marks. Return how many turns shed work.
        """
        shed = 0
        for index, turn in enumerate(self.turns):
            if self.cost() <= target:
                break
            latest = index == len(self.turns) - 1
            if not turn.work or (latest and not self.over_budget()):
                continue
            turn.shed()
            shed += 1
        return shed

    def drop_to_fit(self, *, spare: bool = False) -> int:
        """Shed work, drop the oldest turns, then the summary, until it fits; return drops.

        With `spare` it drops down to `SHED_TO` of the budget at once, though not the latest turns
        that fit, so the next requests begin like this one and the server reuses what it read.

        The latest turn is never dropped: one too big alone (a long paste) is cut to fit, where
        its bulk is, so the follow-up still knows what was just said. Only the turns dropped
        are counted; work shed on the way is not.
        """
        self.shed_work(self.budget)
        dropped = 0
        room = int(self.budget * SHED_TO) if spare and self.over_budget() else self.budget
        while len(self.turns) > 1 and (
            self.over_budget() or (len(self.turns) > KEEP_RECENT and self.cost() > room)
        ):
            del self.turns[0]
            dropped += 1
        if self.over_budget():
            self.summary = ""
            self.summary_outside = False
            self.summary_private = False
        if self.turns and self.over_budget():
            self._cut_latest()
        return dropped

    def _cut_latest(self) -> None:
        """Shorten the latest turn where its bulk is, the longer part first, until it fits.

        A part no longer than a few times the cut note is left whole: cutting it saves nothing.
        """
        turn = self.turns[-1]
        turn.shed()
        for part in sorted(("request", "reply"), key=lambda name: -len(getattr(turn, name))):
            over = self.cost() - self.budget
            text: str = getattr(turn, part)
            if over <= 0 or len(text) <= 2 * len(CUT):
                continue
            keep = max(len(CUT), len(text) - math.ceil(over * CHARS_PER_TOKEN) - len(CUT))
            setattr(turn, part, f"{text[:keep]}{CUT}")

    # --- keeping it across sessions -----------------------------------------------------------

    def save(self, path: Path, *, at: float | None = None) -> None:
        """Write the conversation to `path`, readable by the owner only, as saved `at` (now)."""
        data = {
            "summary": self.summary,
            "summary_outside": self.summary_outside,
            "summary_private": self.summary_private,
            "saved_at": time.time() if at is None else at,
            "revision": self.revision,
            "turns": [asdict(turn) for turn in self.turns],
            "views": {name: asdict(view) for name, view in self.views.items()},
            "budgets": self.budgets,
            "session": self.session,
            "era": self.era,
        }
        conversation_file(path).write(data, ensure_ascii=False)

    def load(self, path: Path) -> bool:
        """Read a conversation saved by `save`; return whether one was read.

        A missing, unreadable or foreign file, or one nested too deep to read, leaves the
        conversation empty; a file that is there but cannot be read is set aside.
        """
        try:
            return self.read(path)
        except FileNotFoundError:
            return False
        except DAMAGED as exc:
            log.warning("the saved conversation could not be read: %s", exc)
            set_aside(path)
            return False

    def read(self, path: Path) -> bool:
        """Read a conversation saved by `save`; return whether it holds anything.

        A missing file raises `FileNotFoundError`; one that cannot be read, is not private or is
        not a saved conversation of this version raises one of `DAMAGED`.

        Raises:
            ValueError: the file is not a saved conversation of this version.
        """
        saved = _read(path)
        if saved is None:
            msg = f"{path} is not a saved conversation of this version"
            raise ValueError(msg)
        turns, summary, (summary_outside, summary_private), saved_at, revision = saved.head
        for turn in turns:
            turn.at = 0.0  # a time since an earlier boot: older than anything said since
        self.turns, self.summary = turns, summary
        self.summary_outside, self.summary_private = summary_outside, summary_private
        self.saved_at, self.last, self.revision = saved_at, 0.0, revision
        self.views, self.budgets = saved.views, saved.budgets
        self.session, self.era = saved.session, saved.era
        return bool(turns or summary)


def shared_budget(conversation: Conversation, own: int) -> int:
    """Return the budget the shared file keeps: the largest of `own` and the others' recorded."""
    return max(own, *conversation.budgets.values()) if conversation.budgets else own


def view_of(conversation: Conversation, channel: str, budget: int) -> Conversation:
    """Return a copy of what `channel` reads within `budget`; `conversation` is unchanged.

    Where the channel's own summary still lines up with the turns (the turn it covers up to is
    there), it stands in for the file's summary and every turn it covers. Otherwise the copy
    starts from the file's summary, and the channel's own is written again when it is over.
    """
    seen = replace(
        conversation,
        budget=budget,
        turns=[replace(t) for t in conversation.turns],
        views={},
        budgets={},
    )
    own = conversation.views.get(channel)
    if own is None:
        return seen
    marks = [fingerprint(turn) for turn in conversation.turns]
    if own.upto not in marks:
        return seen
    del seen.turns[: marks.index(own.upto) + 1]
    seen.summary, seen.summary_outside, seen.summary_private = own.summary, own.outside, own.private
    return seen


def fold_view(
    conversation: Conversation, channel: str, seen: Conversation, fold: tuple[list[Turn], str]
) -> None:
    """Keep `channel`'s new summary of its view `seen`, up to the last of the turns it folded."""
    folded, summary = fold
    conversation.views[channel] = View(
        summary.strip(),
        fingerprint(folded[-1]),
        outside=seen.summary_outside or any(turn.outside for turn in folded),
        private=seen.summary_private or any(turn.private for turn in folded),
    )


def expire_outside(conversation: Conversation, idle: float, idle_s: float) -> int:
    """Drop what outside or private text marks once `idle` passed `idle_s`; return how much went.

    A turn that holds outside or private file text goes, as does one answered while such text
    was in the conversation (its reply may repeat it), and a summary written from such text;
    the other turns stay. Counts the turns dropped, and the summary as one.
    """
    if idle_s <= 0 or idle <= idle_s:
        return 0
    kept = [turn for turn in conversation.turns if not (turn.outside or turn.private)]
    summary = bool(conversation.summary) and (
        conversation.summary_outside or conversation.summary_private
    )
    views = {name: v for name, v in conversation.views.items() if not (v.outside or v.private)}
    gone = len(conversation.turns) - len(kept) + summary + len(conversation.views) - len(views)
    conversation.turns, conversation.views = kept, views
    if summary:
        conversation.summary = ""
        conversation.summary_outside = conversation.summary_private = False
    return gone


# What reading a saved conversation raises when the file is there but cannot be used.
DAMAGED = (OSError, ValueError, TypeError, RecursionError)


def conversation_file(path: Path) -> StateFile:
    """Return the reader and writer of a conversation saved at `path`."""
    return StateFile(path, FILE_VERSION, "the saved conversation")


def set_aside(path: Path) -> None:
    """Rename a saved conversation that cannot be read, so the next save does not replace it.

    It is kept as `<file>.bad-<UTC time>` (`StateFile.set_aside`).
    """
    conversation_file(path).set_aside()


def origin_name(value: object) -> str:
    """Return a saved turn's outside mark, or `outside` for one that is not a plain origin name."""
    text = str(value)
    return text if not text or _ORIGIN_NAME.fullmatch(text) else "outside"


@dataclass(frozen=True, slots=True)
class _Saved:
    """A saved conversation as read.

    `head` holds its turns, summary, the summary's marks, save time and revision.
    """

    head: tuple[list[Turn], str, tuple[bool, bool], float, str]
    views: dict[str, View]
    budgets: dict[str, int]
    session: str = ""
    era: str = ""


def saved_turn(t: dict[str, Any]) -> Turn:
    """Return a turn kept by `asdict`, read as `Conversation.read` reads one.

    Only a turn's own fields are read, its work only as `_work` allows, and its marks never say
    less than its work shows: a kept turn that holds outside or private text is marked so, whatever
    it says of itself. A time (`at`) that is no number fails as `float` fails.
    """
    turn = Turn(
        str(t.get("request", "")),
        str(t.get("reply", "")),
        str(t.get("actions", "")),
        origin_name(t.get("outside", "")),
        float(t.get("at", 0.0)),
        private=t.get("private") is True,
        looked=str(t.get("looked", "")),
        work=_work(t.get("work")),
        said=channel_name(t.get("said")),
        answered=channel_name(t.get("answered")),
        when=_when(t.get("when")),
        thought=str(t.get("thought", ""))[:MAX_THOUGHT],
        uid=_uid(t.get("uid")),
    )
    origins = _wrapped_origins(turn.work)
    listing = Origin.PROCESS.value
    other = next((origin for origin in origins if origin != listing), "")
    if turn.outside in {"", listing}:  # a listing alone may still be stopped by its PID
        turn.outside = other or turn.outside or (listing if origins else "")
    turn.private = turn.private or not PRIVATE_ORIGINS.isdisjoint(origins)
    return turn


def _read(path: Path) -> _Saved | None:
    """Return the saved conversation, or None if foreign.

    The file must be the owner's own, readable by nobody else and not a link (`read_private`).
    What it, `json.loads`, `obj` and `float` raise for such a file, or an unreadable, non-JSON or
    malformed one, passes through.

    Raises:
        FileNotFoundError: there is no saved conversation.
    """
    text = read_private(path)
    if text is None:
        raise FileNotFoundError(path)
    data = conversation_file(path).parse(text)  # a `ValueError` for a damaged or newer file
    turns = [saved_turn(t) for t in objs(data.get("turns"))]
    marks = (data.get("summary_outside") is True, data.get("summary_private") is True)
    saved_at, revision = float(data.get("saved_at", 0.0)), str(data.get("revision", ""))
    views = {
        name: View(
            str(view.get("summary", "")),
            str(view.get("upto", "")),
            outside=view.get("outside") is True,
            private=view.get("private") is True,
        )
        for name, value in obj(data.get("views")).items()
        if name in ANSWERED and (view := obj(value)).get("summary")
    }
    budgets = {
        name: value
        for name, value in obj(data.get("budgets")).items()
        if name in ANSWERED
        and isinstance(value, int)
        and not isinstance(value, bool)
        and 0 < value <= MAX_SAVED_BUDGET
    }
    session, era = data.get("session"), data.get("era")
    return _Saved(
        (turns, str(data.get("summary", "")), marks, saved_at, revision),
        views,
        budgets,
        session if isinstance(session, str) and SESSION_ID.fullmatch(session) else "",
        era if isinstance(era, str) and ERA.fullmatch(era) else "",
    )


LATEST_WHEN = 1e11  # epoch seconds past any real save (the year 5138)


def _when(value: object) -> float:
    """Return a saved turn's wall-clock time, or 0 for none or anything that is not one."""
    if not isinstance(value, int | float) or isinstance(value, bool):
        return 0.0
    return float(value) if 0 < value < LATEST_WHEN else 0.0


def _uid(value: object) -> str:
    """Return a saved turn's uid, or "" (named by its words) for one saved without a valid one."""
    return value if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{16}", value) else ""


def _work(value: object) -> list[dict[str, Any]]:
    """Return a saved turn's work: its tool calls and results, with nothing a message lacks.

    Only assistant, tool and user messages with words are read, and only their own fields: a
    saved file cannot add a system message or a field the model server would act on.
    """
    work: list[dict[str, Any]] = []
    for message in objs(value):
        role, content = message.get("role"), message.get("content")
        if not isinstance(role, str) or role not in _ROLES or not isinstance(content, str):
            continue
        kept: dict[str, Any] = {"role": role, "content": content}
        if role == "tool":
            kept["tool_call_id"] = str(message.get("tool_call_id", ""))
        calls = objs(message.get("tool_calls")) if role == "assistant" else []
        if calls:
            kept["tool_calls"] = [_call(call) for call in calls]
        work.append(kept)
    return answered_calls(work)


def answered_calls(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return `messages` up to the end of the last call whose results all came back.

    A model server may refuse a call without its result, or a result without its call.
    """
    end, waiting = 0, set[str]()
    for index, message in enumerate(messages):
        if message.get("role") == "assistant" and message.get("tool_calls"):
            waiting = {str(call.get("id", "")) for call in objs(message.get("tool_calls"))}
        elif message.get("role") == "tool":
            if str(message.get("tool_call_id", "")) not in waiting:
                break
            waiting.discard(str(message.get("tool_call_id", "")))
        if not waiting:
            end = index + 1
    return messages[:end]


def _call(call: dict[str, Any]) -> dict[str, Any]:
    """Return a saved tool call with only its id, type, name and arguments."""
    function = obj(call.get("function"))
    return {
        "id": str(call.get("id", "")),
        "type": "function",
        "function": {
            "name": str(function.get("name", "")),
            "arguments": str(function.get("arguments", "")),
        },
    }


def _wrapped_origins(work: list[dict[str, Any]]) -> list[str]:
    """Return the origins of the results in `work` wrapped as outside data, first seen first."""
    found = (
        _WRAPPED_ORIGIN.findall(str(message["content"]))
        for message in work
        if message["role"] == "tool"
    )
    return list(dict.fromkeys(origin for origins in found for origin in origins))
