"""`[webchat]` configuration: which programs serve Jarvis Web and answer it (ADR 0070, 0073)."""

from pathlib import Path
from typing import Annotated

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
    """`program` is the `jarvis-web` that serves, and `engine_program` the engine that answers.

    Empty: the one built in the checkout's `host-rs/`.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    program: Annotated[str, AfterValidator(whole_path)] = ""
    engine_program: Annotated[str, AfterValidator(whole_path)] = ""
