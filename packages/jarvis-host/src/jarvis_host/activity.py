"""What the chat window shows of Jarvis's audit log: new events as they are written, one entry each.

The log holds other people's words (Spotify names, PC-audio speech, web pages), so every text is
shown as plain characters: nothing in it can draw on the terminal or style the window. A request
and a reply keep all their words and lines (the window renders a reply as Markdown); a step is one
line, cut to a readable length.
"""

import contextlib
import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from typing import TYPE_CHECKING, BinaryIO, Final, cast

from jarvis import contract
from jarvis.jsonutil import obj
from jarvis.memory import NOTED

if TYPE_CHECKING:
    from pathlib import Path

VOICE_VIA = "voice"  # the `via` of every event the voice service's agent writes
MAX_SHOWN_CHARS: int = contract.ACP["limits"]["shown_characters"]
READ_CHUNK = 1 << 16


class AuditTail:
    """Reads the events appended to one audit log since the last read.

    It starts at the log's end, waits for a log that does not exist yet, finishes the old file
    when the log is rotated (moved aside and started again) and reads a truncated log from its
    start again.
    """

    def __init__(self, path: Path) -> None:
        """Follow the log at `path`, from what is written after now."""
        super().__init__()
        self._path = path
        self._file: BinaryIO | None = None
        self._rest = b""
        self._open(at_end=True)

    def _open(self, *, at_end: bool) -> None:
        try:
            file = self._path.open("rb")
        except OSError:
            return
        if at_end:
            file.seek(0, os.SEEK_END)
        self._file = file
        self._rest = b""

    def _drain(self) -> list[bytes]:
        file = self._file
        if file is None:
            return []
        if os.fstat(file.fileno()).st_size < file.tell():
            file.seek(0)
            self._rest = b""
        data = self._rest
        while chunk := file.read(READ_CHUNK):
            data += chunk
        *lines, self._rest = data.split(b"\n")
        return lines

    def _replaced(self) -> bool:
        """Return whether the path now names another file than the one being read."""
        file = self._file
        try:
            now = self._path.stat()
        except OSError:
            return False
        if file is None:
            return True
        held = os.fstat(file.fileno())
        return (now.st_dev, now.st_ino) != (held.st_dev, held.st_ino)

    def read(self) -> list[dict[str, object]]:
        """Return the complete events written since the last read, oldest first."""
        lines = self._drain()
        if self._replaced():
            # What was written to the old log after the read above and before it was moved
            # aside is still in it: nothing writes to it once it is replaced.
            lines += self._drain()
            if self._file is not None:
                with contextlib.suppress(OSError):
                    self._file.close()
            self._file = None
            self._open(at_end=False)
            lines += self._drain()
        return [entry for line in lines if (entry := _entry(line)) is not None]

    def close(self) -> None:
        """Let go of the file."""
        if self._file is not None:
            with contextlib.suppress(OSError):
                self._file.close()
            self._file = None


def _entry(line: bytes) -> dict[str, object] | None:
    try:
        value: object = json.loads(line.decode("utf-8"))
    except ValueError:
        return None
    if not isinstance(value, dict):
        return None
    fields = cast("dict[object, object]", value)
    return {str(key): item for key, item in fields.items()}


@dataclass(frozen=True, slots=True)
class Shown:
    """One event as the window shows it.

    `kind` picks its mark and colour; a `nested` event belongs to the step above it (a result, an
    answer); `note` is said after the words, quietly (how a request came in, how long a reply
    took); a `detail` is shown only when the owner asks for every detail.
    """

    time: str
    kind: str
    text: str
    nested: bool = False
    note: str = ""

    @property
    def detail(self) -> bool:
        """Whether the event is shown only with every detail on."""
        return self.kind == "detail"

    @property
    def level(self) -> str:
        """The least verbosity that shows it: "replies" (always), "steps" or "everything"."""
        if self.kind == "detail":
            return "everything"
        if self.kind in {"step", "result", "ask"} or (self.kind == "warn" and self.nested):
            return "steps"
        return "replies"

    @property
    def starts_turn(self) -> bool:
        """Whether the event opens a request: someone asked Jarvis something."""
        return self.kind in {"you", "pc"}


type _Line = tuple[str, str, bool, str]  # kind, text, nested, note


def _plain(value: object) -> str:
    """Return outside text as one line of printable characters, cut to a readable length."""
    text = " ".join("".join(c if c.isprintable() else " " for c in str(value)).split())
    return text if len(text) <= MAX_SHOWN_CHARS else text[: MAX_SHOWN_CHARS - 1] + "…"


