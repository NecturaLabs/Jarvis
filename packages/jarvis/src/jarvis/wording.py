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

from typing import TYPE_CHECKING, Final

from jarvis import contract

if TYPE_CHECKING:
    from collections.abc import Iterable

PREFIXES: Final = tuple(contract.REPLIES["failed_call"])
REFUSED, FAILED, NOT_RUN, UNCERTAIN, STOPPED = PREFIXES
QUIET = "Quiet"  # not a failure: the request ends in silence (`stay_quiet`)

# The next steps a failed result may end with, one at a time.
TELL_OWNER: Final[str] = contract.REPLIES["calls"]["tell_owner"]
ASK_WHICH = "Ask the owner which one they mean."
NO_RETRY = "Don't try it again in this request."
GO_ON = "Go on without it, and tell the owner what is left."

_OWNER: Final = contract.GATE["owner"]
# Why only the owner's own request can do something.
HEARD: Final[str] = _OWNER["why"]["heard"]
READ_OUTSIDE: Final[str] = _OWNER["why"]["outside"]
SCHEDULED: Final[str] = _OWNER["why"]["scheduled"]
NEAR_PC_AUDIO: Final[str] = _OWNER["why"]["overlap"]

# What outside text of each origin (`policy.Origin`) is, in the owner's terms, for `read_outside`.
OUTSIDE_KINDS: Final[dict[str, str]] = _OWNER["read"]
# Outside text a request only remembers (`operations.REMEMBERED_ORIGINS`, which all start so).
EARLIER_TURNS: Final[str] = _OWNER["earlier"]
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


OWNER_CAN_ASK: Final[str] = _OWNER["step"]["ask"]
READ_OUTSIDE_STEP: Final[str] = _OWNER["step"]["outside"]
REMEMBERED_STEP: Final[str] = _OWNER["step"]["remembered"]
HEARD_STEP: Final[str] = _OWNER["step"]["heard"]
NEAR_PC_AUDIO_STEP: Final[str] = _OWNER["step"]["overlap"]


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
    return _OWNER["only"].format(action=action, why=why, step=step)
