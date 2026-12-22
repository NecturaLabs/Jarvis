"""`[webchat]` configuration: which server holds Jarvis Web's address (ADR 0070)."""

from typing import Literal

from pydantic import BaseModel, ConfigDict


class WebchatConfig(BaseModel):
    """With `rust` the program `jarvis-web` holds the address, before the Python server.

    Empty `program`: the one built in the checkout's `host-rs/`.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    server: Literal["python", "rust"] = "python"
    program: str = ""
