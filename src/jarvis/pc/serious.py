"""Which shell commands are serious: they always need the owner's yes (ADR 0033).

With consent bypassed, `run_command` and `pc_shell` run unasked. A command that could do harm
the owner would want to stop first is serious: it raises rights, powers off or restarts the PC,
ends a login session, deletes or overwrites widely, publishes or pushes off the PC, ends other
programs, or runs a download as a script. This is read from the command's words: every simple
command in it is judged, in a pipeline or a list, in `$( )`, backticks and `<( )`, inside `if`,
`for` and `{ }` blocks, after a wrapper (`env`, `timeout`, `xargs`…) and its options, through
`sh -c` and `eval`, and after `find -exec`. A command this cannot read for certain is serious. It
is a safety net, not the boundary: `run_command` runs in a sandbox that can write only its project
folder whatever the command says.
"""

import re
import shlex
from pathlib import PurePosixPath

# Words that start the real command after them; their own options and values are skipped.
_WRAPPERS = frozenset({
    "env", "command", "builtin", "exec", "nohup", "nice", "ionice", "time", "timeout", "xargs",
    "stdbuf", "setsid", "chrt", "taskset", "flock", "watch", "unbuffer", "systemd-run",
    "systemd-inhibit", "ssh", "busybox", "setpriv", "runuser", "nsenter", "chroot", "unshare",
    "script", "strace", "ltrace", "firejail", "bwrap",
})  # fmt: skip
_SHELLS = frozenset({"sh", "bash", "dash", "zsh", "fish", "ksh"})
_RUNNERS = _SHELLS | {"python", "python3", "perl", "ruby", "node", "bun", "deno", "php"}
# Words that start a simple command after them: shell keywords and grouping.
_KEYWORDS = frozenset({
    "if", "then", "else", "elif", "fi", "do", "done", "while", "until", "{", "}", "!", "case",
    "esac",
})  # fmt: skip
_FETCH = re.compile(r"\b(?:curl|wget)\b")
_INTO_RUNNER = re.compile(
    r"\|\s*(?:sudo\s+)?(?:env\s+)?(?:\S*/)?(?:" + "|".join(sorted(_RUNNERS)) + r")\b"
)
# A shell reading its commands from a pipe or a here-string, not from `-c` or a script file.
_INTO_SHELL = re.compile(
    r"\|\s*(?:sudo\s+)?(?:env\s+)?(?:\S*/)?(?:"
    + "|".join(sorted(_SHELLS))
    + r")(?:\s+-s)?\s*(?:$|[;&|)])"
)
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SHELL_C = re.compile(r"^-[A-Za-z]*c[A-Za-z]*$")  # -c, -lc, -ec …
_PUNCTUATION = frozenset("();<>|&")
_REDIRECT = frozenset("<>&")

_RIGHTS = frozenset({"sudo", "su", "doas", "pkexec", "run0"})
_POWER = frozenset({"shutdown", "reboot", "poweroff", "halt", "init", "telinit"})
_POWER_VERBS = frozenset({"poweroff", "reboot", "suspend", "hibernate", "halt", "kexec"})
_POWER_WORDS = re.compile(
    r"(?:reboot|poweroff|halt|kexec|suspend|hibernate)(?:\.target)?$|^(?:Reboot|PowerOff|Halt|"
    r"Suspend|Hibernate)$"
)
_BUSES = frozenset({"busctl", "dbus-send", "gdbus", "qdbus"})
_SESSION_VERBS = ("terminate", "kill", "lock")
_DISKS = frozenset(
    {"dd", "mkfs", "fdisk", "sfdisk", "parted", "wipefs", "shred", "mount", "umount"}
)
_ENDS = frozenset({"kill", "pkill", "killall"})
_PUBLISHERS = frozenset({"npm", "bun", "pnpm", "yarn", "cargo"})
_GIT_VALUED = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace"})
_FIND_RUNS = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
_UNREADABLE = "it could not be read for certain"


def serious_command(command: str) -> str:
    """Return why `command` is serious, in a few words, or "" when it is not."""
    if why := _scripted(command):
        return why
    inner = _substitutions(command)
    if inner is None:
        return _UNREADABLE
    for part in inner:
        if why := serious_command(part):
            return why
    try:
        tokens = _tokens(command)
    except ValueError:
        return _UNREADABLE
    for words in _simple_commands(tokens):
        if why := _serious_words(words):
            return why
    return ""


def _scripted(command: str) -> str:
    """Return why `command` runs text as a script: a download, or text fed into a shell."""
    if _FETCH.search(command) and (
        _INTO_RUNNER.search(command) or "<(" in command or "$(" in command or "`" in command
    ):
        return "it runs a download as a script"
    if _INTO_SHELL.search(command) or "<<<" in command:
        return "it feeds a shell text it cannot read for certain"
    return ""


