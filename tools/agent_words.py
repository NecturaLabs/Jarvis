"""What Jarvis says of a request and tells the model of it, for the tests and tools here.

The sentences of `contracts/` are read from there. The rest are Rust's own (`cli-rs/engine`,
`host-rs/agent`), and a test or tool that looks for them reads them here.
"""

from typing import Final

from rust_agent import Limits

from jarvis import contract, wording


def _owned(name: str) -> str:
    """Return a sentence that names the user as the voice does."""
    text = contract.TEXTS["request"][name]
    return text.replace("the user", "the owner").replace("The user", "The owner")


_ENDINGS: dict[str, str] = contract.REPLIES["endings"]
CALLS: dict[str, str] = contract.REPLIES["calls"]
_SAID: Final = contract.MODEL_SERVER["said"]

ACTED_FIRST: str = _ENDINGS["acted_first"]
CALL_TOO_LONG: str = _ENDINGS["call_too_long"]
CANT_SEE: str = CALLS["cant_see"]
CONTEXT_FULL: str = _SAID["context_full"]
LOOKED_ENOUGH: str = contract.TEXTS["request"]["looked_enough"]
LOST: str = _ENDINGS["lost"]
LOST_AFTER: str = _ENDINGS["lost_after"]
MAINTENANCE: str = contract.TEXTS["service"]["maintenance"]
MAYBE_DONE: str = _ENDINGS["maybe_done"]
MODEL_DOWN: str = _SAID["down"]
MODEL_MISSING: str = _SAID["missing"]
MODEL_OFF: str = _SAID["off"]
NOTHING_TO_ADD: str = _ENDINGS["done"]
NOT_CLEAN: str = _ENDINGS["not_clean"]
NO_ANSWER: str = _ENDINGS["no_answer"]
NO_ENGINE: str = _ENDINGS["no_engine"]
NO_PROGRESS_REMINDER = contract.TEXTS["limits"]["no_progress"]
NO_SOUND: str = CALLS["no_sound"]
PICTURES_OFF: str = _ENDINGS["pictures_off"]
QUIET_OVERRULED = wording.line(wording.NOT_RUN, CALLS["quiet_overruled"], wording.TELL_OWNER)
STOPPED: str = _ENDINGS["mark"]
STOPPED_AFTER_LOOKING: str = _ENDINGS["stopped_after_looking"]
STOPPED_REPLY: str = _ENDINGS["stopped"]
TOO_LONG: str = _ENDINGS["took_too_long"]
TOO_LONG_ALONE: str = _SAID["too_long_alone"]
TOO_LONG_ALONE_AFTER: str = _SAID["too_long_alone_after"]
TOO_LONG_WORK: str = _SAID["too_long_work"]
ASKED_FIRST_REMINDER: str = _owned("asked_first")
UNLOOKED_REMINDER: str = _owned("unlooked")

CARRY_ON = (
    "(Jarvis's note: carry on with the request from the summary above. If the work in it already "
    "does what was asked, answer now. Otherwise make the next call of your plan. Do not start "
    "again.)"
)
CUT_SHORT = "That is as far as one reply goes. Ask me to go on."
FAILED_REMINDER = (
    "System check: no action in this request succeeded, so nothing has changed. Say plainly "
    "what went wrong, without saying that anything was done. The owner has not seen your last "
    "reply, so give your answer in full."
)
GO_ON = (
    "System note: your reply above reached the length one answer may take and was cut off there. "
    "Write the rest of it now, starting exactly where it stopped, even in the middle of a word, "
    "a list or a table. Repeat nothing already written and add no preamble."
)
LOOKED_REMINDER = (
    "System check: the tools you called in this request only look things up, so nothing has "
    "changed. If the owner asked for an action, call the right tool now. Otherwise answer "
    "without saying that anything was done. The owner has not seen your last reply, so give "
    "your answer in full."
)
LOOPED = "I was repeating myself, so the rest is left out."  # never a claim of action
NOT_ALL = "Not all of that was done."
NO_ACTION = "no_action"
NO_ACTION_REMINDER = (
    "System check: you called no tool in this request, so nothing has changed. If the owner "
    "asked for an action, call the right tool now. Otherwise answer without saying that anything "
    "was done; what your memory shows you kept in an earlier request may be told as such ("
    '"I saved it earlier"). The owner has not seen your last reply, so give your answer in full.'
)
OPEN_APP = "open_app"  # offered where Jarvis can see and open the owner's programs
PRIME_WORDS = "Hello."  # what stands in for a request then; the model's answer is dropped
THINK_HARDER = "think_harder"
TOO_MANY_STEPS = "That needed too many steps, so I stopped."
UNCERTAIN_REMINDER = (
    "System check: an action in this request may or may not have gone through, so what it did "
    "is unknown. Tell the owner plainly that it may or may not have worked; don't say it was "
    "done, and don't say that nothing changed. The owner has not seen your last reply, so give "
    "your answer in full."
)
UNDONE = "That was not done."
WORDS_REMINDER = (
    "System check: your last answer had no words. Answer the owner now, in words, from what the "
    "tools returned; if they did not answer it, say so plainly."
)

# Tools that whoever is heard in PC audio changes nothing with.
HEARD_NEVER_CHANGES = frozenset(contract.GATE["tools"]["heard_never_changes"])

MAX_CALLS_PER_TURN = Limits().max_tool_calls
MAX_SECONDS = Limits().max_seconds
MAX_STEPS = Limits().max_steps
MAX_TOOL_TEXT = Limits().tool_text_chars
MEMORY_IDLE_S = Limits().memory_idle_s
CALL_IDLE_S = 300.0
COLD_LOAD_S = 180.0  # extra time when the model must load first (measured ~107 s while gaming)
CONTEXT_MARGIN = 512  # tokens kept free of the estimate, for the template and estimate error
HEARD_JUST_BEFORE_S = 120.0
MAX_DONE_SHOWN = 5  # the newest actions a stopped request's reply lists
MAX_GO_ON = 12
MAX_SIDE_BY_SIDE = 4  # read-only look-ups of one model message run at once, at most
MAX_STREAMED_CHARS = 4000  # no more is spoken before an answer is whole (no_action's reply cap)
PRINTS_PATHS = frozenset({"list_dir", "search_files", "artifact_list"})
WATCH_CHECK_S = 15.0
