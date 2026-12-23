"""`set_owner_details`: who the owner is (name, pronouns, birthday, a line), kept as settings.

The details are the `[owner]` section of the owner's own config file, which lives in their config
folder and never in the repository: the shipped defaults are empty. The owner sets them there, or
says them in any words and Jarvis saves them with `set_owner_details`, through `config.save`, which
changes only that section and keeps the rest of the file, comments included. The details that are
set are read into every request's instructions, by voice and in the chat, so they hold across
conversations and restarts.

Only the owner's own request may change them: a request heard in PC audio, even under the owner's
authority, or a scheduled one may not. With outside text in the request or the conversation it
remembers, a call is serious (ADR 0033), as `remember`'s is: it is refused for a request PC audio
played over. Nothing asks first (ADR 0041).
"""

import logging
from typing import TYPE_CHECKING, Any, Final

from pydantic import ValidationError

from jarvis import config, contract, paths
from jarvis.config import MAX_ABOUT, MAX_BIRTHDAY, MAX_OWNER_NAME, MAX_PRONOUNS, OwnerConfig
from jarvis.operations import (
    Operation,
    OperationError,
    OperationRefusedError,
    Result,
    current_request,
)
from jarvis.wording import owner_only

if TYPE_CHECKING:
    from pathlib import Path

NAME = "set_owner_details"
FIELDS = {
    "name": MAX_OWNER_NAME,
    "pronouns": MAX_PRONOUNS,
    "birthday": MAX_BIRTHDAY,
    "about": MAX_ABOUT,
}
_SAID: Final[dict[str, str]] = contract.MEMORY_TOOLS["details"]["said"]
SERIOUS = "outside text came into this request or the conversation it remembers"
log = logging.getLogger(__name__)


def owner_note(owner: OwnerConfig, *, person: str = "owner") -> str:
    """Return the system prompt's note giving the details that are set, or "" for none."""
    given = [(field, getattr(owner, field)) for field in FIELDS]
    listed = "; ".join(f"{field}: {value}" for field, value in given if value)
    if not listed:
        return ""
    return (
        f"\n\nThe {person}'s details, as they set them (set_owner_details changes them): {listed}."
    )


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
        self, path: Path | None = None, *, person: str = "owner", web: bool = False
    ) -> None:
        """Read and write the `[owner]` section of the config file at `path` (the owner's)."""
        super().__init__()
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
        request = current_request()
        if request is None or not request.owner_asked or request.scheduled:
            raise OperationRefusedError(owner_only(f"change the {self._person}'s details"))
        return self._change(args)

    def _change(self, args: dict[str, Any]) -> Result:
        """Make a change that the user's own request asks for, and say what it saved.

        Raises:
            OperationError: the file cannot be used, was busy or could not be saved.
        """
        given = {field: str(args[field]) for field in FIELDS if field in args}
        if not given:
            return Result(_SAID["nothing"], ok=False)
        try:
            base = config.load(self._path)
            owner = OwnerConfig.model_validate({**base.owner.model_dump(), **given})
        except (config.ConfigError, OSError, UnicodeDecodeError) as exc:
            raise OperationError(_SAID["not_valid_web" if self._web else "not_valid"]) from exc
        except ValidationError:
            return Result(_SAID["not_one_line"], ok=False)
        try:
            config.save(base.model_copy(update={"owner": owner}), self._path, base=base)
        # A `LookupError` is the TOML library's, for keys written as `owner.name = …`.
        except (OSError, TimeoutError, config.ConfigError, LookupError) as exc:
            raise OperationError(_SAID["not_saved"].format(person=self._person)) from exc
        self._seen = None  # read the saved file at the next request
        now = {field: getattr(owner, field) for field in given}
        done = "; ".join(
            _SAID["set" if value else "cleared"].format(field=field, value=value)
            for field, value in now.items()
        )
        return Result(_SAID["done"].format(person=self._person, done=done))

    def operation(self) -> Operation:
        """Return `set_owner_details`."""
        properties: dict[str, Any] = {
            field: {"type": "string", "maxLength": limit} for field, limit in FIELDS.items()
        }
        return Operation(
            "set_owner_details",  # NAME, written out for the product-rule scan
            f"Save the {self._person}'s name, pronouns, birthday or a line about them, when they "
            'tell you or ask. Give only what changes; "" clears one.',
            {"type": "object", "properties": properties, "additionalProperties": False},
            self._run,
            # The details stay in the system prompt: outside text in the request or the remembered
            # conversation makes a call serious (refused for a request PC audio played over).
            side_effect=True,
            serious=_serious,
            spoken_summary=_summary,
            contained=True,
        )