def _value(value: object) -> str:
    """Return a setting's value as the settings show it: on and off for a yes or no."""
    if isinstance(value, bool):
        return "on" if value else "off"
    return _plain(value)


# A tool's class as `jarvisctl tools` and the chat's /config name it.
_TOOL_LABELS = {"safe": "on", "deny": "off"}


def _tool_label(value: object) -> str:
    return _TOOL_LABELS.get(str(value), _plain(value))


def full_text(value: object) -> str:
    """Return outside text whole, as printable characters and line breaks only."""
    lines = str(value).replace("\r\n", "\n").replace("\t", "    ").split("\n")
    kept = ["".join(c if c.isprintable() else " " for c in line).rstrip() for line in lines]
    return "\n".join(kept).strip("\n")


NOON = 12


def clock_time(moment: datetime, *, twelve_hour: bool) -> str:
    """Return a time of day as the chat shows it: "09:37", or "9:37 AM" on a twelve-hour clock."""
    if not twelve_hour:
        return f"{moment:%H:%M}"
    return f"{moment.hour % 12 or 12}:{moment.minute:02d} {'AM' if moment.hour < NOON else 'PM'}"


def when_said(
    moment: datetime,
    now: datetime | None = None,
    zone: tzinfo | None = None,
    *,
    twelve_hour: bool = True,
) -> str:
    """Return when something was said, as the web page dates a message, in local time.

    "4:16 PM" today and "Yesterday 9:56 PM", then "Nov 28, 9:56 PM" this year and
    "Nov 28, 2025, 9:56 PM" before it, the time as `clock_time` writes it. `zone` is the time
    zone (this PC's by default).
    """
    local = moment.astimezone(zone)
    # Now in the zone itself, not at the message's offset: a clock change between them moves it.
    today = (now or datetime.now(UTC)).astimezone(zone).date()
    clock = clock_time(local, twelve_hour=twelve_hour)
    days = (today - local.date()).days
    if days == 0:
        return clock
    if days == 1:
        return f"Yesterday {clock}"
    day = f"{local:%b} {local.day}"
    return f"{day}, {clock}" if local.year == today.year else f"{day}, {local.year}, {clock}"


def _local_time(stamp: object, *, twelve_hour: bool) -> str:
    try:
        return when_said(datetime.fromisoformat(str(stamp)), twelve_hour=twelve_hour)
    except ValueError:
        return ""


def _job_kind(entry: dict[str, object]) -> str:
    return "scheduled request" if entry.get("action") == "do" else "reminder"


def _late(entry: dict[str, object]) -> str:
    late = entry.get("late_s")
    minutes = round(late / 60) if isinstance(late, int | float) else 0
    hours, rest = divmod(minutes, 60)
    return f"{hours} h {rest} min" if hours else f"{minutes} min"


def _action(op: object) -> str:
    words = _plain(str(op).removeprefix("spotify_").replace("_", " "))
    return words[:1].upper() + words[1:]


def _request(entry: dict[str, object]) -> _Line:
    words = full_text(entry.get("text", ""))
    if entry.get("source") == "note":  # Jarvis's own note began it: not something the owner said
        return "note", words.removeprefix(NOTED).strip(), False, ""
    if entry.get("origin") == "pc_audio":
        return "pc", words, False, "PC audio"
    if entry.get("via") in {"chat", "ask"}:
        return "you", words, False, ""  # typed is the way it comes: only the others are said
    return "you", words, False, "by voice"


MAX_ARGUMENT_CHARS: int = contract.ACP["limits"]["target_characters"]
_STEPS: Final[dict[str, str]] = contract.ACP["steps"]
_PROGRESS: Final[dict[str, str]] = contract.ACP["progress"]


# Argument names that say what a call works on; the first one a call has is its target.
_TARGET_KEYS: Final[list[str]] = contract.ACP["targets"]


def call_target(value: object) -> str:
    """Return what a call works on: a path, address or query, else its first words, else ""."""
    if not isinstance(value, dict):
        return ""
    args = cast("dict[object, object]", value)
    named = [args.get(key) for key in _TARGET_KEYS]
    for item in [*named, *args.values()]:
        if isinstance(item, str) and item.strip():
            words = _plain(item)
            if len(words) > MAX_ARGUMENT_CHARS:
                words = words[: MAX_ARGUMENT_CHARS - 1] + "…"
            return words
    return ""


def _arguments(value: object) -> str:
    """Return the gist of a call's arguments: what it works on, as `"words"`."""
    target = call_target(value)
    return f'"{target}"' if target else ""


def _tool_call(entry: dict[str, object]) -> _Line:
    action = _action(entry.get("op", ""))
    gist = _arguments(entry.get("args"))
    if entry.get("verdict") == "deny":
        why = _plain(entry.get("reason", ""))
        return "warn", _STEPS["refused"].format(action=action, why=why), False, ""
    return "step", action, False, gist


