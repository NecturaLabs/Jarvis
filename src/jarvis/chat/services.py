"""What the chat window is given: its agent, the audit tail, and what it reads and sets besides."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterator, Sequence

    from jarvis.agent import ContextUse, Hooks
    from jarvis.announce import Announcement
    from jarvis.askowner import Questions
    from jarvis.chat.archive import ChatArchive
    from jarvis.chat.clipboard import Clip
    from jarvis.chat.history import InputHistory
    from jarvis.chat.project import Project
    from jarvis.config import ChatConfig
    from jarvis.memory import Conversation
    from jarvis.operations import Sound
    from jarvis.pictures import Picture, PictureCache
    from jarvis.sysinfo import Stats, TemperatureUnit
    from jarvis.todos import TodoList
    from jarvis.toolswitch import ToolSetting


class Tail(Protocol):
    """The audit events written since the last read."""

    def read(self) -> list[dict[str, object]]:
        """Return the new events, oldest first."""
        ...

    def close(self) -> None:
        """Let go of the log."""
        ...


class Session(Protocol):
    """What the window needs of its agent."""

    def handle(  # ruff: ignore[too-many-parameters] - a request's words and where they came from
        self,
        text: str,
        hooks: Hooks,
        *,
        pictures: Sequence[Picture] = (),
        pasted: Sequence[str] = (),
        spoken: bool = False,
        noted: str = "",
        typed: str = "",
        steered_by: Collection[str] = (),
    ) -> str:
        """Answer one request, with any pictures the owner attached, and return the reply.

        `spoken` marks words the voice service handed over: the owner's, said aloud. `noted`
        names Jarvis's own note of an answer to a question it put to the owner, or of none
        ("answer", "timed_out", "closed"); `typed` is what the owner typed under Other then, and
        `steered_by` the outside text the question was written after.
        """
        ...

    def forget(self) -> None:
        """Start a new conversation."""
        ...

    def last_rate(self) -> float | None:
        """Return how fast the model wrote in the last request, in tokens per second."""
        ...

    def compact(self, *, everything: bool = False) -> bool:
        """Summarize the older turns now; return whether anything was folded."""
        ...

    def context_use(self) -> ContextUse:
        """Return how full the model's context is."""
        ...

    def set_thinking(self, section: ChatConfig) -> None:
        """Think as `section` says (effort, caps, ceiling) from the next request on."""
        ...

    def set_system(self, prompt: str) -> None:
        """Give the model `prompt` as its instructions from the next request on."""
        ...

    def resume(self, path: Path) -> bool:
        """Continue the conversation saved in `path`; return whether it was read."""
        ...

    @property
    def memory(self) -> Conversation:
        """The remembered conversation."""
        ...


class Announcements(Protocol):
    """The voice service's announcements, as they come."""

    def __iter__(self) -> Iterator[Announcement]:
        """Yield each announcement as it arrives."""
        ...

    def close(self) -> None:
        """Stop reading them."""
        ...


@dataclass(frozen=True, slots=True)
class Services:
    """What the window reads besides the agent; each part is optional."""

    status: Callable[[], str] = lambda: ""  # the voice service and model, for the toolbar
    details: Callable[[], list[tuple[str, str]]] = list  # more for /status: (name, value)
    usage: Callable[[], list[str]] | None = None  # /usage: tester tier, token and transfer bars
    model_report: Callable[[], list[str]] | None = None  # /model: the mode and the models
    # /model <mode>: switches, passing on the line that says a model must load; returns how it went
    # (mode, say, only_if): `only_if` is asked under the mode lock; False leaves everything as it is
    switch_model: Callable[[str, Callable[[str], None], Callable[[], bool]], str] | None = None
    # each mode's model name and purpose, as the /model menu lists them
    model_choices: Callable[[], dict[str, tuple[str, str]]] | None = None
    mode: Callable[[], str] = lambda: ""  # the mode Jarvis is in, for the footer
    # The effort the next request in a mode starts at, with the chat's settings (slow: off-thread)
    effort: Callable[[str, ChatConfig], str] | None = None
    # coding mode's project, CI state and tests, read off the window's thread (`chat.project`)
    project: Callable[[], Project | None] | None = None
    close_project: Callable[[], None] = lambda: None  # ends that reading: the window is closing
    stats: Callable[[], Stats] | None = None  # the PC's load
    temperature_unit: TemperatureUnit = "celsius"  # the toolbar's temperatures (`[weather]`)
    save_settings: Callable[[ChatConfig], None] | None = None
    system_prompt: Callable[[ChatConfig], str] | None = None  # the model's instructions for them
    # Jarvis's own settings the chat may change too (the voice service restarts to take them).
    shared: Callable[[], list[SharedSetting]] | None = None
    set_shared: Callable[[str, object], None] | None = None
    # Restarts the voice service after changes, once; returns a line to show, if any.
    apply: Callable[[], str | None] | None = None
    tools: Callable[[], list[ToolSetting]] | None = None  # every tool and its setting
    next_tool_setting: Callable[[str, int], ToolSetting] | None = None  # moves one, saves it
    history: InputHistory | None = None
    archive: ChatArchive | None = None  # every conversation, for /resume and reading back
    export_dir: Path = field(default_factory=Path.home)
    paste: Callable[[], Clip] | None = None  # reads the clipboard, for Ctrl+V
    pictures: bool = False  # the model can see pictures
    show_voice: bool = False  # show spoken requests and their replies too (`[channels] shared`)
    screenshots: tuple[Path, ...] = ()  # where `/image` looks for the newest screenshot
    home: Path = field(default_factory=Path.home)  # what `~/` means in a pasted path
    shown: PictureCache | None = None  # where the pictures Jarvis shows are kept
    twelve_hour: bool = True  # "done 7:37 PM" under a reply, or "done 19:37"
    # Opens the voice service's announcements (a reminder it says): each is shown as a dim line.
    announcements: Callable[[], Announcements | None] | None = None
    todos: TodoList | None = None  # the conversation's todo list, shown above the input
    questions: Questions | None = None  # the picker for the model's questions (`ask_owner`)
    # Hands a song the chat rendered to the voice service to play, with the count of stops its last
    # answer gave (None before the first); returns the count to send next. Raises OperationError
    # when it is not taken, OperationStoppedError when the owner stopped the singing.
    sing: Callable[[Sound, int | None], int] | None = None
    # How often the voice service stopped the singing, read when a request begins (None: unknown),
    # so a hush while the request's first verse is made refuses that verse too.
    sing_stops: Callable[[], int | None] | None = None


@dataclass(frozen=True, slots=True)
class SharedSetting:
    """One of Jarvis's own settings shown in `/config`: its key, label, choices and value now.

    `section` is the heading it goes under and `about` what it does. A `risky` one says what
    turning it on means; it is asked about before it is turned on and marked while it is on.
    """

    key: str
    label: str
    values: tuple[object, ...]
    value: object
    section: str = "Voice"
    about: str = ""
    risky: str = ""
    unit: str = ""  # "seconds": shown as 30 s, 10 min, 4 h
    zero: str = ""  # what 0, or empty text, is called, where it means something

    @property
    def text(self) -> bool:
        """Whether it is typed in place of picked from a list: it has no values to pick."""
        return not self.values
