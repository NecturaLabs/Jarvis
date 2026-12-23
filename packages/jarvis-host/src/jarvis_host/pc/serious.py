"""Which shell commands are serious: refused unless the owner asked for them (ADR 0033).

Nothing asks before a command (ADR 0041): a serious one runs for the owner's own request and is
refused for a caller heard in PC audio, a request PC audio played over, or a scheduled one. A
command that could do harm the owner would want to stop first is serious: it raises rights, powers
off or restarts the PC, ends a login session, deletes or overwrites widely, publishes or pushes off
the PC, ends other programs, changes git's own configuration or hooks, runs code it was handed, runs
a download as a script, or runs Jarvis's own command for more than a report (`jarvisctl memory`,
`jarvisctl forget`, `jarvisctl -p`, a setting: it would act as the owner with no request behind it,
so a caller heard in PC audio could read or change what Jarvis keeps). This is read from the
command's words as bash reads them (quotes, escapes, a backslash-newline, `#` only at the start of a
word): every simple command in it is judged, in a pipeline or a list, in `$( )` and backticks,
inside `if`, `for` and `{ }` blocks, after a wrapper (`env`, `timeout`, `xargs`…) and its options,
in a wrapper's command string (`watch '…'`, `flock -c`, `env -S`, `ssh host '…'`), through `sh -c`
and `eval`, and after every `find -exec`, and the command a package runner starts (`uv run`, `poetry
run`, `npx`…). It fails closed: a command it cannot read for certain is serious. That is a quote
left open, a here-document, a process substitution (`<( )`, `>( )`), a command word the shell would
expand or glob (`$c`, `$(…)`, `r?`, `su{do,}`), and an expanded word among the arguments of a
program whose arguments decide whether it is serious (`systemctl $verb`). It is a safety net, not
the boundary: `run_command` runs in a sandbox that can write only its project folder whatever the
command says.
"""

import itertools
import re
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Final

from jarvis import contract

if TYPE_CHECKING:
    from collections.abc import Callable

_LIMITS: Final[dict[str, int]] = contract.SERIOUS["limits"]
_WHY: Final[dict[str, str]] = contract.SERIOUS["why"]


def _names(kind: str) -> frozenset[str]:
    return frozenset(contract.SERIOUS["names"][kind])


# Words that start the real command after them; their own options and values are skipped.
_WRAPPERS = _names("wrappers")
_SHELLS = _names("shells")
_RUNNERS = _SHELLS | _names("interpreters")


@dataclass(frozen=True, slots=True)
class _Options:
    """An interpreter's options, as its own help lists them."""

    code: frozenset[str]  # they hand it code as text
    valued: frozenset[str]  # with a value: the rest of the word, or the next word
    joined: frozenset[str] = frozenset()  # with a value that is only ever the rest of the word
    letter: frozenset[str] = frozenset()  # with a value that is the next letter of the word
    runs: frozenset[str] = frozenset()  # they say what runs in place of a script


_OPTIONS = {
    name: _Options(**{kind: frozenset(words) for kind, words in kinds.items()})
    for name, kinds in contract.SERIOUS["options"].items()
}
# What it runs may be an address, and one that starts with `data:` is the code itself, in any case
# and after blanks. It is a word of its own, or the value of an option.
_BY_ADDRESS = _names("runs_addresses")
_CODE_ADDRESS = re.compile(r"(?:--?[^=]*=|-[A-Za-z])?[\x00-\x20]*[Dd][Aa][Tt][Aa]:")
_LINE_BREAKS = str.maketrans("", "", "\t\r\n")  # an address is read without them
_ASKS_ABOUT = _names("asks_about")  # it answers and runs nothing
_AWKS = _names("awks")
# Words that start a simple command after them, where a command starts: keywords and grouping.
_KEYWORDS = _names("keywords")
_FETCH = re.compile(r"\b(?:curl|wget)\b")
_INTO_RUNNER = re.compile(
    r"\|\s*(?:sudo\s+)?(?:env\s+)?(?:\S*/)?(?:" + "|".join(sorted(_RUNNERS)) + r")\b"
)
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\+?=")
_SHELL_LETTERS = re.compile(r"[-+][A-Za-z]+")  # -c, -lc, -euo, +x …
_OPERATORS = (  # longest first, so `&&` is one operator, not two
    "<<<", "<<-", "&>>", ";;&", "&&", "||", ";;", ";&", "|&", ">>", "<<", ">&", "<&", "&>", ">|",
    "<>", ";", "&", "|", "(", ")", "<", ">",
)  # fmt: skip
_REDIRECTS = frozenset({">>", ">&", "<&", "&>", "&>>", ">|", "<>", "<", ">"})
_GLOB = frozenset("*?")

