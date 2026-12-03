"""The rows of the chat's `/config`: the chat's own settings and the headings of Jarvis's."""

from dataclasses import dataclass

from jarvis.chat.commands import EFFORT_LEVELS, FORMATS, VERBOSITY


@dataclass(frozen=True, slots=True)
class _Setting:
    key: str
    label: str
    values: tuple[object, ...]
    live: bool  # takes effect now, not the next time the chat opens
    about: str
    unit: str = ""  # "seconds": shown as 30 s, 10 min
    zero: str = ""  # what 0 is called, where 0 means something


SHARED_ROW = "jarvis:"  # the start of a row's id for one of Jarvis's own settings
SETTINGS = (
    _Setting(
        "verbosity",
        "Verbosity",
        VERBOSITY,
        live=True,
        about="How much of the work the transcript shows: replies, each step, or everything. "
        "Also ctrl+o.",
    ),
    _Setting(
        "toolbar",
        "Toolbar",
        (True, False),
        live=True,
        about="The line under the input with the PC's load and how full the model's context is.",
    ),
    _Setting(
        "while_working",
        "Enter while working",
        ("steer", "queue"),
        live=True,
        about="steer: words typed while a request runs join it. queue: they run as the next one.",
    ),
    _Setting(
        "response_format",
        "Replies",
        FORMATS,
        live=True,
        about="How replies are written: brief, as much as the request needs, or explained in "
        "full. Also /format.",
    ),
    _Setting(
        "thinking",
        "Thinking effort",
        EFFORT_LEVELS,
        live=True,
        about="How hard the model thinks before it answers; it may raise this itself for a hard "
        "request. Also /effort.",
    ),
    _Setting(
        "ask_timeout_s",
        "Question timeout",
        (60, 300, 900, 1800, 0),
        live=True,
        about="How long a question waits for your answer before Jarvis goes on with its own pick.",
        unit="seconds",
        zero="never",
    ),
    _Setting(
        "reply_text",
        "Reply text",
        ("animated", "instant"),
        live=True,
        about="animated: a reply types out smoothly as the model writes it. instant: each piece "
        "shows whole as it arrives.",
    ),
    _Setting(
        "reply_tokens",
        "Longest reply (tokens)",
        (1024, 2048, 4096),
        live=False,
        about="The most the model writes in one answer. A longer file is written in parts.",
    ),
    _Setting(
        "max_steps",
        "Model calls per request",
        (15, 30, 60),
        live=False,
        about="How many steps one request may take before it stops and says so.",
    ),
    _Setting(
        "memory_detail",
        "Earlier requests keep",
        ("full", "condensed"),
        live=False,
        about="full: tool calls and results too, so a follow-up need not look again. "
        "condensed: only each request, reply, what was done and looked up.",
    ),
    _Setting(
        "resume",
        "Resume the last conversation",
        (True, False),
        live=False,
        about="Open the chat on the conversation it had last time.",
    ),
    _Setting(
        "browser",
        "Headless browser",
        (True, False),
        live=False,
        about="Read pages that need a real browser, and show you a picture of one; every click "
        "or typing there asks you first. Needs agent-browser.",
    ),
)
SECTIONS = (
    "Chat",
    "Mode",
    "Voice",
    "Listening",
    "Persona",
)  # the shared settings' headings, in order
