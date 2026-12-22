"""`[webchat]` configuration: which server holds Jarvis Web's address (ADR 0070)."""

from pathlib import Path
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict


def _whole_path(value: str) -> str:
    cleaned = value.strip()
    try:
        whole = "\0" not in cleaned and Path(cleaned).expanduser().is_absolute()
    except RuntimeError:  # `~` and the name of no user
        whole = False
    if cleaned and not whole:
        msg = "webchat.program must be a whole path"  # it is started from another folder
        raise ValueError(msg)
    return cleaned


class WebchatConfig(BaseModel):
    """With `rust` the program `jarvis-web` holds the address, before the Python server.

    Empty `program`: the one built in the checkout's `host-rs/`.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    server: Literal["python", "rust"] = "python"
    program: Annotated[str, AfterValidator(_whole_path)] = ""
