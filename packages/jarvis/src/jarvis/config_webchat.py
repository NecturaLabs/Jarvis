"""`[webchat]` configuration: which programs serve Jarvis Web and answer it (ADR 0070, 0073)."""

from pathlib import Path
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field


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
    """With `server = "rust"` the program `jarvis-web` holds the address, before the Python server.

    Empty `program`: the one built in the checkout's `host-rs/`.

    `engine` is what answers a request: the Python worker or the Rust engine. The accounts in
    `engine_accounts` (a Google email or Discord ID, as for a tier) get the other one. Empty
    `engine_program`: the one built in the checkout's `cli-rs/`.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    server: Literal["python", "rust"] = "rust"
    program: Annotated[str, AfterValidator(whole_path)] = ""
    engine: Literal["python", "rust"] = "python"
    engine_accounts: list[str] = Field(default_factory=list)
    engine_program: Annotated[str, AfterValidator(whole_path)] = ""
