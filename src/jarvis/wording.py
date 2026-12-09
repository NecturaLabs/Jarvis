"""The one shape of what a tool tells the model when it did not do what was asked.

Every such text is a prefix, the reason and at most one next step, written to the model as
"you", with the owner called "the owner" and never "I" or "Jarvis". The prefix says what
happened:

- `Refused`: the boundaries, the policy or the request's origin did not allow it;
- `Failed`: it was tried and did not work;
- `Not run`: the call itself could not be run (no such tool, bad arguments, no time left);
- `Uncertain`: it may or may not have taken effect;
- `Stopped`: it was cut short part way.

An operation raises the error that matches (`OperationError` for Failed, `OperationRefusedError`
for Refused, `UncertainOutcomeError`, `OperationStoppedError`) with the reason and the step, and
the agent adds the prefix. Text the agent writes itself goes through `line`.
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

REFUSED = "Refused"
FAILED = "Failed"
NOT_RUN = "Not run"
UNCERTAIN = "Uncertain"
STOPPED = "Stopped"
QUIET = "Quiet"  # not a failure: the request ends in silence (`stay_quiet`)
PREFIXES = (REFUSED, FAILED, NOT_RUN, UNCERTAIN, STOPPED)

# The next steps a failed result may end with, one at a time.
TELL_OWNER = "Tell the owner in a few words."
ASK_WHICH = "Ask the owner which one they mean."
NO_RETRY = "Don't try it again in this request."
GO_ON = "Go on without it, and tell the owner what is left."

# Why only the owner's own request can do something.
HEARD = "this request was heard in PC audio"
READ_OUTSIDE = "this request read outside text"
SCHEDULED = "this request was scheduled earlier"
NEAR_PC_AUDIO = "PC audio played just before this request"

# What outside text of each origin (`policy.Origin`) is, in the owner's terms, for `read_outside`.
OUTSIDE_KINDS = {
    "web": "a web page",
    "file": "a file",
    "picture": "a picture",
    "spotify": "Spotify's results",
    "process": "a program list",
    "shell": "command output",
    "os_skill": "a skill",
    "plugin_skill": "a skill",
    "pc_audio": "PC audio",
    "transcript": "an earlier conversation",
}
# Outside text a request only remembers (`operations.REMEMBERED_ORIGINS`, which all start so).
EARLIER_TURNS = "earlier turns of the conversation"
_REMEMBERED_PREFIX = "memory"


def read_outside(origins: Iterable[str]) -> str:
    """Return `READ_OUTSIDE` with what the request read ("a web page"), for `owner_only`.

    The model is told what came in, so it never guesses where the request came from. Text only
    remembered from earlier turns is named as such: asking again does not drop it.
    """
    kinds = {OUTSIDE_KINDS[o] for o in origins if o in OUTSIDE_KINDS}
    if any(o.startswith(_REMEMBERED_PREFIX) for o in origins):
        kinds.add(EARLIER_TURNS)
    return f"{READ_OUTSIDE} ({', '.join(sorted(kinds))})" if kinds else READ_OUTSIDE


def sentence(text: str) -> str:
    """Return `text` stripped, with one full stop at its end unless it already ends a sentence."""
    text = text.strip()
    while text.endswith(".."):
        text = text[:-1]
    if text and text[-1] not in ".?!":
        text += "."
    return text


def line(prefix: str, reason: str, step: str = "") -> str:
    """Return `prefix: reason. step`: one line, one full stop after the reason."""
    words = sentence(reason)
    if step:
        words = f"{words} {sentence(step)}"
    return f"{prefix}: {words}"


OWNER_CAN_ASK = "Tell the owner they can ask for it themselves."
READ_OUTSIDE_STEP = (
    "Tell the owner it was not done because this request read that first, and that asking for it "
    "again on its own will do it."
)
REMEMBERED_STEP = (
    "Tell the owner it was not done because the conversation read outside text earlier, and that "
    "it can be done once the conversation is forgotten."
)
HEARD_STEP = "Say that only the owner can ask for this."
NEAR_PC_AUDIO_STEP = (
    "Say the PC was playing audio just then, so it may not have been the owner, and that they "
    "can ask again once it is quiet, or in the chat window."
)


def owner_only(action: str, because: str = "", step: str = OWNER_CAN_ASK) -> str:
    """Return the reason only the owner's own request can do `action` ("change the voice").

    `because` says what this request was instead (`HEARD`, `read_outside`, `SCHEDULED`). The
    step says what to do instead: by default, tell the owner they can ask for it themselves.
    """
    why = f", and {because}" if because else ""
    if because == HEARD and step == OWNER_CAN_ASK:
        step = HEARD_STEP  # said to whoever was heard, who is not the owner
    elif because == NEAR_PC_AUDIO and step == OWNER_CAN_ASK:
        step = NEAR_PC_AUDIO_STEP  # the owner did ask: their words may have been the speakers'
    elif because.startswith(READ_OUTSIDE) and step == OWNER_CAN_ASK:
        # The owner did ask: only what was read stopped it.
        step = REMEMBERED_STEP if EARLIER_TURNS in because else READ_OUTSIDE_STEP
    return f"only the owner's own request can {action}{why}. {step}"
