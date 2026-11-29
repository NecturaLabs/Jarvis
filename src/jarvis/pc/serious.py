"""Which shell commands are serious: they always need the owner's yes (ADR 0033).

With consent bypassed, `run_command` and `pc_shell` run unasked. A command that could do harm
the owner would want to stop first is serious: it raises rights, powers off or restarts the PC,
deletes or overwrites widely, publishes or pushes off the PC, ends other programs, or pipes a
download into a shell. This is a safety net read from the command's words, not the boundary:
`run_command` runs in a sandbox that can write only its project folder whatever the command
says, and a command this cannot read for certain is serious.
"""

import re
import shlex
from pathlib import PurePosixPath

# Words that start the real command after them.
_WRAPPERS = frozenset(
    {"env", "command", "builtin", "exec", "nohup", "nice", "time", "timeout", "xargs", "stdbuf"}
)
_SHELLS = frozenset({"sh", "bash", "dash", "zsh", "fish"})
_SEPARATORS = re.compile(r"\|\||&&|[;|&\n]")
_PIPED_TO_SHELL = re.compile(r"\|\s*(?:sudo\s+)?(?:" + "|".join(sorted(_SHELLS)) + r")\b")
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

_RIGHTS = frozenset({"sudo", "su", "doas", "pkexec", "run0"})
_POWER = frozenset({"shutdown", "reboot", "poweroff", "halt"})
_DISKS = frozenset(
    {"dd", "mkfs", "fdisk", "sfdisk", "parted", "wipefs", "shred", "mount", "umount"}
)
_ENDS = frozenset({"kill", "pkill", "killall"})
_PUBLISHERS = frozenset({"npm", "bun", "pnpm", "yarn", "cargo"})
_SYSTEMCTL_POWER = frozenset({"poweroff", "reboot", "suspend", "hibernate", "halt", "kexec"})


def serious_command(command: str) -> str:
    """Return why `command` is serious, in a few words, or "" when it is not."""
    if _PIPED_TO_SHELL.search(command) and re.search(r"\b(?:curl|wget)\b", command):
        return "it runs a download as a script"
    for part in _SEPARATORS.split(command):
        why = _serious_part(part)
        if why:
            return why
    return ""


def _serious_part(part: str) -> str:
    """Return why one simple command is serious, or ""."""
    try:
        words = shlex.split(part, comments=True)
    except ValueError:
        return "it could not be read for certain"
    while words and (_ASSIGNMENT.match(words[0]) or _name(words[0]) in _WRAPPERS):
        words = words[1:]
        while words and words[0].startswith("-"):  # a wrapper's own options
            words = words[1:]
    if not words:
        return ""
    name, rest = _name(words[0]), words[1:]
    if name in _SHELLS and "-c" in rest:
        inner = rest[rest.index("-c") + 1 :]
        return serious_command(inner[0]) if inner else ""
    return _by_name(name, rest)


def _by_name(name: str, rest: list[str]) -> str:
    """Return why the program `name` with arguments `rest` is serious, or ""."""
    return _system(name, rest) or _files(name, rest) or _off_the_pc(name, rest)


def _system(name: str, rest: list[str]) -> str:
    """Return why a command acts on the system itself: rights, power, sessions, disks."""
    if name in _RIGHTS:
        return "it asks for raised rights"
    if name in _POWER or (name == "systemctl" and _SYSTEMCTL_POWER & set(rest)):
        return "it powers off, restarts or suspends the PC"
    if name == "loginctl" and any(word.startswith(("terminate", "kill")) for word in rest):
        return "it ends a login session"
    if name.startswith("mkfs") or name in _DISKS:
        return "it writes to disks or mounts"
    if name in _ENDS:
        return "it ends other programs"
    return ""


def _files(name: str, rest: list[str]) -> str:
    """Return why a command deletes or changes files widely."""
    if name == "rm" and _recursive(rest):
        return "it deletes folders and what is in them"
    if name == "find" and "-delete" in rest:
        return "it deletes every file it finds"
    if name in {"chmod", "chown"} and _recursive(rest):
        return "it changes permissions on whole folders"
    if name == "git":
        return _git(rest)
    return ""


def _off_the_pc(name: str, rest: list[str]) -> str:
    """Return why a command acts off the PC: GitHub, or publishing a package."""
    if name == "gh":
        return "it acts on GitHub"
    if name in _PUBLISHERS and "publish" in rest:
        return "it publishes a package"
    return ""


def _git(rest: list[str]) -> str:
    """Return why a git command is serious: it pushes, or throws away work."""
    verbs = [word for word in rest if not word.startswith("-")]
    verb = verbs[0] if verbs else ""
    if verb == "push":
        return "it pushes to a remote"
    if verb == "clean" or (verb == "reset" and "--hard" in rest):
        return "it throws away uncommitted work"
    if verb in {"checkout", "restore"} and "." in rest:
        return "it throws away uncommitted work"
    return ""


def _recursive(rest: list[str]) -> bool:
    """Whether the options hold -r or -R (alone or among short options), or --recursive."""
    for word in rest:
        if word == "--recursive" or (
            word.startswith("-") and not word.startswith("--") and ("r" in word or "R" in word)
        ):
            return True
    return False


def _name(word: str) -> str:
    """Return a program's name without its folder: `/usr/bin/rm` is `rm`."""
    return PurePosixPath(word).name
