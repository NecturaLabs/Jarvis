"""What a front end gives one request (`Hooks`) and what it hears back during it."""

import hashlib
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from jarvis import shortcuts
from jarvis.policy import Origin

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from contextlib import AbstractContextManager

    from jarvis.operations import Notice, Operation, Sound

PROGRESS_EVERY_S = 0.5  # the most often the working line hears how an answer is going


@dataclass(frozen=True, slots=True)
class Progress:
    """How the answer being written is going, for a working line that never looks stalled.

    `doing` is "thinking", "reply", or the name of the tool call being written. `tokens` counts,
    roughly, everything the model wrote in this answer so far, its thinking included; `seconds`
    is the time since the answer's first piece. `step` is the number of this model call in the
    request (1 for the first) and `last` the sentence the last action done in it gave ("Created
    game.js."), "" before any; 0 and "" where a caller does not know them.
    """

    doing: str
    tokens: int
    seconds: float
    step: int = 0
    last: str = ""

    @property
    def rate(self) -> float:
        """Tokens a second so far (0 before a second of writing)."""
        return self.tokens / self.seconds if self.seconds >= 1 else 0.0


@dataclass(frozen=True, slots=True)
class ContextUse:
    """How full the model's context is, for the owner to see.

    `used` is what the model read and wrote in the last call (as the server counted it, else
    estimated); `fixed` the prompt and tool definitions; `memory` the remembered conversation.
    """

    used: int
    window: int
    fixed: int
    memory: int
    memory_budget: int
    turns: int
    summarized: bool
    estimated: bool = False


type Outcome = Literal["completed", "stopped", "failed"]  # how a request ended


def blocked_action(reason: str, source: str) -> str:
    """Explain a client refusal without quoting any untrusted content."""
    origin = {"shell": "command output", "file": "a file", "web": "a web page"}.get(
        source, "external content"
    )
    if reason == "outside_target":
        return f"The target came from {origin}. This action needs your explicit request."
    return f"After reading {origin}, I need your explicit request for this action."


@dataclass(frozen=True, slots=True)
class CallShown:
    """A call as the model gave it, for a front end that shows the work in full.

    Told once as the call is decided, before its `tool_call` audit event (`text` None), and
    again once it ran, with the text its result gave back. `digest` is the `action` of the
    call's audit events, so the two can be matched to them. `seconds` is how long the call
    itself ran, told with its result: calls of one message run side by side and are told
    together once the slowest ends.
    """

    op: str
    args: Mapping[str, Any]
    digest: str
    text: str | None = None
    ok: bool = True
    seconds: float | None = None
    change: tuple[str, str] | None = field(default=None, repr=False)
    cancelled: bool = False
    reason: str = ""
    source: str = ""
    check_exit: int | None = None


@dataclass(frozen=True, slots=True)
class Steer:
    """Words that join a request while it runs (`Hooks.steer`), with whose words they are.

    `origin` is the owner's (`OWNER_SPEECH`: typed, or said into the microphone) or PC audio's
    (`PC_AUDIO`). Words heard in PC audio join only a request PC audio began; the agent refuses
    them anywhere else, and they stay outside data. `heard` is what was heard of the request's
    answer before they were said over it ("" when nothing was), so the model knows what the
    owner or the caller has already heard. The owner's words over a request PC audio began make
    it the owner's (`Request.take_over`), and words heard in PC audio no longer steer it.
    """

    text: str
    origin: Origin = Origin.OWNER_SPEECH
    heard: str = ""
    # The owner's words came just after PC audio played: a request PC audio began that they take
    # over carries the mark (`Request.take_over`).
    pc_overlap: bool = False


