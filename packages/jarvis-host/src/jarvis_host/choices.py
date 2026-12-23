"""The words `jarvisctl`'s arguments take, apart from what acts on them.

The parser reads them here, so `jarvisctl --help` loads none of it.
"""

from typing import Final, Literal

from jarvis import contract

type Mode = Literal["normal", "coding"]
MODES: tuple[Mode, ...] = ("normal", "coding")  # `jarvisctl model <mode>` (`jarvis_host.modes`)
TOOL_SWITCHES = ("on", "off")  # `jarvisctl tools <name> <word>` (`jarvis_host.toolswitch`)
TRAIT_SEPARATOR = ";"  # between the traits of `jarvisctl setup --traits`
# How a wake word model's file ends, which `jarvisctl wake --words` may leave off.
WAKE_SUFFIX: Final[str] = contract.jarvisctl()["shown"]["wake_suffix"]