_RIGHTS = _names("rights")
_POWER = _names("power")
_POWER_VERBS = _names("power_verbs")
_POWER_WORDS = re.compile(
    r"(?:reboot|poweroff|halt|kexec|suspend|hibernate)(?:\.target)?$|^(?:Reboot|PowerOff|Halt|"
    r"Suspend|Hibernate)$"
)
_BUSES = _names("buses")
_SESSION_VERBS = ("terminate", "kill", "lock")
_DISKS = _names("disks")
_ENDS = _names("ends")
_HYPR_ENDS = _names("hyprland_ends")
# Omarchy's own commands that change the system: power, packages, resets.
_OMARCHY_SYSTEM = re.compile(r"^omarchy-(?:system|remove|pkg-remove|reinstall|update|.*-reset)")
_PUBLISHERS = _names("publishers")
_PUBLISH_VERBS = _names("publish_verbs")
_PUSHERS = _names("pushers")
_PUSH_VERBS = _names("push_verbs")
_GIT_VALUED = _names("git_valued")
_GIT_CONFIG_READS = _names("git_config_reads")
# git verbs whose arguments decide whether they are serious: after them an expanded word could be
# any word (`git branch $x`); after `commit` or `log` it is only a message or a path.
_GIT_BY_ARGUMENTS = _names("git_by_arguments")
# Jarvis's own command: these only report. Every other one reads or changes what Jarvis keeps
# for the owner, starts a request of the owner's own, or changes a setting.
_JARVIS = _names("jarvis")
_JARVIS_DOOR = _names("jarvis_door")  # the program behind it: `jarvis-ctl command <folder> …`
_JARVIS_FILES = _names("jarvis_files")  # what Python can run in its place
_JARVIS_REPORTS = _names("jarvis_reports")
# Its commands (`jarvisctl --help` lists them; a test keeps this the same list).
JARVIS_COMMANDS = _names("jarvis_commands")
_JARVIS_CLIENT_COMMANDS = _names("jarvis_client_commands")  # the terminal client's
_JARVIS_STARTERS = _names("jarvis_starters")  # `uv run jarvisctl …`
# Package runners: the subcommands after which any command starts (`poetry run sudo reboot`), and
# the programs whose first word is that command (`npx sudo reboot`). The Python ones also run as
# `python -m poetry run …`. `uv` and `pipx` are read strictly: a word the shell changes anywhere
# in them could be `run`; for the others only up to their subcommand, so `npm install ./*.tgz`
# and `poetry add $pkg` stay what they are.
_RUN_VERBS = {name: frozenset(verbs) for name, verbs in contract.SERIOUS["run_verbs"].items()}
_STRICT_RUNNERS = _names("strict_runners")
_PYTHON_RUNNERS = _names("python_runners")
_STARTS_COMMANDS = _names("starts_commands")
# `hatch run test:pytest`: the environment, then the command
_HATCH_ENV = re.compile(r"^[^\s/:]+:(?=.)")
_CMD_LINE = " \t\n;|&"  # a word holding one is a whole command line, not one word
# Options of the package runners with no value: the word after them is the command.
_RUNNER_FLAGS = _names("runner_flags")
_SOURCES = _names("sources")
_SHELL_CODE = _names("shell_code")  # beside `-c`; `-C` is fish's
_SHELL_VALUED = _names("shell_valued")
_FIND_RUNS = _names("find_runs")
_FIND_WRITES = _names("find_writes")
# Programs whose own arguments decide whether they are serious: an argument the shell expands
# could be any word, so with one the command cannot be read for certain.
_BY_ARGUMENTS = _WRAPPERS | _BUSES | _names("by_arguments")
_UNREADABLE = _WHY["unreadable"]
_QUOTED = "\0"  # stands for a quoted or expanded part of a word where braces are looked for


class _UnreadableError(ValueError):
    """The command holds something this module does not read for certain."""


@dataclass(frozen=True, slots=True)
class _Word:
    """One word as the shell sees it: its text with quotes taken off, and what it holds."""

    text: str
    # a `$` or a backtick outside single quotes, or a brace expansion (`{a,b}`, `{1..3}`) outside
    # all quotes: the shell changes the word, so it could be any other
    expanded: bool = False
    globbed: bool = False  # `*`, `?` or `[…]` outside quotes: the shell may match file names


@dataclass(frozen=True, slots=True)
class _Operator:
    text: str


type _Token = _Word | _Operator


@dataclass(slots=True)
class _Effort:
    """How much of one command may still be judged, and how deep in one another its parts may lie.

    Each word of a wrapper is judged as a command, so wrappers in a row double the work each time.
    """

    steps: int
    depth: int

    def spent(self) -> bool:
        """Take one step deeper, or return True when no more is left."""
        if not self.steps or not self.depth:
            return True
        self.steps, self.depth = self.steps - 1, self.depth - 1
        return False


_EFFORT: ContextVar[_Effort | None] = ContextVar("effort", default=None)


def serious_command(command: str) -> str:
    """Return why `command` is serious, in a few words, or "" when it is not."""
    token = _EFFORT.set(_Effort(_LIMITS["steps"], _LIMITS["depth"]))
    try:
        return _serious_line(command)
    finally:
        _EFFORT.reset(token)


def _deeper(judge: Callable[[], str]) -> str:
    """Return what `judge` says one level deeper; what nests too deep or too wide is not read."""
    effort = _EFFORT.get()
    if effort is None or effort.spent():
        return _UNREADABLE
    try:
        return judge()
    finally:
        effort.depth += 1


def _serious_line(command: str) -> str:
    """Return why a whole command line is serious, or ""."""
    return _deeper(lambda: _judged_line(command))


