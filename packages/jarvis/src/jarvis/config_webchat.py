"""`[webchat]` configuration: which server holds Jarvis Web's address (ADR 0070)."""

from pathlib import Path
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict


def whole_path(value: str) -> str:
    """Return the path of a program to start, which is started from another folder.

    Raises:
        ValueError: it is not a whole path.
    """
    cleaned = value.strip()
    try:
        whole = "\0" not in cleaned and Path(cleaned).expanduser().is_absolute()
    except RuntimeError:  # `~` and the name of no user
        whole = False
    if cleaned and not whole:
        msg = "a program must be named by its whole path"
        raise ValueError(msg)
    return cleaned


class WebchatConfig(BaseModel):
    """With `rust` the program `jarvis-web` holds the address, before the Python server.

    Empty `program`: the one built in the checkout's `host-rs/`.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    server: Literal["python", "rust"] = "python"
    program: Annotated[str, AfterValidator(whole_path)] = ""
