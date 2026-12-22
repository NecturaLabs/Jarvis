"""`[tools]` configuration: which tools the host's Rust program runs (ADR 0072)."""

from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict

from jarvis.config_webchat import whole_path


class ToolsConfig(BaseModel):
    """With `rust` the program `jarvis-tools` makes a group's requests, and Python where it can't.

    `web` is web search, pages, Reddit, the weather and the time elsewhere, and `spotify` every
    Spotify operation. Empty `program`: the one built in the checkout's `host-rs/`.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    web: Literal["python", "rust"] = "python"
    spotify: Literal["python", "rust"] = "python"
    program: Annotated[str, AfterValidator(whole_path)] = ""