def _judged_line(command: str) -> str:
    if why := _scripted(command):
        return why
    inner = _substitutions(command)
    if inner is None:
        return _UNREADABLE
    try:
        tokens = _lex(command)
    except _UnreadableError:
        return _UNREADABLE
    judged = itertools.chain(
        (_serious_line(part) for part in inner),
        (_git_files(tokens),),
        (_serious_words(words) for words in _simple_commands(tokens)),
    )
    return next(filter(None, judged), "")


def _scripted(command: str) -> str:
    """Return why `command` runs a download as a script, or feeds a shell a here-string."""
    if _FETCH.search(command) and (
        _INTO_RUNNER.search(command) or "<(" in command or "$(" in command or "`" in command
    ):
        return _WHY["download"]
    if "<<<" in command:
        return _WHY["here_string"]
    return ""


def _substitutions(command: str) -> list[str] | None:
    """Return the commands inside `$( )` and backticks, or None if unbalanced."""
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


def _lex(command: str) -> list[_Token]:  # ruff: ignore[complex-structure, too-many-branches, too-many-statements] - one pass over bash's quoting rules
    """Split `command` into words and operators as bash does.

    Quotes are taken off a word's text; a backslash makes the next character plain, and a
    backslash-newline joins two lines; `#` starts a comment only at the start of a word; a newline
    ends a command as `;` does.

    Raises:
        _UnreadableError: a quote or `$( )` left open, a trailing backslash, a here-document or a
            process substitution.
    """
    tokens: list[_Token] = []
    text: list[str] = []
    bare: list[str] = []  # the word with everything quoted or expanded turned into `_QUOTED`
    in_word = expanded = globbed = bracket = False

    def end_word() -> None:
        nonlocal in_word, expanded, globbed, bracket
        if in_word:
            braced = _braced("".join(bare))
            tokens.append(_Word("".join(text), expanded=expanded or braced, globbed=globbed))
        text.clear()
        bare.clear()
        in_word = expanded = globbed = bracket = False

    index, length = 0, len(command)
    while index < length:
        char = command[index]
        if char == "\\":
            if index + 1 >= length:
                raise _UnreadableError
            if command[index + 1] != "\n":  # a backslash-newline joins the lines
                text.append(command[index + 1])
                bare.append(_QUOTED)
                in_word = True
            index += 2
            continue
        if char == "'":
            end = command.find("'", index + 1)
            if end < 0:
                raise _UnreadableError
            text.append(command[index + 1 : end])
            bare.append(_QUOTED)
            in_word, index = True, end + 1
            continue
        if char == '"':
            index, holds = _double_quoted(command, index + 1, text)
            bare.append(_QUOTED)
            in_word, expanded = True, expanded or holds
            continue
        if char in {"$", "`"}:
            index = _expansion(command, index, text)
            bare.append(_QUOTED)
            in_word = expanded = True
            continue
        if char in " \t":
            end_word()
            index += 1
            continue
        if char == "\n":
            end_word()
            tokens.append(_Operator(";"))
            index += 1
            continue
        if char == "#" and not in_word:
            end = command.find("\n", index)
            index = length if end < 0 else end
            continue
        operator = next((op for op in _OPERATORS if command.startswith(op, index)), None)
        if operator is not None:
            if operator in {"<", ">"} and command.startswith("(", index + 1):
                raise _UnreadableError  # a process substitution
            if operator in {"<<", "<<-"}:
                raise _UnreadableError  # a here-document
            if operator in {"<", ">", ">>", "<>", ">|", ">&", "<&"} and _digits(text, in_word):
                text.clear()  # `2>` is a redirection of descriptor 2, not a word "2"
                bare.clear()
                in_word = False
            end_word()
            tokens.append(_Operator(operator))
            index += len(operator)
            continue
        if char in _GLOB or (char == "]" and bracket):
            globbed = True
        bracket = bracket or char == "["  # `[` alone (the test command) matches nothing
        text.append(char)
        bare.append(char)
        in_word = True
        index += 1
    end_word()
    return tokens


def _interpreter(name: str) -> str:
    """Return a program's name without a version: `python3.14t` and `python3.14d` are `python`."""
    return re.sub(r"[0-9.]+[td]*$", "", name)


def _braced(bare: str) -> bool:
    """Whether a word holds a brace expansion: a `,` or `..` between its first `{` and last `}`.

    `bare` is the word with each quoted or expanded part replaced by `_QUOTED`, because bash
    expands braces before it takes quotes off, and only braces and separators outside quotes
    count. It is judged by the outermost pair, not by any balanced one: bash reads `{a},}` as one
    expansion (`{a}` is its first part). `{}` (find's), `{a}`, a lone `{`, a `{` never closed and
    a `,` outside the braces (`@{u}..HEAD`) expand nothing.
    """
    first, last = bare.find("{"), bare.rfind("}")
    if first < 0 or last < first:
        return False
    inside = bare[first + 1 : last]
    return "," in inside or ".." in inside


def _digits(text: list[str], in_word: bool) -> bool:  # ruff: ignore[boolean-annotated-positional-parameter] - a private helper
    return in_word and "".join(text).isascii() and "".join(text).isdigit()


