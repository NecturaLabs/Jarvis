"""What Jarvis is doing now, in a few words, for the voice's working line and for the page.

A tool's name or a search can hold other people's words, so each is shown as plain characters, cut
to a readable length.
"""

from dataclasses import dataclass
from typing import Any, Final

from jarvis import contract
from jarvis.jsonutil import obj

VOICE_VIA = "voice"  # the `via` of every event the voice service's agent writes
_PROGRESS: Final[dict[str, Any]] = contract.jarvisctl()["progress"]
_SAID: Final[dict[str, str]] = _PROGRESS["said"]
MAX_SHOWN_CHARS: int = _PROGRESS["tool_characters"]


def _plain(value: object) -> str:
    """Return outside text as one line of printable characters, cut to a readable length."""
    text = " ".join("".join(c if c.isprintable() else " " for c in str(value)).split())
    return text if len(text) <= MAX_SHOWN_CHARS else text[: MAX_SHOWN_CHARS - 1] + "…"


def _action(op: object) -> str:
    words = _plain(str(op).removeprefix("spotify_").replace("_", " "))
    return words[:1].upper() + words[1:]


_LABELS = {
    "web_search": "Searching the web",
    "web_read": "Reading a page",
    "open_url": "Opening a page in your browser",
    "reddit_search": "Searching Reddit",
    "reddit_read": "Reading a Reddit thread",
    "image_search": "Searching for pictures",
    "browser_open": "Opening the page",
    "browser_act": "Using the page",
    "weather": "Checking the weather",
    "time_now": "Checking the time",
    "read_skill": "Reading a skill",
    "os_skill": "Reading Omarchy's guide",
    "no_action": "Writing",
    "think_harder": "Thinking harder",
    "switch_model": "Switching the model",
    "switch_profile": "Switching the profile",
}


THOUSAND = 1000  # token counts from here on are shown in thousands


@dataclass(frozen=True, slots=True)
class Doing:
    """What the work in hand is: what Jarvis does, the tokens so far and how fast.

    The tokens read "1.2k" and the rate "66 tok/s"; each is "" when not known.
    """

    verb: str
    tokens: str = ""
    rate: str = ""


def progress_parts(doing: str, tokens: int, rate: float) -> Doing:
    """Return the working line's parts while an answer is written: what, about how much, how fast.

    `doing` is "thinking", "reply" or the tool call being written (`agent.Progress`).
    """
    what = (
        _SAID["thinking"]
        if doing == "thinking"
        else _SAID["reply"]
        if doing in {"reply", "no_action"}
        else _SAID["call"].format(what=_plain(doing.replace("_", " ")))
    )
    count = f"{tokens / THOUSAND:.1f}k" if tokens >= THOUSAND else str(tokens)
    return Doing(what, count, _SAID["speed"].format(rate=f"{rate:.0f}") if rate > 0 else "")


def progress_label(doing: str, tokens: int, rate: float) -> str:
    """Return the same as one line of words, for a front end that shows only text."""
    parts = progress_parts(doing, tokens, rate)
    line = _SAID["fast" if parts.rate else "line"]
    return line.format(what=parts.verb, tokens=parts.tokens, speed=parts.rate)


_THINKING_LABELS = frozenset({"Thinking", "Thinking harder", "Writing"})


# Looking things up, said by purpose: a search names what it is for, and reading what it found
# is researching it, not "reading a page" (the owner, 2026-12-02).
_SEARCH_LABELS = frozenset({"Searching the web", "Searching Reddit"})
_RESEARCH_LABELS = frozenset({"Reading a page", "Reading a Reddit thread"})
_SEARCH_OPS = frozenset({"web_search", "reddit_search"})
MAX_TOPIC_WORDS = 8


def research_topic(entry: dict[str, object]) -> str:
    """Return what a search event looks for, in its first few words; "" for any other event."""
    if entry.get("event") != "tool_call" or entry.get("op") not in _SEARCH_OPS:
        return ""
    query = obj(entry.get("args")).get("query")
    if not isinstance(query, str):
        return ""
    return " ".join(_plain(query).split()[:MAX_TOPIC_WORDS])


def spoken_working(label: str | None, topic: str = "") -> str:
    """Return a short line to say aloud for the work in hand, from the working line's `label`.

    None is no event yet. A label that names a tool call's own words ("Running Brand new op")
    says nothing worth reading aloud, so it becomes a plain "Working on it." A search says what
    it looks for and reading what it found is "Researching" it, by the request's `topic`.
    """
    if label is None or label in _THINKING_LABELS:
        return "Still thinking."
    if label.startswith("Running "):
        return "Working on it."
    if label in _SEARCH_LABELS and topic:
        return f"{label} for {topic}."
    if label in _RESEARCH_LABELS:
        return f"Researching {topic or 'it'}."
    return f"{label}."


# What Jarvis does after each of these events: a compaction is announced as it starts.
_WORKING = {
    "tool_result": "Thinking",
    "tool_failed": "Thinking",
    "model_call": "Thinking",
    "request_compacting": "Compacting the run's notes",
    "memory_summarizing": contract.TEXTS["compaction"]["running"],
    "request_compacted": "Thinking",
    "memory_summarized": "Thinking",
}


def working_label(entry: dict[str, object]) -> str | None:
    """Return what Jarvis is doing after this event, for the working line; None to keep it."""
    event = entry.get("event")
    if event == "tool_call":
        op = str(entry.get("op", ""))
        if op.startswith("spotify_"):
            return "Talking to Spotify"
        return _LABELS.get(op, f"Running {_action(op)}")
    return _WORKING.get(str(event))