@dataclass(frozen=True, slots=True)
class Hooks:
    """How the agent reaches the owner during a request.

    `waking` is called when the model has to load first and `still_waiting` once more if that
    takes long; both run beside the model call and have finished before anything else is said.
    Nothing asks the owner before an action (ADR 0041). `cancelled` turning true (Jarvis is
    stopping, or the owner spoke over it) ends the request.
    With `speak`, the reply is spoken through it, sentence by sentence and while the model is
    still writing; `hush` drops what was passed to `speak` and not yet heard, and `quiet` is
    called after it when the owner asked for silence, so the channel waits for the wake word
    again even if words were heard before the request ended. `draft` gets the reply as far as
    it has been written, at the same points, for a window to show it growing; the reply
    `handle` returns replaces it. `steer` returns what was said or typed while the request runs,
    taken once: the owner's words (plain text, or a `Steer`) join the request as theirs, and
    words heard in PC audio join a request PC audio began as heard text, before the next model
    call. `steering` turns true while such words wait to be taken: the answer being written
    stops for them, and a call not yet run waits for the model to read them. With
    `steer_cuts_answer` False (typed words in a window, not a voice speaking over its reply), only
    output not yet shown stops for them (thinking, or a call being written): an answer whose words
    have reached the window is finished, and words its request never took are left for the next
    one, as a coding agent's queue does. `until_heard` is
    asked once a reply is written: it waits until the reply has played to its end, or words
    said over it wait to steer the request (`steering`), and says True for the latter; the model
    then goes on in the same request. `notices` returns, taken
    the same way, words that are not the owner's typed ones: what they picked among options the
    model wrote, or that a question of the model's went unanswered (`ask_owner`). They join the
    request as Jarvis's own notes, never as the owner's words. `condensed` gets one line
    saying the remembered conversation was condensed to make room, after the reply (a window
    shows it; a voice need not say it). With `play`, a sound an operation made (a song) is
    played through it, queued after the words passed to `speak`; without it, such an
    operation's result is a failure, since nothing could be heard. `hushed` turns true once
    nothing more of the request can be heard (hushed, spoken over, paused), and an operation
    making a sound runs inside `making_sound()`, so a voice can listen for its wake word
    meanwhile (`Request.hushed`, `Request.making_sound`). `finished` is told how the request
    ended once its reply is recorded (`Outcome`), so a scheduled request's result can be kept.
    `heard_reply` waits for the voice channel to finish playback and returns the part heard
    if it was interrupted by a new request. `answering` is told, once per answer, as the model
    begins writing words that are to be spoken, before any of them is whole, so a voice need not
    fill the wait with a line of its own. `progress` hears how each answer is being written
    (`Progress`), so a window can show it is not stalled. `commands` says how far the way the
    request was made lets it take a plain command (`shortcuts.Reach`): none by default, so typed
    words always reach the model, and the voice sets it for words spoken to Jarvis.
    `pc_overlap` is None unless the voice also listens to PC audio; then it says whether PC
    audio played, held the wake word or was being captured within `echo.OVERLAP_S` of this
    microphone request. One that stays the owner's is refused a serious call, since nothing
    asks (#86). `pc_wake_gap_s` is the seconds from PC audio's last
    wake word to this request's (None: none heard), and `pc_echo` what the signal check found:
    "echo", "none" or "not_run", or "muted" when PC audio was muted and no check ran, which is only
    audited (ADR 0056).
    `context` hears how full the model's context is, `{"used", "window", "estimated"}` in tokens:
    after every model call (from its own usage, `estimated` False) and after every tool result
    joins the request (an estimate), and after a compaction. `compacted` hears
    `{"before", "after"}` once for each time the request's own work was condensed to make room
    (the run goes on by itself). `model_turn` wraps every model call the request makes, the
    summary of a compaction too, in `with hooks.model_turn():`: it may wait for the model's turn
    and may raise `ModelCancelledError` when the request is stopped while it waits. `checkpoint`
    is given a JSON snapshot of the request at every compaction and every 8 model calls, to carry
    the work on in a new process (`Agent.handle(..., resume=snapshot)`). A hook that raises
    (but `model_turn`) never ends the request.
    `session` is told the transcript session the request is kept in, "" when none is kept (a
    request heard in PC audio, or no transcripts), once the conversation is brought up to date:
    the voice library labels the request's recording with it (ADR 0044).
    `preview` gets the reply as far as the model has written it, with every streamed piece,
    before its sentences are checked: only for a window that shows it growing and puts the
    reply `handle` returns in its place (`draft` gets the checked sentences). It shows no call
    written as text and stops where speaking would hold back.
    """

    waking: Callable[[], None] = lambda: None
    still_waiting: Callable[[], None] = lambda: None
    cancelled: Callable[[], bool] = lambda: False
    speak: Callable[[str], None] | None = None
    draft: Callable[[str], None] | None = None
    preview: Callable[[str], None] | None = None
    hush: Callable[[], None] = lambda: None
    quiet: Callable[[], None] = lambda: None
    steer: Callable[[], Sequence[str | Steer]] = tuple
    steering: Callable[[], bool] = lambda: False
    steer_cuts_answer: bool = True
    defer_answer: bool = False  # downstream proof or delivery can still replace this reply
    until_heard: Callable[[], bool] = lambda: False
    notices: Callable[[], list[Notice]] = list
    play: Callable[[Sound], None] | None = None
    hushed: Callable[[], bool] = lambda: False
    making_sound: Callable[[], AbstractContextManager[None]] = nullcontext
    input_recording: str = ""  # basename of a saved microphone WAV, for the local audit only
    condensed: Callable[[str], None] = lambda _note: None
    # Each audit event of the request as it is recorded: a front end that shows no audit log of
    # its own (a coding app) shows the calls made and their results with it.
    recorded: Callable[[dict[str, object]], None] | None = None
    # Each call as it is decided and once it ran (`CallShown`), and the model's thinking of each
    # answer that had any: for a front end that shows the work in full (the web chat).
    call_shown: Callable[[CallShown], None] | None = None
    thought: Callable[[str], None] | None = None
    finished: Callable[[Outcome], None] = lambda _outcome: None
    session: Callable[[str], None] = lambda _session: None
    progress: Callable[[Progress], None] | None = None
    heard_reply: Callable[[], str | None] = lambda: None
    answering: Callable[[], None] = lambda: None
    pc_audio_at: float | None = None  # boot clock when the request was heard
    pc_overlap: bool | None = None
    pc_wake_gap_s: float | None = None
    pc_echo: str = ""
    commands: shortcuts.Reach = shortcuts.Reach.NONE
    # Told the name of an operation marked `slow` as it starts.
    started_slow: Callable[[str], None] = lambda _op: None
    narrate: Callable[[str], bool] = lambda _line: False
    context: Callable[[dict[str, int | bool]], None] | None = None
    compacted: Callable[[dict[str, int]], None] | None = None
    model_turn: Callable[[], AbstractContextManager[object]] | None = None
    checkpoint: Callable[[dict[str, object]], None] | None = None
    checkpoint_each_step: bool = False
    # A label and the exact read excerpt go in. Only the local reference ID comes back.
    cite: Callable[[str, str], str] | None = None


def audit_args(op: Operation | None, args: Mapping[str, Any]) -> dict[str, Any]:
    """Return the arguments as the audit log keeps them: an operation's `hashed` ones as digests."""
    hashed = op.hashed if op is not None else frozenset[str]()
    return {
        key: {"sha256": hashlib.sha256(str(value).encode()).hexdigest(), "chars": len(str(value))}
        if key in hashed
        else value
        for key, value in args.items()
    }