def _double_quoted(command: str, start: int, text: list[str]) -> tuple[int, bool]:
    """Read a double-quoted part from `start` (after the quote) into `text`.

    Returns where it ends, and whether it holds an expansion (`$`, a backtick).

    Raises:
        _UnreadableError: the quote is never closed.
    """
    index, expanded = start, False
    while index < len(command):
        char = command[index]
        if char == '"':
            return index + 1, expanded
        if char == "\\" and index + 1 < len(command) and command[index + 1] in '$`"\\\n':
            if command[index + 1] != "\n":
                text.append(command[index + 1])
            index += 2
            continue
        if char in {"$", "`"}:
            index, expanded = _expansion(command, index, text), True
            continue
        text.append(char)
        index += 1
    raise _UnreadableError


def _expansion(command: str, start: int, text: list[str]) -> int:
    """Read a `$…` or backtick expansion at `start` into `text` as written; return its end.

    Raises:
        _UnreadableError: a `$( )`, `${ }`, `$' '` or backtick never closed.
    """
    if command[start] == "`":
        end = command.find("`", start + 1)
        if end < 0:
            raise _UnreadableError
        text.append(command[start : end + 1])
        return end + 1
    pairs = {"(": ")", "{": "}"}
    opener = command[start + 1 : start + 2]
    if opener in pairs:
        end = _matching(command, start + 1, opener, pairs[opener])
    elif opener == "'":
        end = command.find("'", start + 2)
    else:
        end = start
    if end < 0:
        raise _UnreadableError
    text.append(command[start : end + 1])
    return end + 1


def _matching(command: str, start: int, opener: str, closer: str) -> int:
    """Return where the bracket opened at `start` closes, or -1."""
    depth = 0
    for end in range(start, len(command)):
        if command[end] == opener:
            depth += 1
        elif command[end] == closer:
            depth -= 1
            if depth == 0:
                return end
    return -1


def _simple_commands(tokens: list[_Token]) -> list[list[_Word]]:
    """Return each simple command's words: split at operators, without redirections' targets.

    A keyword counts only where a command starts: `rm do -rf ~` is one command.
    """
    commands: list[list[_Word]] = [[]]
    target = False
    for token in tokens:
        if isinstance(token, _Operator):
            target = token.text in _REDIRECTS
            if not target:
                commands.append([])
        elif target:  # a redirection's target is a file, not a command
            target = False
        elif not commands[-1] and token.text in _KEYWORDS and not token.expanded:
            continue
        else:
            commands[-1].append(token)
    return [words for words in commands if words]


def _git_files(tokens: list[_Token]) -> str:
    """Return why a command touches git's own folder, where hooks and configuration live."""
    for token in tokens:
        if isinstance(token, _Word) and ".git" in PurePosixPath(token.text).parts:
            return _WHY["git_files"]
    return ""


def _serious_words(words: list[_Word], *, guessed: bool = False) -> str:
    """Return why one simple command, as its words, is serious, or "".

    `guessed` says the words are only where a command could start (after a wrapper), so the
    first may be an argument.
    """
    return _deeper(lambda: _judged_words(words, guessed=guessed))


def _judged_words(words: list[_Word], *, guessed: bool) -> str:
    while words and _ASSIGNMENT.match(words[0].text):
        words = words[1:]
    if not words:
        return ""
    head, rest = words[0], words[1:]
    name = _name(head.text)
    if _unreadable(head, name, rest):
        return _UNREADABLE
    texts = [word.text for word in rest]
    if (why := _launched(name, rest)) is not None:
        return why
    if name in _SHELLS or head.text in _SOURCES:  # a path has no name in `.`
        return _shell(texts) if name in _SHELLS else _script(texts)
    if name == "eval":
        return _serious_line(" ".join(texts))
    return (
        _code(name, texts)
        or (name == "find" and _find(rest))
        or _by_name(name, rest)
        or _jarvis(head.text, texts, guessed=guessed)
    )


def _unreadable(head: _Word, name: str, rest: list[_Word]) -> bool:
    """Whether the shell would change the command word, or an argument that decides.

    For git, an interpreter or a package tool only the words up to its verb, script or
    subcommand decide: an expanded word after `git commit` or `python3 script.py` is data.
    """
    if head.expanded or head.globbed:
        return True
    if name == "git":
        return _git_unreadable(rest)
    if name in _RUNNERS | _AWKS | _PUBLISHERS | _PUSHERS:
        return _expanded_up_to_verb(rest)
    return name in _BY_ARGUMENTS and any(word.expanded for word in rest)


def _expanded_up_to_verb(rest: list[_Word]) -> bool:
    """Whether a word up to the first that is not an option (a verb, a script) is expanded."""
    for word in rest:
        if word.expanded:
            return True
        if not word.text.startswith("-"):
            return False
    return False


def _wrapped(name: str, rest: list[_Word]) -> str:
    """Return why the command a wrapper starts is serious.

    The command is somewhere among the wrapper's words: each is judged as where it could start,
    and a word holding a whole command line (`watch 'sudo reboot'`, `ssh host 'rm -rf ~'`) is
    read as one. Under `xargs` the arguments come from input, so a shell or a program whose
    arguments decide is serious.
    """
    for index, word in enumerate(rest):
        line = any(char in word.text for char in _CMD_LINE)
        if why := (line and _serious_line(word.text)) or _serious_words(rest[index:], guessed=True):
            return why
    if name == "xargs":
        names = {_name(word.text) for word in rest}
        if names & (_RUNNERS | _AWKS | _PUBLISHERS | _PUSHERS | _BY_ARGUMENTS | {"git"}) - {
            "xargs"
        }:
            return _WHY["xargs"]
    return ""


