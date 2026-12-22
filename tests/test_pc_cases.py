"""What Python judges of commands, from the cases the Rust program is held to as well
(`contracts/cases/serious.json`, `host-rs/tools-pc/tests/cases.rs`)."""

import json
from pathlib import Path
from typing import Final

from jarvis_host.pc.serious import serious_command

FOLDER: Final = Path(__file__).parent.parent / "contracts" / "cases"
COMMANDS: Final[dict[str, str]] = json.loads((FOLDER / "serious.json").read_text("utf-8"))[
    "commands"
]


def test_commands_are_judged_as_the_cases_say() -> None:
    assert {command: serious_command(command) for command in COMMANDS} == COMMANDS