def _substitutions(command: str) -> list[str] | None:
    """Return the commands inside `$( )`, `<( )`, `>( )` and backticks, or None if unbalanced."""
    found: list[str] = []
    index = 0
    while index < len(command):
        if command[index] == "`":
            end = command.find("`", index + 1)
            if end < 0:
                return None
            found.append(command[index + 1 : end])
            index = end + 1
        elif command[index] in "$<>" and command.startswith("(", index + 1):
            end = _closing(command, index + 1)
            if end < 0:
                return None
            found.append(command[index + 2 : end])
            index = end + 1
        else:
            index += 1
    return found


def _closing(command: str, start: int) -> int:
    """Return where the parenthesis opened at `start` closes, or -1 when it never does."""
    depth = 0
    for end in range(start, len(command)):
        depth += {"(": 1, ")": -1}.get(command[end], 0)
        if depth == 0:
            return end
    return -1


def _tokens(command: str) -> list[str]:
    """Split `command` as the shell does into words and runs of `();<>|&`.

    A quote left open raises shlex's `ValueError`.
    """
    lexer = shlex.shlex(command.replace("\n", " ; "), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    return list(lexer)


def _simple_commands(tokens: list[str]) -> list[list[str]]:
    """Return each simple command's words: split at separators, keywords and redirections."""
    commands: list[list[str]] = [[]]
    skip = False
    for token in tokens:
        if skip:  # a redirection's target is a file, not a command
            skip = False
        elif token and set(token) <= _PUNCTUATION:
            skip = set(token) <= _REDIRECT and bool(set(token) & set("<>"))
            if not skip:
                commands.append([])
        elif token in _KEYWORDS:
            commands.append([])
        else:
            commands[-1].append(token)
    return [words for words in commands if words]


def _serious_words(words: list[str]) -> str:
    """Return why one simple command, as its words, is serious, or ""."""
    while words and _ASSIGNMENT.match(words[0]):
        words = words[1:]
    if not words:
        return ""
    name, rest = _name(words[0]), words[1:]
    if name in _WRAPPERS:  # the command is somewhere in what follows: judge from each word
        return next((why for i in range(len(rest)) if (why := _serious_words(rest[i:]))), "")
    if name in _SHELLS:
        flag = next((i for i, word in enumerate(rest) if _SHELL_C.match(word)), None)
        return serious_command(rest[flag + 1]) if flag is not None and flag + 1 < len(rest) else ""
    if name == "eval":
        return serious_command(" ".join(rest))
    runs = next((i for i, word in enumerate(rest) if word in _FIND_RUNS), None)
    if name == "find" and runs is not None:
        return _serious_words(rest[runs + 1 :]) or _by_name(name, rest)
    return _by_name(name, rest)


def _by_name(name: str, rest: list[str]) -> str:
    """Return why the program `name` with arguments `rest` is serious, or ""."""
    return _system(name, rest) or _files(name, rest) or _off_the_pc(name, rest)


def _system(name: str, rest: list[str]) -> str:
    """Return why a command acts on the system itself: rights, power, sessions, disks."""
    if name in _RIGHTS:
        return "it asks for raised rights"
    if _powers(name, rest):
        return "it powers off, restarts or suspends the PC, or logs out"
    if (name == "loginctl" and any(word.startswith(_SESSION_VERBS) for word in rest)) or (
        name == "uwsm" and "stop" in rest
    ):
        return "it ends a login session"
    if name.startswith("mkfs") or name in _DISKS:
        return "it writes to disks or mounts"
    if name in _ENDS:
        return "it ends other programs"
    return ""


def _powers(name: str, rest: list[str]) -> bool:
    """Whether a command powers off, restarts or suspends the PC, or logs out."""
    if name in _POWER:
        return True
    if name in {"systemctl", "loginctl"} and _POWER_VERBS & set(rest):
        return True
    if name == "systemctl" and any(_POWER_WORDS.search(word) for word in rest):
        return True
    if name in _BUSES:
        return any(_POWER_WORDS.search(word.rsplit(".", 1)[-1]) for word in rest)
    return name == "hyprctl" and "exit" in rest


def _files(name: str, rest: list[str]) -> str:
    """Return why a command deletes or changes files widely, or throws away git work."""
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
    index = 0
    while index < len(rest) and rest[index].startswith("-"):  # git's own options, before the verb
        index += 2 if rest[index] in _GIT_VALUED else 1
    verb, after = (rest[index], set(rest[index + 1 :])) if index < len(rest) else ("", set[str]())
    lost = "it throws away uncommitted work"
    if verb == "push":
        return "it pushes to a remote"
    if verb == "clean" or (verb == "reset" and "--hard" in after):
        return lost
    if verb in {"checkout", "restore", "switch"} and {".", "-f", "--force"} & after:
        return lost
    if verb == "stash" and {"drop", "clear"} & after:
        return lost
    if verb == "branch" and ("-D" in after or {"--delete", "--force"} <= after):
        return "it deletes a branch with work not merged"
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
