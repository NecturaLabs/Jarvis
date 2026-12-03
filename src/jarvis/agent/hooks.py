"""What a front end gives one request (`Hooks`) and what it hears back during it."""

import hashlib
from contextlib import nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from jarvis import shortcuts

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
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


type Outcome = Literal["completed", "stopped", "failed"]  # how a request ended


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
    `handle` returns replaces it. `steer` returns what the owner typed while the request runs
    (a window), taken once: it joins the request as the owner's own words before the next
    model call. `notices` returns, taken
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
    if it was interrupted by a new request. `progress` hears how each answer is being written
    (`Progress`), so a window can show it is not stalled. `commands` says how far the way the
    request was made lets it take a plain command (`shortcuts.Reach`): none by default, so typed
    words always reach the model, and the voice sets it for words spoken to Jarvis.
    `pc_overlap` is None unless the voice also listens to PC audio; then it says whether PC
    audio played, held the wake word or was being captured within `echo.OVERLAP_S` of this
    microphone request. One that stays the owner's is refused a serious call, since nothing
    asks (#86). `pc_wake_gap_s` is the seconds from PC audio's last
    wake word to this request's (None: none heard), and `pc_echo` what the signal check found:
    "echo", "none" or "not_run". `unchecked_audio` marks a microphone request made while another
    program played audio (or that could not be told) when PC audio is not listened to, so no
    echo check ran: a caller's voice from the speakers may be what the microphone heard, and
    only a serious call refuses it (#114). It is not `pc_overlap`, which more refusals read.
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
    steer: Callable[[], list[str]] = list
    notices: Callable[[], list[Notice]] = list
    play: Callable[[Sound], None] | None = None
    hushed: Callable[[], bool] = lambda: False
    making_sound: Callable[[], AbstractContextManager[None]] = nullcontext
    input_recording: str = ""  # basename of a saved microphone WAV, for the local audit only
    condensed: Callable[[str], None] = lambda _note: None
    # Each audit event of the request as it is recorded: a front end that shows no audit log of
    # its own (a coding app) shows the calls made and their results with it.
    recorded: Callable[[dict[str, object]], None] | None = None
    finished: Callable[[Outcome], None] = lambda _outcome: None
    session: Callable[[str], None] = lambda _session: None
    progress: Callable[[Progress], None] | None = None
    heard_reply: Callable[[], str | None] = lambda: None
    pc_audio_at: float | None = None  # boot clock when the request was heard
    pc_overlap: bool | None = None
    pc_wake_gap_s: float | None = None
    pc_echo: str = ""
    unchecked_audio: bool = False
    commands: shortcuts.Reach = shortcuts.Reach.NONE
    # Told the name of an operation marked `slow` as it starts.
    started_slow: Callable[[str], None] = lambda _op: None


def audit_args(op: Operation | None, args: Mapping[str, Any]) -> dict[str, Any]:
    """Return the arguments as the audit log keeps them: an operation's `hashed` ones as digests."""
    hashed = op.hashed if op is not None else frozenset[str]()
    return {
        key: {"sha256": hashlib.sha256(str(value).encode()).hexdigest(), "chars": len(str(value))}
        if key in hashed
        else value
        for key, value in args.items()
    }
