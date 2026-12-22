"""One request's state: `TurnState`, the lines said while the model loads, and kept work."""

import copy
import json
import logging
import re
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from jarvis.agent.constants import MAX_SECONDS, NO_ACTION
from jarvis.agent.content import without_pictures
from jarvis.jsonutil import obj, objs
from jarvis.memory import PRIVATE_ORIGINS, answered_calls
from jarvis.operations import REMEMBERED_PRIVATE, Result
from jarvis.pictures import Picture
from jarvis.policy import Origin, action_hash

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from jarvis.agent.hooks import Hooks
    from jarvis.agent.stream import ReplyStream
    from jarvis.model import Thinking
    from jarvis.operations import Operation, Request

log = logging.getLogger(__name__)


def count_steered(turn: TurnState, steered_by: frozenset[str]) -> None:
    """Count outside text a request holds that its conversation does not: from the start or later.

    Any origin counts, "memory" too (outside text the conversation remembered then). A notice of a
    question written after outside text brings it in the same way while the request runs.
    """
    carried = sorted(steered_by)
    if not carried:
        return
    turn.outside = turn.outside or carried[0]
    private = {origin.value for origin in PRIVATE_ORIGINS} | {REMEMBERED_PRIVATE}
    turn.private = turn.private or any(origin in private for origin in carried)


def hold_outside(turn: TurnState, origins: frozenset[str]) -> None:
    """Count outside text that came into a running request as in it, in its turn and its request."""
    count_steered(turn, origins)
    if turn.request is not None:
        for seen in sorted(origins):
            turn.request.saw(seen)


_HEARD = f'<data origin="{Origin.PC_AUDIO.value}">'
HEARD_NOT_KEPT = "(What was heard is not kept after the request that heard it.)"