def _launched(name: str, rest: list[_Word]) -> str | None:
    """Return why the command a wrapper or a package runner starts is serious; None for neither.

    `uv run` runs any command in the project's environment, and `uv tool run`, `uvx` and
    `pipx run` run any command too when handed a package to lend its environment
    (`uvx --from pip uname -s` runs the PC's own `uname`); so do `poetry run`, `pdm run`,
    `hatch run`, `conda run`, `npx`, `pnpm exec` and `dlx`, `npm exec`, `yarn dlx` and `bunx`, and
    these also as `python -m uv run`. After the tool the words after each `run` (or `exec`…) are
    read, whatever stands before it, so an option's value cannot hide it. A tool that is no
    `uv` or `pipx` is let go to the checks of its own name when it starts nothing, so
    `npm publish --tag exec` is still a publish.
    """
    if name in _WRAPPERS:
        return _wrapped(name, rest)
    if name in _STARTS_COMMANDS:
        return _runner(rest)[0]
    base = _interpreter(name)
    if base == "python":
        return _python_module(rest)
    if name == "mise":
        return _mise(rest) or None
    verbs = _RUN_VERBS.get(name)
    if verbs is None:
        return None
    why = _after_runs(name, rest, verbs)
    return why if why or name in _STRICT_RUNNERS else None


def _python_module(rest: list[_Word]) -> str | None:
    """Return why the module after `-m` is serious: a runner's command, or Jarvis's own.

    None for any other module, and for one that stands after code or a script: those run, and the
    module is only an argument of theirs.
    """
    kind, ended = "", False
    for index, word in enumerate(rest):
        if kind == "valued":  # its value, whatever it looks like
            kind = ""
            continue
        kind, attached = _option(word.text, _OPTIONS["python"])
        if word.expanded:
            kind = ""
        if kind == "runs":
            args = rest[index + 1 :]  # of `-mmodule`, or `-m module`
            module = attached or (args.pop(0).text if args else "")
            why = None
            if module in _JARVIS:
                why = _own([word.text for word in args])
            elif module in _PYTHON_RUNNERS:
                why = _launched(module, args)
            if why is not None:
                return why or (None if ended else "")
            if not attached:
                return None  # the interpreter's own `-m`: what follows is the module's
        ended |= not word.text.startswith("-") or word.text == "-" or kind == "code"
    return None


def _option(word: str, options: _Options) -> tuple[str, str]:
    """Return what an interpreter's option does, and the value attached to it.

    `code` hands it code, `runs` says what runs in place of a script, and the value of `valued` is
    the next word. Letters may be joined (`-Pc`, `-we`, `-0777ne`), up to the first with a value.
    """
    if word.startswith("--"):
        flag, equals, value = word.partition("=")
        flags = [(flag, value, bool(equals))]
    else:
        letters = word[1:] if word.startswith("-") else ""
        flags = [
            (f"-{letter}", letters[at:], at < len(letters)) for at, letter in enumerate(letters, 1)
        ]
    skip = False
    for flag, value, attached in flags:
        if skip:
            skip = False
            continue
        if flag in options.code:
            return "code", value
        if flag in options.runs:
            return "runs", value
        if flag in options.valued:
            return ("", value) if attached else ("valued", "")
        if flag in options.letter:
            skip = True
            continue
        if flag in options.joined or not (flag[1:].isascii() and flag[1:].isalnum()):
            break
    return "", ""


def _mise(rest: list[_Word]) -> str:
    """Return why the command `mise exec` (or `x`) starts is serious.

    The command is what follows the first `--`, or the text of `-c` or `--command` wherever it
    stands: an option's value (`-j 4`) or a tool word (`node`) before them is neither. Without
    either, any word that is no option and no `tool@version` could start the command, so each is
    judged as where it could start (fail closed, as for a runner's unknown options).
    """
    at = next((i for i, word in enumerate(rest) if word.text in {"exec", "x"}), None)
    if at is None or any(word.expanded or word.globbed for word in rest[:at]):
        return _UNREADABLE if _changed_through_subcommand(rest) else ""
    words = rest[at + 1 :]
    for index, word in enumerate(words):
        if word.text in {"-c", "--command"} and index + 1 < len(words):
            if why := _serious_line(words[index + 1].text):
                return why
        elif word.text.startswith("--command=") and (
            why := _serious_line(word.text.partition("=")[2])
        ):
            return why
    dashes = next((i for i, word in enumerate(words) if word.text == "--"), None)
    if dashes is not None:
        return _serious_words(words[dashes + 1 :], guessed=True)
    for index, word in enumerate(words):
        starts = not word.text.startswith("-") and "@" not in word.text
        if starts and (why := _serious_words(words[index:], guessed=True)):
            return why
    return ""


