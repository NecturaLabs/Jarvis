"""File-access defaults: the folders Jarvis reads or never touches, and the deny-entry form."""

import unicodedata
from pathlib import PurePosixPath

# Hidden folders under home that Jarvis may read by default: the desktop's own settings.
DESKTOP_SETTINGS = (
    ".config/hypr",
    ".config/omarchy",
    ".config/waybar",
    ".config/walker",
    ".config/mako",
    ".config/swayosd",
    ".config/kitty",
    ".config/alacritty",
    ".config/ghostty",
    ".config/foot",
    ".config/btop",
    ".config/fastfetch",
    ".config/jarvis",
)


def one_form(name: str) -> str:
    """Return a name in the one form a rule and a file's name are compared in.

    An accent is stored with its letter or apart from it, and both look the same.
    """
    return unicodedata.normalize("NFC", name)


def deny_pattern(entry: str) -> str:
    """Return a `files.deny` entry in one form: a name, a path under home, or an absolute path.

    `~/notes`, `./notes` and `notes/` are all the path `notes` under home.

    Raises:
        ValueError: the entry could never match anything.
    """
    text = entry.strip().removeprefix("~/")
    text = str(PurePosixPath(text)) if text else ""
    if text in {"", "."} or text.startswith("~") or ".." in PurePosixPath(text).parts:
        msg = (
            f"files.deny entry {entry!r} can never match: write a name (diary*), a path under "
            "home (~/Documents/private) or an absolute path, without '..'"
        )
        raise ValueError(msg)
    return text


DEFAULT_WORKSPACE = "~/Documents/Jarvis"
OMARCHY_SHARE = (
    "/usr/share/omarchy"  # Omarchy's own skills and docs: read by default, never written
)
SYSTEM_FOLDER_NAMES = ("/proc", "/sys", "/dev", "/run")  # never read or written, nor a workspace
