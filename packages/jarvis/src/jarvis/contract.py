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
def accounts() -> dict[str, Any]:
    """The tables of the files with the accounts of Jarvis Web, the same in Python and in Rust."""
    return _read("accounts")


@functools.cache
def page() -> dict[str, Any]:
    """What Jarvis Web's page is made of and may do, the same in Python and in Rust."""
    return _read("page")


@functools.cache
def sign_in() -> dict[str, Any]:
    """Who people sign in with at Jarvis Web, the same in Python and in Rust."""
    return _read("sign_in")


@functools.cache
def kept() -> dict[str, Any]:
    """What the host keeps in its state folder, and what of it `jarvisctl forget` deletes."""
    return _read("kept")


@functools.cache
def doctor() -> dict[str, Any]:
    """What `jarvisctl doctor` looks for and says, the same in Python and in Rust."""
    return _read("doctor")


@functools.cache
def models() -> dict[str, Any]:
    """The model files Jarvis loads, with the digests of their releases."""
    return _read("models")


@functools.cache
def filters() -> dict[str, dict[str, Any]]:
    """What nobody but the owner may use web access for, by name (ADR 0079)."""
    found = (_read(f"filters/{file.stem}") for file in sorted((_LINKS / "filters").iterdir()))
    return {said["name"]: said for said in found}


def operations(name: str) -> dict[str, Any]:
    """What the operations of one tool group are (`jarvis.operationdata`)."""
    return _read(f"operations/{name}")


@functools.cache
def named(name: str) -> dict[str, Any]:
    """Return a contract by its file's name, for one that takes a value from another."""
    return globals().get(name.upper()) or _read(name)


# What Git and the names of hosts are inside the sandbox of a web chat's command, as files to show.
GITCONFIG: Final = _LINKS / "gitconfig"
HOSTS: Final = _LINKS / "hosts"
# Which of the PC's programs and files that sandbox shows, the same in Python and in Rust.
VIEW: Final[dict[str, Any]] = _read("view")
# How large and how long things may be, by what they are about.
LIMITS: Final[dict[str, dict[str, Any]]] = _read("limits")
# The values each option may have, in order, by the option's name; most with the label shown.
CHOICES: Final[dict[str, Any]] = _read("choices")
# What is said in the same words on more than one side, by subject; {names} are filled in.
TEXTS: Final[dict[str, dict[str, str]]] = _read("texts")
# How the text of some values must look, whole, as regular expressions both sides can run.
PATTERNS: Final[dict[str, str]] = _read("patterns")
# What is taken out of a document, and where people write in one, the same in Python and in Rust.
DOCUMENT: Final[dict[str, Any]] = _read("document")
# What is masked wherever text is kept or shown: secrets, and what names how Jarvis is set up.
MASKS: Final[dict[str, Any]] = _read("masks")
# The words and shapes long-term memory goes by, the same in Python and in the terminal client.
MEMORY: Final[dict[str, Any]] = _read("memory")
# What the memory tools say, the same in Python and in Rust.
MEMORY_TOOLS: Final[dict[str, Any]] = _read("memory_tools")
# What a search of earlier sessions reads at most and says, the same in Python and in Rust.
SESSION_SEARCH: Final[dict[str, Any]] = _read("session_search")
# How large a sum may be, and why one is not worked out.
CALCULATOR: Final[dict[str, dict[str, Any]]] = _read("calculator")
# How the audit log is written, by Python and by the terminal client.
AUDIT: Final[dict[str, Any]] = _read("audit")
# What Jarvis is to a coding app (`jarvisctl acp`), the same in Python and in Rust.
ACP: Final[dict[str, Any]] = _read("acp")
# The numbers that name what went wrong, for programs that read them.
ERRORS: Final[dict[str, dict[str, int]]] = _read("errors")
# What an answer is checked for, in words Jarvis uses, the same in Python and in Rust.
REPLIES: Final[dict[str, Any]] = _read("replies")
# What is said when the model server gives no answer, and which first words are made less likely.
MODEL_SERVER: Final[dict[str, dict[str, Any]]] = _read("model_server")
# What the web tools know and say, the same in Python and in Rust.
WEB: Final[dict[str, Any]] = _read("web")
# What the people in a call may have the terminal client do (ADR 0078).
CALLERS: Final[dict[str, Any]] = _read("callers")
# What the Spotify tools know and say, the same in Python and in Rust.
SPOTIFY: Final[dict[str, Any]] = _read("spotify")
# What a line of the logs holds, the same from every program (`jarvis.logline`).
LOGS: Final[dict[str, Any]] = _read("logs")
# The messages of the engine, and which of its own decisions the audit log keeps.
ENGINE: Final[dict[str, Any]] = _read("engine")
# Which shell commands are serious, the same in Python and in Rust.
SERIOUS: Final[dict[str, Any]] = _read("serious")
# What the video tools know and say, the same in Python and in Rust.
MEDIA: Final[dict[str, Any]] = _read("media")
# What the desktop tools know and say, the same in Python and in Rust.
DESKTOP: Final[dict[str, Any]] = _read("desktop")
# What the process tools know and say, the same in Python and in Rust.
PROCESSES: Final[dict[str, Any]] = _read("processes")
# What decides whether a tool call may run, the same in Python and in Rust.
GATE: Final[dict[str, Any]] = _read("gate")
# What the system prompt says around its templates, the same in Python and in Rust.
PROMPT: Final[dict[str, Any]] = _read("prompt")
# What is known and said of the guides the model reads, the same in Python and in Rust.
SKILLS: Final[dict[str, Any]] = _read("skills")
# How the plugins are fetched and what is said of it, the same in Python and in Rust.
PLUGINS: Final[dict[str, Any]] = _read("plugins")
# What Jarvis says of itself and its own settings files, the same in Python and in Rust.
ABOUT: Final[dict[str, Any]] = _read("about")
# What reminders and scheduled requests know and say, the same in Python and in Rust.
SCHEDULE: Final[dict[str, Any]] = _read("schedule")
# What is said of a file that is not read, the same in Python and in Rust.
FILES: Final[dict[str, Any]] = _read("files")
# What the host writes for systemd and Strata, and says of it, the same in Python and in Rust.
SERVICES: Final[dict[str, Any]] = _read("services")
# How a shell command is run and what is said of it, the same in Python and in Rust.
SHELL: Final[dict[str, Any]] = _read("shell")
# The sandbox of `run_command` and what is said of it, the same in Python and in Rust.
CODING: Final[dict[str, Any]] = _read("coding")
# What an update brings and says, the same in Python and in Rust.
UPDATES: Final[dict[str, Any]] = _read("updates")
# The voices Jarvis can speak with, the same in Python and in Rust.
VOICES: Final[dict[str, Any]] = _read("voices")
# The languages Jarvis hears, by speech model, and those it speaks, the same in Python and in Rust.
LANGUAGES: Final[dict[str, Any]] = _read("languages")
# The pages the web server writes itself, in lines; {names} are filled in, once and with safe HTML.
PAGES: Final[dict[str, dict[str, list[str]]]] = _read("pages")