def _tool_result(entry: dict[str, object]) -> _Line:
    if "text" not in entry and "text_sha256" in entry:  # kept only as a digest (`audit_text`)
        words = _STEPS["not_kept"].format(op=entry.get("op", "a tool"))
    else:
        words = _plain(entry.get("text", ""))
    if entry.get("ok"):
        return ("result", words, True, "")
    if entry.get("acted"):  # it ran, but did not end cleanly
        return ("warn", _STEPS["unclean"].format(words=words), True, "")
    return ("warn", _STEPS["undone"].format(words=words), True, "")


def _seconds(entry: dict[str, object]) -> str:
    value = entry.get("seconds")
    return f"{value} s" if isinstance(value, int | float) else "?"


def _reply(entry: dict[str, object]) -> _Line:
    return "jarvis", full_text(entry.get("text", "")), False, _seconds(entry)


def _simple(entry: dict[str, object]) -> _Line | None:
    op = _action(entry.get("op", ""))
    error, reason = _plain(entry.get("error", "")), _plain(entry.get("reason", ""))
    lines: dict[str, _Line] = {
        "shortcut": ("step", op, False, "without the model"),
        "tool_failed": ("warn", _STEPS["failed"].format(action=op, why=error), True, ""),
        "tool_uncertain": ("warn", _STEPS["uncertain"].format(action=op), True, ""),
        "tool_rejected": ("warn", _STEPS["rejected"].format(action=op, why=reason), False, ""),
        "tool_denied": ("warn", _STEPS["refused"].format(action=op, why=reason), False, ""),
        "tool_repeated": ("detail", f"{op} already done in this request", True, ""),
        "tool_budget": ("warn", "too many actions in one request", True, ""),
        "tool_duplicates_dropped": ("detail", "dropped copies of the same call", True, ""),
        "model_call": ("detail", f"model answered in {_seconds(entry)}", True, ""),
        "model_error": ("error", f"the model failed: {_plain(entry.get('error', ''))}", False, ""),
        "claimed_without_action": ("detail", "the model claimed an action; asked again", True, ""),
        "claim_replaced": ("warn", "the model claimed an action that was not done", True, ""),
        "reply_trimmed": ("detail", "dropped a stock opener or offer from the reply", True, ""),
        "reply_unlooked": ("detail", "the reply had nothing behind it; asked again", True, ""),
        "quiet_overruled": ("detail", "stay_quiet not run beside a failed action", True, ""),
        "memory_summarized": (
            "note",
            f"Compacted the conversation: {entry.get('turns', '?')} earlier turns summarized",
            False,
            "",
        ),
        "memory_trimmed": (
            "note",
            f"Forgot the {entry.get('turns', '?')} oldest turns to make room",
            False,
            "",
        ),
        "request_too_long": (
            "note",
            "The request was too long to read even without the conversation; nothing forgotten",
            False,
            "",
        ),
        "memory_expired": ("note", "Started a new conversation after a long pause", False, ""),
        "outside_expired": (
            "note",
            "After a long pause, forgot what came from pages and files; kept your own words",
            False,
            "",
        ),
        "memory_cleared": ("detail", "the conversation was cleared", True, ""),
        "conversation_read": (
            "detail",
            f"read the conversation the other channel changed ({entry.get('turns', '?')} turns)",
            True,
            "",
        ),
        "conversation_merged": (
            "detail",
            f"added {entry.get('turns', '?')} turns after the other channel's newer talk",
            True,
            "",
        ),
        "lookups_capped": (
            "detail",
            f"looked up {entry.get('lookups', '?')} things; answered from what was found",
            True,
            "",
        ),
        "reply_limit": ("detail", "the reply reached its length limit", True, ""),
        "reply_repeated": ("warn", "the reply kept repeating one sentence; cut it there", True, ""),
        "result_cleared": ("detail", "cleared an earlier result to make room", True, ""),
        "thinking_raised": (
            "detail",
            f"thinking harder: {entry.get('effort', '?')} effort for the rest of the request",
            True,
            "",
        ),
        "spoken_before_tool_call": ("detail", "spoke before a tool call", True, ""),
        "narrated": (
            "detail",
            f"said while working: {_plain(entry.get('text', ''))}"
            if entry.get("said")
            else "a line about the work was not said",
            True,
            "",
        ),
        "narration_dropped": (
            "detail",
            f"a line about the work was left out: {_plain(entry.get('reason', ''))}",
            True,
            "",
        ),
        "research_deepened": (
            "detail",
            f"a thorough look: up to {entry.get('lookups')} look-ups"
            if entry.get("lookups")
            else "a thorough look: look-ups without a cap",
            True,
            "",
        ),
        "control": _control_line(entry),
        "wake_ignored": (
            "note",
            "Dropped a request: you started dictating"
            if entry.get("reason") == "dictation started mid-request"
            else "Ignored the wake word: you were dictating",
            False,
            "",
        ),
        "schedule_due": (
            "note",
            f"{_job_kind(entry).capitalize()} {_plain(entry.get('id', '?'))} came due",
            False,
            "",
        ),
        "schedule_missed": (
            "warn",
            f"Missed {_job_kind(entry)} {_plain(entry.get('id', '?'))}: {_late(entry)} late",
            False,
            "",
        ),
        "control_refused": ("warn", "refused a control command from another user", False, ""),
        "service_started": ("note", "The voice service started", False, ""),
        "setting_changed": (
            "note",
            (
                f"Setting {_plain(entry.get('setting', '?'))}: "
                f"{_value(entry.get('was'))} → {_value(entry.get('to'))}"
            ),
            False,
            "",
        ),
        "tool_class_changed": (
            "note",
            (
                f"Tool {_plain(entry.get('op', '?'))}: "
                f"{_tool_label(entry.get('was'))} → {_tool_label(entry.get('to'))}"
            ),
            False,
            "",
        ),
    }
    return lines.get(str(entry.get("event")))


