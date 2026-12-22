"""The words `jarvisctl`'s arguments take, apart from what acts on them.

The parser reads them here, so `jarvisctl --help` loads none of it.
"""

from typing import Literal

type Mode = Literal["normal", "coding"]
MODES: tuple[Mode, ...] = ("normal", "coding")  # `jarvisctl model <mode>` (`jarvis_host.modes`)
TOOL_SWITCHES = ("on", "off")  # `jarvisctl tools <name> <word>` (`jarvis_host.toolswitch`)
TRAIT_SEPARATOR = ";"  # between the traits of `jarvisctl setup --traits`
WAKE_SUFFIX = ".onnx"  # a wake word model's file, which `jarvisctl wake --words` may leave off
