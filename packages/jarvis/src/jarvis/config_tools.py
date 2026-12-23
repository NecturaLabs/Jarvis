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
    guides the model reads, `about` what Jarvis says of itself and its own settings files,
    `switching` the changes of mode and profile the model makes, and
    `documents` making and changing PDF, Word and Excel files in
    Jarvis Web. With `gate` on `compare` Python decides whether a call may run and the program is
    asked too; on `rust` the program decides, and a call it gives no answer about is refused.
    Empty `program`: the one built in the checkout's `host-rs/`.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    web: Literal["python", "rust"] = "rust"
    web_answers: Literal["python", "rust"] = "python"
    spotify: Literal["python", "rust"] = "rust"
    media: Literal["python", "rust"] = "rust"
    pc: Literal["python", "rust"] = "rust"
    desktop: Literal["python", "rust"] = "rust"
    memory: Literal["python", "rust"] = "rust"
    commands: Literal["python", "rust"] = "rust"
    processes: Literal["python", "rust"] = "rust"
    artifacts: Literal["python", "rust"] = "rust"
    documents: Literal["python", "rust"] = "rust"
    calculate: Literal["python", "rust"] = "rust"
    schedule: Literal["python", "rust"] = "rust"
    gate: Literal["python", "compare", "rust"] = "python"
    guides: Literal["python", "rust"] = "rust"
    switching: Literal["python", "rust"] = "python"
    about: Literal["python", "rust"] = "rust"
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
            switching="python",
            about="python",
        )