def _after_runs(name: str, rest: list[_Word], verbs: frozenset[str]) -> str | None:
    """Return why the command after a tool's `run` (or `exec`…) is serious; None without one."""
    runs = [index for index, word in enumerate(rest) if word.text in verbs and not word.expanded]
    first = runs[0] if runs else len(rest)
    # A word the shell changes before the first `run` (or anywhere, without one) could be `run`.
    if name in _STRICT_RUNNERS or runs:
        hidden = any(word.expanded or word.globbed for word in rest[:first])
    else:  # npm, poetry and the like have many subcommands: only up to theirs
        hidden = _changed_through_subcommand(rest)
    if hidden:
        return _UNREADABLE
    if not runs:
        return None
    # An option's value may be spelled `run` (`uv --directory run run …`), so a later `run` is
    # tried too, while it stands where the reading from the one before found no command yet.
    reach = len(rest)
    for at in runs:
        if at > reach:
            break
        after = rest[at + 1 :]
        why, start = _runner(_without_environment(after) if name == "hatch" else after)
        if why:
            return why
        found = at + 1 + start
        # `tool` found there is uv's own subcommand, whose `run` comes later: read on to it.
        if found >= len(rest) or rest[found].text != "tool":
            reach = found
    return ""


def _changed_through_subcommand(rest: list[_Word]) -> bool:
    """Whether the shell changes a word up to a tool's subcommand: the first word that is no option.

    A word right after an option without `=` may be its value (`npm --prefix app test`), so the
    reading goes on past it, as `_runner` does.
    """
    after_option = False
    for word in rest:
        if word.expanded or word.globbed:
            return True
        if word.text.startswith("-"):
            after_option = "=" not in word.text and word.text not in _RUNNER_FLAGS
        elif not after_option:
            return False
        else:
            after_option = False
    return False


def _without_environment(words: list[_Word]) -> list[_Word]:
    """Take off what `hatch run` puts before its command: `+py=3.14` and `test:`."""
    for index, word in enumerate(words):
        if word.text.startswith("-"):
            continue
        if word.text.startswith("+"):
            return _without_environment(words[index + 1 :])
        if found := _HATCH_ENV.match(word.text):
            bare = _Word(word.text[found.end() :], expanded=word.expanded, globbed=word.globbed)
            return [*words[:index], bare, *words[index + 1 :]]
        break
    return words


def _runner(rest: list[_Word]) -> tuple[str, int]:
    """Return why the command a package runner starts is serious, and where that command starts.

    The words are those after the runner's `run`. Its own options come first. A word right
    after an option written without `=` may be that option's value or already the command, so
    it is judged as where the command could start, and the reading goes on; the first word that
    can only be the command is judged with its arguments, and the reading stops there, so those
    arguments are the command's own (`uv run pytest tests/*.py`). The options known to take no
    value (`_RUNNER_FLAGS`) are passed over without that doubt. An option's value that is a whole
    command line (`npx -c 'sudo reboot'`, `npx --call='sudo reboot'`) is read as one. The index
    returned is that first word's (the length of `rest` when there is none).
    """
    after_option = False
    for index, word in enumerate(rest):
        if word.text == "--":
            return _serious_words(rest[index + 1 :], guessed=True), index + 1
        if word.text.startswith("-") and not word.expanded:
            value = word.text.partition("=")[2]
            if _is_line(value) and (why := _serious_line(value)):
                return why, index
            after_option = "=" not in word.text and word.text not in _RUNNER_FLAGS
            continue
        if after_option and _is_line(word.text) and (why := _serious_line(word.text)):
            return why, index
        if why := _serious_words(rest[index:], guessed=True):
            return why, index
        if not after_option:
            return "", index
        after_option = False
    return "", len(rest)


def _is_line(text: str) -> bool:
    """Whether a word holds a whole command line (it has a separator or an operator)."""
    return any(char in text for char in _CMD_LINE)


def _shell(texts: list[str]) -> str:
    """Return why a shell run is serious: a command it is handed, its script, or its input."""
    letters, start = _shell_options(texts)
    lines = _shell_lines(texts)  # by where they stand, so none is judged twice
    if "c" in letters:
        lines[start] = texts[start] if start < len(texts) else None
    for _, line in sorted(lines.items()):
        if why := _UNREADABLE if line is None else _serious_line(line):
            return why
    for index in range(start):  # after zsh's `-opipefail` the next word is the script after all
        if why := _script(texts[index:]):
            return why
    if "c" in letters:
        return ""
    return _WHY["shell_input"] if "s" in letters or start >= len(texts) else _script(texts[start:])


def _shell_options(texts: list[str]) -> tuple[str, int]:
    """Return the letters of a shell's own options, and where the first word after them stands.

    Each `o` or `O` among joined letters takes a word of its own (`-euo pipefail`). The word found
    is the command after a `-c` (`-ceuo pipefail '…'`), else the script; a lone `-` reads input.
    A value that looks like options is read as both, for zsh takes one attached (`-opipefail -s`).
    """
    letters, values, named = "", 0, False
    for index, word in enumerate(texts):
        if named:  # the file of `--rcfile`, whatever its name looks like
            named = False
            continue
        own = _letters(word)
        if values:
            values -= 1
        elif word in {"-", "--"}:
            return letters + ("s" if word == "-" else ""), index + 1
        elif not word.startswith(("-", "+")):
            return letters, index
        else:
            values = own.count("o") + own.count("O")
            named = word in _SHELL_VALUED
        letters += own  # after a `+` as well: bash runs the command of `+c` too
    return letters, len(texts)


