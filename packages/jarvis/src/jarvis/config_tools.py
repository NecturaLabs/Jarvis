"""`[tools]` configuration: which tools the host's Rust program runs (ADR 0072)."""

from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict

from jarvis.config_webchat import whole_path


class ToolsConfig(BaseModel):
    """The program `jarvis-tools` works out spoken requests, runs their tools and says what may run.

    `spotify` is who looks up the names of the user's artists for speech to text: the program, with
    Python where there is none, or Python alone. Empty `program`: the one built in the checkout's
    `host-rs/`.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    spotify: Literal["python", "rust"] = "rust"
    program: Annotated[str, AfterValidator(whole_path)] = ""

    @classmethod
    def without_program(cls) -> ToolsConfig:
        """Return the settings of a place that does not hold the program: Python does it all."""
        return cls(spotify="python")