_CONTROL_LINES = {
    "pause": "Paused: the microphone is let go (jarvisctl pause)",
    "resume": "Listening again (jarvisctl resume)",
    "hush": "Hushed (jarvisctl hush)",
}


def _control_line(entry: dict[str, object]) -> _Line:
    """Return the line for a `control` event: a command the service carried out."""
    command = str(entry.get("command"))
    return "note", _CONTROL_LINES.get(command, f"jarvis {_plain(command)}"), False, ""


_EVENTS = {
    "request": _request,
    "tool_call": _tool_call,
    "tool_result": _tool_result,
    "reply": _reply,
}


# Shown on the working line as they happen, never as rows: each move of the voice's loop.
ON_THE_WORKING_LINE = frozenset({"voice_state"})
# Counted in the audit log only, as numbers: a try at the wake word that fell short.
NOT_SHOWN = frozenset({"wake_near_miss", "saying"})  # "saying": the chat types it out itself


def describe(entry: dict[str, object], *, twelve_hour: bool = True) -> Shown | None:
    """Return how the window shows one audit event, or None for an entry with no event name.

    Its time is written on a twelve-hour clock, or a 24-hour one when `twelve_hour` is off.
    """
    event = entry.get("event")
    if not isinstance(event, str) or not event or event in ON_THE_WORKING_LINE | NOT_SHOWN:
        return None
    render = _EVENTS.get(event)
    line = (render(entry) if render else _simple(entry)) or ("detail", _plain(event), True, "")
    kind, text, nested, note = line
    return Shown(
        _local_time(entry.get("ts"), twelve_hour=twelve_hour), kind, text, nested=nested, note=note
    )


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
        _PROGRESS["thinking"]
        if doing == "thinking"
        else _PROGRESS["reply"]
        if doing in {"reply", "no_action"}
        else _PROGRESS["call"].format(what=_plain(doing.replace("_", " ")))
    )
    count = f"{tokens / THOUSAND:.1f}k" if tokens >= THOUSAND else str(tokens)
    return Doing(what, count, _PROGRESS["speed"].format(rate=f"{rate:.0f}") if rate > 0 else "")


def progress_label(doing: str, tokens: int, rate: float) -> str:
    """Return the same as one line of words, for a front end that shows only text."""
    parts = progress_parts(doing, tokens, rate)
    line = _PROGRESS["fast" if parts.rate else "line"]
    return line.format(what=parts.verb, tokens=parts.tokens, speed=parts.rate)


MAX_LAST_CHARS = 60  # the most of the last action's sentence the working line shows


def working_line(step: int, last: str) -> tuple[str, str]:
    """Return the working line's second row in parts: which step the request is on, its last action.

    `step` is the number of the model call (0 when not known) and `last` the sentence the last
    action done gave ("Created game.js."), "" before any. Each part is "" when not known. They
    come from outside the window's own text (a file name), so `last` is shown as plain
    characters, cut short.
    """
    words = " ".join("".join(c if c.isprintable() else " " for c in last).split()).rstrip(".")
    if len(words) > MAX_LAST_CHARS:
        words = words[: MAX_LAST_CHARS - 1] + "…"
    return (f"step {step}" if step else "", words)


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