def _shell_lines(texts: list[str]) -> dict[int, str | None]:
    """Return the command after each `-c`, wherever it stands: fish runs every one it is given."""
    lines: dict[int, str | None] = {}
    for index, word in enumerate(texts):
        flag, _, value = word.partition("=")
        after = texts[index + 1] if index + 1 < len(texts) else None
        if "c" in _letters(word):
            lines[index + 1] = after
        elif flag in _SHELL_CODE and (value or after):
            lines[index if value else index + 1] = value or after
    return lines


def _letters(word: str) -> str:
    """Return the letters of a shell's joined options."""
    return word[1:] if _SHELL_LETTERS.fullmatch(word) else ""


def _script(texts: list[str]) -> str:
    """Return why a script file and its arguments are serious: it is Jarvis's own command."""
    return _own(texts[1:]) if texts and _name(texts[0]) in _JARVIS else ""


def _code(name: str, texts: list[str]) -> str:
    """Return why an interpreter run is serious: it was handed code as text or from input."""
    if name in _AWKS:
        program = next((word for word in texts if not word.startswith("-")), "")
        shells_out = "-f" not in texts and ("system" in program or "|" in program)
        return _WHY["awk"] if shells_out else ""
    options = _OPTIONS.get(_interpreter(name))
    if options is None:
        return ""
    addresses = _interpreter(name) in _BY_ADDRESS and any(
        _CODE_ADDRESS.match(word.translate(_LINE_BREAKS)) for word in texts
    )
    if addresses or options.code & set(texts):  # wherever it stands
        return _WHY["code"]
    kind = ""
    for word in texts:
        if kind == "valued":
            kind = ""
            continue
        if word == "-":
            break
        kind, attached = _option(word, options) if word.startswith("-") else ("runs", "")
        if kind == "code":
            return _WHY["code"]
        if kind == "runs" and not attached:  # a script, a module or a subcommand
            return ""
    return _WHY["code_input"] if not _ASKS_ABOUT & set(texts) else ""


def _find(rest: list[_Word]) -> str:
    """Return why a command one of `find`'s `-exec` runs is serious; each one is judged."""
    for index, word in enumerate(rest):
        if word.text in _FIND_RUNS:
            end = next(
                (i for i in range(index + 1, len(rest)) if rest[i].text in {";", "+"}), len(rest)
            )
            if why := _serious_words(rest[index + 1 : end]):
                return why
    return ""


def _by_name(name: str, rest: list[_Word]) -> str:
    """Return why the program `name` with arguments `rest` is serious, or ""."""
    texts = [word.text for word in rest]
    return _system(name, texts) or _files(name, rest) or _off_the_pc(name, texts)


def _jarvis(head: str, rest: list[str], *, guessed: bool = False) -> str:
    """Return why a run of Jarvis's own command is serious: it does more than report.

    `jarvisctl memory` and `jarvisctl forget` read and delete what Jarvis keeps, `jarvisctl -p`
    starts a request of the owner's own, and a setting (`tools`) decides what Jarvis may do. Only
    the commands that report are let through, and `jarvisctl` with no command. The command is the
    head word under that name, wherever its file is, or a word after a program that starts it (`uv
    run jarvisctl`, `python .venv/bin/jarvisctl`). There, and where the head is only `guessed` to
    start a command, the word may be an argument (`src/jarvis` is a folder), so a file counts in a
    `bin` folder, or when one of Jarvis's own commands follows it (`_runs_jarvis`). What a shell
    or `python -m` runs is no guess (`_script`, `_python_module`).
    """
    if _name(head) in _JARVIS_DOOR:
        return _own(rest[2:]) if rest[:1] == ["command"] else ""
    if _interpreter(_name(head)) in _JARVIS_STARTERS:
        at = next((i for i, word in enumerate(rest) if _runs_jarvis(word, rest[i + 1 :])), None)
        if at is None:
            return ""
        rest = rest[at + 1 :]
    elif not _is_jarvis(head) or (guessed and not _runs_jarvis(head, rest)):
        return ""
    return _own(rest)


def _own(rest: list[str]) -> str:
    """Return why Jarvis's own command is serious with the words `rest` after it."""
    verb = next((word for word in rest if not word.startswith("-")), "")
    if any(_is_request_flag(word) for word in rest):
        return _WHY["request"]
    if not verb or verb in _JARVIS_REPORTS:
        return ""
    return _WHY["jarvis"]


def _is_jarvis(word: str) -> bool:
    """Whether a word names Jarvis's command, or a file that Python can run in its place."""
    path = PurePosixPath(word)
    return path.name in _JARVIS or any(path.match(file) for file in _JARVIS_FILES)


def _runs_jarvis(word: str, after: list[str]) -> bool:
    """Whether a word that may be an argument is Jarvis's command, given the words after it.

    Its name alone counts, and its file in a `bin` folder. A file of that name elsewhere
    (`tools/jarvis`) counts when what follows it, past Jarvis's own `--agent` flag, is one of its
    commands: it takes no other option before its command, and a folder of its name given to
    another program (`src/jarvis`) is followed by that program's own words, not by a command of
    Jarvis (`timeout 60 ruff check src/jarvis tests`).
    """
    path = PurePosixPath(word)
    if not _is_jarvis(word):
        return False
    if path.name in _JARVIS and (len(path.parts) == 1 or path.parent.name in {"bin", ""}):
        return True
    verb = next((w for w in after if w != "--" and not _is_agent_flag(w)), "")
    return verb in JARVIS_COMMANDS or _is_request_flag(verb) or verb in _JARVIS_CLIENT_COMMANDS