def kept_work(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Return what the conversation keeps of a request's work: its messages after the request.

    They end after the last call whose results all came back (a request stopped while a call
    ran leaves no call without its result). A lone `no_action` call at the end is left out with
    its result: its words are the reply the turn keeps anyway. What was heard in PC audio is
    held no longer than its request (ADR 0015): its result is kept as a note, still marked as
    PC audio, without the words.
    """
    work = answered_calls([copy.deepcopy(dict(message)) for message in messages])
    work = [without_pictures(message) for message in work]
    for message in work:
        message.pop("reasoning_content", None)
        if message.get("role") == "tool" and str(message.get("content")).startswith(_HEARD):
            message["content"] = f"{_HEARD}{HEARD_NOT_KEPT}</data>"
    calls = [index for index, message in enumerate(work) if message.get("tool_calls")]
    if calls and all(m.get("role") == "tool" for m in work[calls[-1] + 1 :]):
        names = {
            str(obj(c.get("function")).get("name")) for c in objs(work[calls[-1]]["tool_calls"])
        }
        if names == {NO_ACTION}:
            del work[calls[-1] :]
    return work


class Cues:
    """The lines spoken while the model loads, kept from talking over what comes next."""

    def __init__(self, hooks: Hooks, still_waiting_s: float) -> None:
        """Say `hooks.waking` at once and `hooks.still_waiting` after `still_waiting_s`."""
        super().__init__()
        self._hooks = hooks
        self._still_waiting_s = still_waiting_s
        self._waking: threading.Thread | None = None
        self._timer: threading.Timer | None = None

    @staticmethod
    def _say(line: Callable[[], None]) -> None:
        try:
            line()
        except Exception:
            log.exception("a waiting line could not be spoken")

    def start(self) -> None:
        """Start the lines spoken while the model loads."""
        self._waking = threading.Thread(
            target=self._say, args=(self._hooks.waking,), name="jarvis-waking", daemon=True
        )
        self._waking.start()
        self._timer = threading.Timer(
            self._still_waiting_s, self._say, args=(self._hooks.still_waiting,)
        )
        self._timer.name = "jarvis-still-waiting"
        self._timer.daemon = True
        self._timer.start()

    def settle(self) -> None:
        """Cancel the line not yet due and wait for one being spoken."""
        timer, self._timer = self._timer, None
        if timer is not None:
            timer.cancel()
            timer.join()
        waking, self._waking = self._waking, None
        if waking is not None:
            waking.join()


MAX_IMMEDIATE_REFILLS = 3


@dataclass(slots=True)
class TurnState:
    """One request's progress: its messages, steps, calls and what they did."""

    messages: list[dict[str, Any]]
    started: float
    cues: Cues
    limit_s: float = MAX_SECONDS
    first: int = 0  # where this request's own messages begin, after the remembered ones
    foreign: bool = False
    request: Request | None = None
    session: str = ""  # the transcript session its records go to (`Agent._bind_session`)
    when: float = 0.0  # on the wall clock, when the request began: what the turn is dated
    outside: str = ""  # where the first outside text this request read came from
    private: bool = False  # the owner's own data (a file, a command's output) is in it
    nudged: bool = False
    unlooked: bool = False  # a reply told or asked what no call had looked at, and was challenged
    # A made-up reading was dropped: the next call must be a tool (True) or this very one (a name).
    must_look: bool | str = False
    wordless: bool = False  # the model answered without words once, and was asked again
    # The reply so far, when the length cap ended it and the model carries it on (`GO_ON`), and
    # how many times it has.
    went_on: str = ""
    went_on_spoken: str = ""  # ... and what of it was passed on to be spoken
    go_ons: int = 0
    open_tasks: int = 0  # the tasks its todo list leaves open, as the last `todo_write` set them
    carried_on: int = 0  # how often it answered in words with tasks open and was sent back
    carrying_on: bool = False  # sent back, and no tool call since: another answer in words stands
    call_cut: bool = False  # the length cap cut off a call once, and the model was told
    part: dict[str, Any] | None = None  # the whole part of a cut call, run in its place
    repeated: int = 0  # model messages in a row in which every call was refused as a repeat
    stuck: bool = False  # the model kept repeating calls: it may only answer
    cold: bool = False  # the model must load first: the next model call may wait for that too
    answered: bool = False  # a model call returned: the model is in and working
    wrote: bool = False  # the model wrote words of the reply: a call returned, or one stopped
    stopped: bool = False  # cancelled before its reply was whole: what was said is all there is
    client: bool = False  # client automation needs to distinguish partial work from completion
    inspection_only: bool = False
    failed: bool = False  # model failure or an exhausted request
    estimate: int = 0  # the tokens the last model call was estimated to send
    last: bool = False  # the request's last step: the model may only answer
    played: bool = False  # a sound an operation made (a song) was queued to be heard
    tried: bool = False  # a call that could change something: an action, or a tool not offered
    succeeded: bool = False  # an action succeeded; a look-up alone changes nothing
    clean: bool = False  # an action's result was `ok` and no tried action failed or was unsure
    spoiled: bool = False  # a tried action did not succeed: `clean` stays false from then on
    uncertain: bool = False  # an action may or may not have gone through (`Result.uncertain`)
    wins: int = 0  # how many action calls succeeded: the deeds a reply may say were done
    won: set[str] = field(default_factory=set[str])  # the actions that succeeded, by name
    lost: list[str] = field(default_factory=list[str])  # actions tried that did not succeed
    done: list[str] = field(default_factory=list[str])  # the spoken sentences of those actions
    calls: int = 0
    earned: int = 0  # steps and calls earned by the sounds played (`MAX_SOUND_PARTS`)
    step_began: float = 0.0  # when the step in flight asked the model
    stale: dict[str, tuple[str, tuple[str, int, int] | None]] = field(default_factory=dict)
    denied: dict[str, tuple[str, str]] = field(default_factory=dict)
    discoveries: dict[str, str] = field(default_factory=dict, repr=False)
    web_actions: dict[int, str] = field(default_factory=dict)
    # A look-up's hash by its call's id(), then by the id() of the message that holds its result.
    looking: dict[int, str] = field(default_factory=dict)
    given: dict[int, str] = field(default_factory=dict)
    # The look-ups allowed again since making room took their results away: once each.
    freed: set[str] = field(default_factory=set[str])
    seen: set[str] = field(default_factory=set[str])
    # The calls the remembered conversation holds with their results (`kept_calls`), and those of
    # them the model was already pointed to in this request.
    kept: set[str] = field(default_factory=set[str])
    reminded: set[str] = field(default_factory=set[str])
    # The words of the results the remembered conversation keeps, but those of searches of other
    # conversations (`kept_words`), for `Operation.looks_for`.
    kept_words: frozenset[str] = frozenset()
    # The look-ups among `seen`: an action may change what they read, so it frees them to be
    # made again (`_note_tried`).
    reads: set[str] = field(default_factory=set[str])
    pages: dict[str, set[str]] = field(default_factory=dict[str, set[str]])
    acted: int = 0  # how many actions ran so far in the request
    # Each action call by its hash: how many actions had run once it was made, itself counted only
    # if it ran. A repeat of it is an action like any other once another one ran since (run the
    # tests, edit, run them again; a program refused for a window that has changed by now).
    acted_by: dict[str, int] = field(default_factory=dict[str, int])
    # An action call's id(), with its hash.
    asked: dict[int, str] = field(default_factory=dict[int, str])
    unbound: set[str] = field(default_factory=set[str])  # calls whose target check refused once
    web_evidence: set[str] = field(default_factory=set[str])
    search_urls: set[str] = field(default_factory=set[str])
    opened_urls: set[str] = field(default_factory=set[str])
    web_stagnant_calls: set[int] = field(default_factory=set[int])
    actions: list[str] = field(default_factory=list[str])

    looked: list[str] = field(default_factory=list[str])  # each look-up and what it asked for
    lookups: int = 0  # look-ups that ran in this turn, however many `looked` keeps
    rate: float = 0.0  # tokens a second the model last wrote at, 0 while unknown
    thought: str = ""  # the thinking of the model's latest message, cut to what a turn keeps
    # The calls made in the mode the request was switched out of, remembered with its own.
    earlier: list[str] = field(default_factory=list[str])
    steered: list[str] = field(default_factory=list[str])  # the owner's words typed in meanwhile
    # Words heard in PC audio that joined a request PC audio began, each as the model read it.
    overheard: list[str] = field(default_factory=list[str])
    # What PC audio said in a request it began: its first words and its steers, as said.
    pc_words: list[str] = field(default_factory=list[str])
    # The answer being said was stopped for words said over it: the steer says what was heard.
    interrupted: bool = False
    noted: list[str] = field(default_factory=list[str])  # Jarvis's own notes that joined it
    stream: ReplyStream | None = None  # the last model call's, when the reply is spoken
    thinking: Thinking | None = None  # how the next model call thinks; the model may raise it
    loaded: tuple[str, ...] = ()  # tool groups the model asked for (`use_tools`), in that order
    offered: tuple[str, ...] = ()  # ... of which the last model call was offered the tools
    plain: bool = False  # a plain command runs (`_shortcut`): the owner's own words, no model call
    refused: int = 0  # calls to tools the model was not offered: no actions, but tries all the same
    hidden: set[int] = field(default_factory=set[int])  # id() of calls refused as not offered now
    switch: str = ""  # the mode this request was moved to (`switch_model`): it is answered again
    looks: list[Picture] = field(default_factory=list[Picture])  # screenshots to show next
    thorough: bool = False  # the model asked for a thorough look: the deeper ceilings hold (#120)
    told: bool = False  # the owner was told what this step does: the model's line or a slow one
    hooks: Hooks | None = None  # what the request tells its front end (context, compaction)
    # The no-progress guard: the calls that worked (name and arguments), the model calls in a row
    # with none new and no todo change, whether this step brought one, and whether it ended the run.
    made: set[str] = field(default_factory=set[str])
    idle: int = 0
    progressed: bool = False
    stalled: bool = False
    steps_used: int = 0
    model_calls: int = 0  # model calls that answered: a checkpoint is taken every few
    checkpointed: int = 0  # ... the count at the last one
    # What a long run needs to carry on after its messages were condensed or lost (`longrun`).
    todo_rows: list[dict[str, object]] = field(default_factory=list[dict[str, object]])
    touched: dict[str, None] = field(default_factory=dict[str, None])  # files it wrote, in order
    ledger: list[str] = field(default_factory=list[str])  # its calls since the last summary
    summary: str = ""  # the work so far, as the model summarised it
    prompt_tokens: int = 0
    summary_cost: int = 0
    compactions: int = 0
    last_compaction_call: int = -1
    immediate_refills: int = 0
    summary_failed: bool = False
    used: int = 0  # the tokens the context holds now: the last call's count, plus what joined
    words: str = ""  # the request as the owner made it, for a checkpoint

    @property
    def refilling(self) -> bool:
        """Whether consecutive summaries all ran out of room immediately."""
        return self.immediate_refills >= MAX_IMMEDIATE_REFILLS

    @property
    def worked(self) -> bool:
        """Whether a call of this turn succeeded, a look-up included (not the reply call)."""
        return any(a.endswith(" -> ok") and not a.startswith(NO_ACTION) for a in self.actions)

    def unbind(self, key: str, *, nudge: bool) -> None:
        """Let a call refused before it ran be made again (`unbound`): once, a nudge every time."""
        if not nudge:
            if key in self.unbound:
                return
            self.unbound.add(key)
        self.seen.discard(key)


@dataclass(frozen=True, slots=True)
class ApprovedCall:
    """A call the policy allowed and the owner approved where asked: only its run is left."""

    op: Operation
    args: dict[str, Any]
    digest: str
    began: float = 0.0


REPEATED = Result(
    "Not run: this exact call was already made in this request. Use its result above.", ok=False
)
REMEMBERED = Result(
    "Not run: this exact call was made in an earlier request of this conversation, and its result "
    "is above. Answer from it. Only if a fresh result is needed (the owner asked to check again), "
    "make the call again.",
    ok=False,
)


FOUND_ABOVE = Result(
    "Not run: what this looks for is already in this conversation's results above. Answer from "
    "them. Only if the owner meant an earlier conversation, make the call again.",
    ok=False,
)

_FROM_OTHER_TALKS = f'<data origin="{Origin.TRANSCRIPT.value}"'


def words_of(text: str) -> frozenset[str]:
    """Return the words of `text`, lower-cased, as `kept_words` and `found_above` compare them."""
    return frozenset(re.findall(r"\w+", text.casefold()))


def kept_words(messages: list[dict[str, Any]]) -> frozenset[str]:
    """Return the words of the calls and results in remembered `messages`, but other talks'.

    A call's arguments count (the address of a page read, the words searched) with its result.
    What a search of earlier conversations asked and found is left out, so digging further into
    them is never taken for a question about this one.
    """
    other = {
        str(m.get("tool_call_id", ""))
        for m in messages
        if m.get("role") == "tool"
        and str(m.get("content", "")).lstrip().startswith(_FROM_OTHER_TALKS)
    }
    found: set[str] = set()
    for message in messages:
        if message.get("role") == "tool":
            if str(message.get("tool_call_id", "")) not in other:
                found |= words_of(str(message.get("content", "")))
        elif message.get("role") == "assistant":
            for call in message.get("tool_calls") or ():
                function = call.get("function") if isinstance(call, dict) else None
                if isinstance(function, dict) and str(call.get("id", "")) not in other:
                    found |= words_of(str(function.get("arguments") or ""))
    return frozenset(found)


_STEM = 4  # letters two forms of a word share at the least ("start", "starts")


def _same_word(wanted: str, kept: str) -> bool:
    """Whether two words are one, or forms of one: they differ only in their last two letters."""
    if wanted == kept:
        return True
    shared = next(
        (at for at, (a, b) in enumerate(zip(wanted, kept, strict=False)) if a != b),
        min(len(wanted), len(kept)),
    )
    return shared >= max(_STEM, min(len(wanted), len(kept)) - 2)


def found_above(looked_for: str, kept: frozenset[str]) -> bool:
    """Return whether every word of `looked_for` is among `kept`, in some form; never for none."""
    wanted = words_of(looked_for)
    return bool(wanted) and all(
        word in kept or any(_same_word(word, k) for k in kept) for word in wanted
    )


def kept_calls(messages: list[dict[str, Any]]) -> set[str]:
    """Return the identities (`action_hash`) of the calls in remembered `messages` with a result."""
    answered = {str(m.get("tool_call_id", "")) for m in messages if m.get("role") == "tool"}
    found: set[str] = set()
    for message in messages:
        if message.get("role") != "assistant":
            continue
        for call in message.get("tool_calls") or ():
            function = call.get("function") if isinstance(call, dict) else None
            if not isinstance(function, dict) or str(call.get("id", "")) not in answered:
                continue
            try:
                args = json.loads(str(function.get("arguments") or "{}"))
            except ValueError:
                continue
            if isinstance(args, dict):
                found.add(action_hash(str(function.get("name", "")), args))
    return found
