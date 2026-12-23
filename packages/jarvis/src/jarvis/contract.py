"""The facts Jarvis shares with its terminal client and its web page (ADR 0068).

Each is written once, in the repository's `contracts/`. The client embeds the files it needs when it
is built, the page when it is bundled, and Python reads its JSON files here, once, at import, or on
demand (`settings`).
`jarvis/contracts/` holds a link to each file read here, so a built package carries them.
"""

import functools
import json
from importlib.resources import files
from pathlib import Path
from typing import Any, Final

_LINKS: Final = Path(str(files("jarvis").joinpath("contracts")))
# The folder the links lead to; the web worker's sandbox shows it, too.
FOLDER: Final = (_LINKS / "limits.json").resolve().parent


def _read(name: str) -> dict[str, Any]:
    return json.loads((_LINKS / f"{name}.json").read_text(encoding="utf-8"))


@functools.cache
def settings() -> dict[str, Any]:
    """What every setting of the host may be, read when asked for: few need this large file."""
    return _read("settings")


@functools.cache
def jarvisctl() -> dict[str, Any]:
    """What `jarvisctl` takes on its command line, and its help."""
    return _read("jarvisctl")


@functools.cache
def kept() -> dict[str, Any]:
    """What the host keeps in its state folder, and what of it `jarvisctl forget` deletes."""
    return _read("kept")


# How large and how long things may be, by what they are about.
LIMITS: Final[dict[str, dict[str, Any]]] = _read("limits")
# The values each option may have, in order, by the option's name; most with the label shown.
CHOICES: Final[dict[str, Any]] = _read("choices")
# What is said in the same words on more than one side, by subject; {names} are filled in.
TEXTS: Final[dict[str, dict[str, str]]] = _read("texts")
# How the text of some values must look, whole, as regular expressions both sides can run.
PATTERNS: Final[dict[str, str]] = _read("patterns")
# What is masked wherever text is kept or shown: secrets, and what names how Jarvis is set up.
MASKS: Final[dict[str, Any]] = _read("masks")
# The words and shapes long-term memory goes by, the same in Python and in the terminal client.
MEMORY: Final[dict[str, Any]] = _read("memory")
# What the memory tools say, the same in Python and in Rust.
MEMORY_TOOLS: Final[dict[str, Any]] = _read("memory_tools")
# How the audit log is written, by Python and by the terminal client.
AUDIT: Final[dict[str, Any]] = _read("audit")
# The numbers that name what went wrong, for programs that read them.
ERRORS: Final[dict[str, dict[str, int]]] = _read("errors")
# What an answer is checked for, in words Jarvis uses, the same in Python and in Rust.
REPLIES: Final[dict[str, Any]] = _read("replies")
# What the web tools know and say, the same in Python and in Rust.
WEB: Final[dict[str, Any]] = _read("web")
# What the Spotify tools know and say, the same in Python and in Rust.
SPOTIFY: Final[dict[str, Any]] = _read("spotify")
# What a line of the logs holds, the same from every program (`jarvis.logline`).
LOGS: Final[dict[str, Any]] = _read("logs")
# Which shell commands are serious, the same in Python and in Rust.
SERIOUS: Final[dict[str, Any]] = _read("serious")
# What the video tools know and say, the same in Python and in Rust.
MEDIA: Final[dict[str, Any]] = _read("media")
# What the desktop tools know and say, the same in Python and in Rust.
DESKTOP: Final[dict[str, Any]] = _read("desktop")
# What is said of a file that is not read, the same in Python and in Rust.
FILES: Final[dict[str, Any]] = _read("files")
# What the host writes for systemd and Strata, and says of it, the same in Python and in Rust.
SERVICES: Final[dict[str, Any]] = _read("services")
# The pages the web server writes itself, in lines; {names} are filled in, once and with safe HTML.
PAGES: Final[dict[str, dict[str, list[str]]]] = _read("pages")