def _is_request_flag(word: str) -> bool:
    """Whether `word` is `-p` or `--print`, with its text in it or not, or an abbreviation of it."""
    name = word.partition("=")[0]
    return word.startswith("-p") or (len(name) >= len("--p") and "--print".startswith(name))


def _is_agent_flag(word: str) -> bool:
    """Whether `word` is Jarvis's `--agent` flag, or an abbreviation argparse reads as it."""
    return len(word) >= len("--a") and "--agent-format".startswith(word)


def _system(name: str, rest: list[str]) -> str:
    """Return why a command acts on the system itself: rights, power, sessions, disks."""
    checks = (
        (name in _RIGHTS, _WHY["rights"]),
        (_powers(name, rest), _WHY["power"]),
        (
            (name == "loginctl" and any(word.startswith(_SESSION_VERBS) for word in rest))
            or (name == "uwsm" and "stop" in rest),
            _WHY["session"],
        ),
        (name.startswith("mkfs") or name in _DISKS, _WHY["disks"]),
        (name in _ENDS or _ends(name, rest), _WHY["ends"]),
        (bool(_OMARCHY_SYSTEM.match(name)), _WHY["system"]),
    )
    return next((why for found, why in checks if found), "")


def _ends(name: str, rest: list[str]) -> bool:
    """Whether a command ends programs by another route: systemd, `fuser -k`, Hyprland."""
    if name == "systemctl":
        return "kill" in rest
    if name == "fuser":
        return any(word.startswith("-") and "k" in word for word in rest)
    return name == "hyprctl" and "dispatch" in rest and bool(_HYPR_ENDS & set(rest))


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


def _files(name: str, rest: list[_Word]) -> str:
    """Return why a command deletes or changes files widely, or throws away git work."""
    texts = [word.text for word in rest]
    if name == "rm" and (_recursive(texts) or any(_everything(word) for word in rest)):
        return _WHY["folders"]
    if name == "find" and "-delete" in texts:
        return _WHY["found"]
    if name == "find" and _FIND_WRITES & set(texts):
        return _WHY["overwrites"]
    if name in {"chmod", "chown"} and _recursive(texts):
        return _WHY["permissions"]
    if name == "git":
        return _git(texts)
    return ""


def _everything(word: _Word) -> bool:
    """Whether a word globs every name in a folder (`*`, `./*`, `src/.*`)."""
    return word.globbed and PurePosixPath(word.text).name in {"*", ".*", "*.*"}


def _off_the_pc(name: str, rest: list[str]) -> str:
    """Return why a command acts off the PC: GitHub, or publishing a package or an image."""
    if name == "gh":
        return _WHY["github"]
    if name in _PUBLISHERS and _PUBLISH_VERBS & set(rest):
        return _WHY["package"]
    if name in _PUSHERS and _PUSH_VERBS & set(rest):
        return _WHY["package"]
    return ""


def _git(rest: list[str]) -> str:  # ruff: ignore[too-many-return-statements] - one reason per kind of git command
    """Return why a git command is serious: it pushes, throws away work or sets git's config."""
    index = 0
    while index < len(rest) and rest[index].startswith("-"):  # git's own options, before the verb
        index += 2 if rest[index] in _GIT_VALUED else 1
    verb, after = (rest[index], rest[index + 1 :]) if index < len(rest) else ("", list[str]())
    given = set(after)
    lost = _WHY["lost"]
    if verb == "push":
        return _WHY["push"]
    if verb == "clean" or (verb == "reset" and "--hard" in given):
        return lost
    if verb in {"checkout", "restore", "switch"} and {".", "-f", "--force"} & given:
        return lost
    if verb == "stash" and {"drop", "clear"} & given:
        return lost
    if verb == "branch" and _deletes_unmerged(after):
        return _WHY["branch"]
    configures = _WHY["git_config"]
    if verb == "config" and not _GIT_CONFIG_READS & given:
        return configures
    if verb in {"init", "clone"} and any(
        word.startswith(("--template", "-c", "--config")) for word in after
    ):
        return configures
    return ""


def _git_unreadable(rest: list[_Word]) -> bool:
    """Whether an expanded word stands where it could change what git does."""
    index = 0
    while index < len(rest) and rest[index].text.startswith("-"):
        if rest[index].expanded:
            return True
        index += 2 if rest[index].text in _GIT_VALUED else 1
    if index >= len(rest):
        return any(word.expanded for word in rest)
    verb = rest[index]
    if verb.expanded or any(word.expanded for word in rest[:index]):
        return True
    return verb.text in _GIT_BY_ARGUMENTS and any(word.expanded for word in rest[index + 1 :])


def _deletes_unmerged(after: list[str]) -> bool:
    """Whether `git branch` options delete a branch whatever it holds (`-D`, `-d -f`)."""
    letters = "".join(
        word[1:] for word in after if word.startswith("-") and not word.startswith("--")
    )
    deletes = "d" in letters or "--delete" in after
    forced = "f" in letters or "--force" in after
    return "D" in letters or (deletes and forced)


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
