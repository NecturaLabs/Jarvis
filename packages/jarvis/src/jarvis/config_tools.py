"""`[tools]` configuration: which tools the host's Rust program runs (ADR 0072)."""

from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict

from jarvis.config_webchat import whole_path


class ToolsConfig(BaseModel):
    """With `rust` the program `jarvis-tools` makes a group's requests, and Python without it.

    `web` is web search, pages, Reddit, the weather and the time elsewhere, `web_answers` with it
    what of the results and pages is told and what a chat remembers of them, `spotify` every Spotify
    operation, `media` downloading and watching videos, `pc` the user's files, `desktop` the open
    windows and installed programs, `memory` what Jarvis keeps about the user (memories, notes, how
    it talks, their details) and the search of earlier sessions,
    `commands` shell commands, `processes` running programs, `artifacts` what Jarvis saves under
    `artifacts/`, `calculate` sums, `schedule` reminders and scheduled requests, `guides` the
    guides the model reads, `about` what Jarvis says of itself and its own settings files, and
    `documents` making and changing PDF, Word and Excel files in
    Jarvis Web. With `gate` on `compare` Python decides whether a call may run and the program is
    asked too. Empty `program`: the one built in the checkout's `host-rs/`.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    web: Literal["python", "rust"] = "rust"
    web_answers: Literal["python", "rust"] = "python"
    spotify: Literal["python", "rust"] = "rust"
    media: Literal["python", "rust"] = "rust"
    pc: Literal["python", "rust"] = "python"
    desktop: Literal["python", "rust"] = "python"
    memory: Literal["python", "rust"] = "python"
    commands: Literal["python", "rust"] = "python"
    processes: Literal["python", "rust"] = "python"
    artifacts: Literal["python", "rust"] = "python"
    documents: Literal["python", "rust"] = "python"
    calculate: Literal["python", "rust"] = "python"
    schedule: Literal["python", "rust"] = "python"
    gate: Literal["python", "compare"] = "python"
    guides: Literal["python", "rust"] = "python"
    about: Literal["python", "rust"] = "python"
    program: Annotated[str, AfterValidator(whole_path)] = ""

    @classmethod
    def without_program(cls) -> ToolsConfig:
        """Return the settings of a place that does not hold the program: Python does it all."""
        return cls(
            web="python",
            web_answers="python",
            spotify="python",
            media="python",
            pc="python",
            desktop="python",
            memory="python",
            commands="python",
            processes="python",
            artifacts="python",
            documents="python",
            calculate="python",
            schedule="python",
            gate="python",
            guides="python",
            about="python",
        )
