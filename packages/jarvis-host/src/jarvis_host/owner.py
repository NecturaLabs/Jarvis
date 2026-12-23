"""`set_owner_details`: who the owner is (name, pronouns, birthday, a line), kept as settings.

The details are the `[owner]` section of the owner's own config file, which lives in their config
folder and never in the repository: the shipped defaults are empty. The owner sets them there, or
says them in any words and Jarvis saves them with `set_owner_details`. The Rust program
`jarvis-tools` makes the change (ADR 0084): it changes only that section and keeps the rest of the
file, comments included. The details that are set are read into every request's instructions, by
voice and in the chat, so they hold across conversations and restarts.

Only the owner's own request may change them: a request heard in PC audio, even under the owner's
authority, or a scheduled one may not. With outside text in the request or the conversation it
remembers, a call is serious (ADR 0033), as `remember`'s is: it is refused for a request PC audio
played over. Nothing asks first (ADR 0041).
"""

import logging
from typing import TYPE_CHECKING, Any, Final

from jarvis import config, contract, paths
from jarvis.config import MAX_ABOUT, MAX_BIRTHDAY, MAX_OWNER_NAME, MAX_PRONOUNS, OwnerConfig
from jarvis.longterm.ops import uncertain
from jarvis.operations import (
    Operation,
    OperationError,
    Result,
    current_request,
)
from jarvis_host.rustmemory import ENDED, ask, program_of

if TYPE_CHECKING:
    from pathlib import Path

    from jarvis.config import ToolsConfig
    from jarvis_host.toolprogram import ToolProgram

NAME = "set_owner_details"
FIELDS = {
    "name": MAX_OWNER_NAME,
    "pronouns": MAX_PRONOUNS,
    "birthday": MAX_BIRTHDAY,
    "about": MAX_ABOUT,
}
_SAID: Final[dict[str, str]] = contract.MEMORY_TOOLS["details"]["said"]
SERIOUS: Final[str] = contract.MEMORY_TOOLS["serious"]
log = logging.getLogger(__name__)


def owner_note(owner: OwnerConfig, *, person: str = "owner") -> str:
    """Return the system prompt's note giving the details that are set, or "" for none."""
    given = [(field, getattr(owner, field)) for field in FIELDS]
    listed = "; ".join(f"{field}: {value}" for field, value in given if value)
    if not listed:
        return ""
    return contract.PROMPT["notes"]["details"].format(person=person, listed=listed)


def _serious(_args: dict[str, Any]) -> str:
    """Return why a change may not be made unasked: outside text could have written it."""
    request = current_request()
    return SERIOUS if request is None or request.outside else ""


def _summary(args: dict[str, Any]) -> str:
    """Return the confirmation's words: each detail and what it becomes."""
    changes = [
        f'{field} to "{" ".join(str(args[field]).split())}"' if args[field] else f"clear {field}"
        for field in FIELDS
        if field in args
    ]
    return "set your " + ", ".join(changes) if changes else "change no detail"


class OwnerDetails:
    """The owner's details in the config file (`details` reads them, `operation` changes them)."""

    def __init__(
        self,
        path: Path | None = None,
        *,
        program: ToolProgram | None = None,
        person: str = "owner",
        web: bool = False,
    ) -> None:
        """Read the `[owner]` section of the config file at `path` (the owner's).

        `program` changes it for the tool.
        """
        super().__init__()
        self._program = program
        self._path = path or paths.config_file()
        self._person = person
        self._web = web
        # What the file said when last read, by its change time and size, so a request reads
        # the file again only after it changed (the chat and the voice each keep one of these).
        self._seen: tuple[int, int] | None = None
        self._owner = OwnerConfig()

    def details(self) -> OwnerConfig:
        """Return the details the config file holds now; the last good ones when it is not valid."""
        try:
            stat = self._path.stat()
        except FileNotFoundError:
            self._seen, self._owner = None, OwnerConfig()
            return self._owner
        except OSError:
            return self._owner
        seen = (stat.st_mtime_ns, stat.st_size)
        if seen != self._seen:
            try:
                self._owner = config.load(self._path).owner
            except (config.ConfigError, OSError, UnicodeDecodeError) as exc:
                log.warning("the owner's details could not be read: %s", exc)
            else:
                self._seen = seen
        return self._owner

    def note(self) -> str:
        """Return the system prompt's note for the details set now (`owner_note`)."""
        return owner_note(self.details(), person=self._person)

    def _run(self, args: dict[str, Any]) -> Result:
        """Have the program make the change, which it does for the user's own request alone.

        Raises:
            OperationError: it did not take the call, so nothing was changed.
        """
        whose = "user" if self._web else self._person
        try:
            done = (
                None
                if self._program is None
                else ask(
                    self._program, NAME, args, self._path, person=whose, stopped=ENDED["details"]
                )
            )
        finally:
            self._seen = None  # read the file at the next request, whatever became of this
        if done is None:
            raise OperationError(_SAID["not_saved"].format(person=self._person))
        if not done:
            return uncertain("details", person=self._person)
        return Result(done["text"], ok=done["ok"])

    def operation(self) -> Operation:
        """Return `set_owner_details`."""
        return Operation.of(
            "set_owner_details",
            self._run,
            {"person": self._person},
            # They stay in the system prompt: outside text in the request or the remembered
            # conversation makes a call serious (refused for a request PC audio played over).
            serious=_serious,
            spoken_summary=_summary,
        )


def owner_details(tools: ToolsConfig, *, person: str = "owner", web: bool = False) -> OwnerDetails:
    """Return the details in the user's settings file, with the program that changes them."""
    return OwnerDetails(program=program_of(tools), person=person, web=web)
