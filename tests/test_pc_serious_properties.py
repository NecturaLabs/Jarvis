"""A serious command is caught however it is wrapped or quoted (ADR 0033, amended 2026-11-30).

The logic audit found four ways a command that bash would run was read as harmless: a `#` inside a
word taken for a comment, a second `find -exec`, a command word the shell expands (`c=rm; $c -rf ~`)
and a wrapper's command string (`watch 'sudo reboot'`). Each property below composes a command that
is serious by what it does through the wrappers, separators, blocks and quoting forms bash reads,
and asserts it is always caught, so a fifth escape of those shapes shows up as a counterexample.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from jarvis_host.pc.serious import serious_command

if TYPE_CHECKING:
    from collections.abc import Callable

# Each is serious as written, in words that bash reads as the program and its plain arguments.
SERIOUS: tuple[tuple[str, ...], ...] = (
    ("sudo", "reboot"),
    ("rm", "-rf", "~"),
    ("rm", "-r", "build"),
    ("systemctl", "poweroff"),
    ("shutdown", "now"),
    ("git", "push", "origin", "main"),
    ("git", "reset", "--hard"),
    ("kill", "-9", "1"),
    ("pkill", "node"),
    ("loginctl", "terminate-user", "me"),
    ("hyprctl", "dispatch", "exit"),
    ("chmod", "-R", "777", "."),
    ("dd", "if=/dev/zero", "of=disk.img"),
    ("npm", "publish"),
    ("gh", "repo", "delete", "x"),
    ("git", "config", "core.hooksPath", ".githooks"),
)
# Commands that run nothing of note, with the `#` shapes the lexer once mistook for comments.
INERT = ("echo a#b", "ls x#", "echo $#", "true", "cd src", ": a#")
WORD_STYLES = 7
SEPARATORS = (" ", "\t", "  ", " \\\n")


def write_word(word: str, style: int) -> str:  # ruff: ignore[too-many-return-statements] - one return per way of writing a word
    """Return `word` written one of the ways bash reads as the same word."""
    match style % WORD_STYLES:
        case 1:
            return f"'{word}'"
        case 2:
            return f'"{word}"'
        case 3:  # a backslash before a letter or digit is that character
            return "".join(f"\\{char}" if char.isalnum() else char for char in word)
        case 4:  # empty quotes in the middle of a word are nothing
            return word[:1] + "''" + word[1:]
        case 5:  # a backslash-newline joins what it splits
            return word[:1] + "\\\n" + word[1:]
        case 6:  # a brace expansion that makes the word among its results (`su{do,}`)
            return word[:1] + "{" + word[1:] + ",}"
        case _:
            return word


def single(text: str) -> str:
    """Return `text` as one single-quoted word."""
    return "'" + text.replace("'", "'\\''") + "'"


def double(text: str) -> str:
    """Return `text` as one double-quoted word."""
    return '"' + "".join(f"\\{char}" if char in '\\$`"' else char for char in text) + '"'


def escaped(text: str) -> str:
    """Return `text` as one word, every character that is not a letter or digit backslashed.

    A backslash before a newline joins two lines rather than quoting it, so text with one is
    single-quoted.
    """
    if "\n" in text:
        return single(text)
    return "".join(char if char.isalnum() else f"\\{char}" for char in text)


@st.composite
def written(draw: st.DrawFn, words: tuple[str, ...]) -> str:
    """Return `words` as one command line, each word and each gap written a way bash accepts."""
    styles = draw(
        st.lists(st.integers(0, WORD_STYLES - 1), min_size=len(words), max_size=len(words))
    )
    gaps = draw(st.lists(st.sampled_from(SEPARATORS), min_size=len(words), max_size=len(words)))
    return "".join(
        write_word(word, style) + gap for word, style, gap in zip(words, styles, gaps, strict=True)
    ).rstrip(" \t\\\n")


@dataclass(frozen=True, slots=True)
class Line:
    """A command line, and whether it is one simple command (only that takes a prefix)."""

    text: str
    simple: bool = True


@st.composite
def indirect(draw: st.DrawFn, words: tuple[str, ...]) -> Line:
    """Return the command with its program named through the shell: a variable or a substitution."""
    program, rest = words[0], " ".join(words[1:])
    assigned = draw(
        st.sampled_from(("c={0}; $c {1}", 'c={0}; "$c" {1}', "export c={0}; ${{c}} {1}"))
    )
    named = draw(st.sampled_from(("$(echo {0}) {1}", "`echo {0}` {1}", "$'{0}' {1}")))
    return draw(
        st.sampled_from(
            (Line(assigned.format(program, rest), simple=False), Line(named.format(program, rest)))
        )
    )


@st.composite
def through_find(draw: st.DrawFn, words: tuple[str, ...]) -> Line:
    """Return the command as one of several `-exec` actions of a `find`."""
    before = draw(
        st.lists(st.sampled_from(("echo {} \\;", "ls -d {} \\;", "wc -l {} +")), max_size=3)
    )
    action = draw(st.sampled_from(("-exec", "-execdir", "-ok", "-okdir")))
    after = draw(st.lists(st.just("echo {} \\;"), max_size=2))
    steps = [f"-exec {step}" for step in before]
    steps += [f"{action} {' '.join(words)} \\;"]
    steps += [f"-exec {step}" for step in after]
    return Line("find . -name x " + " ".join(steps))


def commands() -> st.SearchStrategy[Line]:
    """The serious commands, each written some way."""
    return st.sampled_from(SERIOUS).flatmap(
        lambda words: st.one_of(written(words).map(Line), indirect(words), through_find(words))
    )


def _listed(inert: str) -> tuple[Callable[[str], str], ...]:
    """The ways to put one command in a list or pipeline with `inert`, which does nothing."""
    return (
        lambda command: f"{inert}; {command}",
        lambda command: f"{inert} && {command}",
        lambda command: f"{inert} || {command}",
        lambda command: f"{inert}\n{command}",
        lambda command: f"{inert} & {command}",
        lambda command: f"{inert} | {command}",
        lambda command: f"{command} | {inert}",
        lambda command: f"{command}; {inert}",
        lambda command: f"{inert} # a comment\n{command}",
    )


# Blocks and substitutions around a command, each taking one line and returning one that runs it.
BLOCKS: tuple[Callable[[str], str], ...] = (
    lambda command: f"( {command} )",
    lambda command: f"{{ {command}; }}",
    lambda command: f"if true; then {command}; fi",
    lambda command: f"for x in a b; do {command}; done",
    lambda command: f"while true; do {command}; done",
    lambda command: f"! {command}",
)
SUBSTITUTIONS: tuple[Callable[[str], str], ...] = (
    lambda command: f"echo $({command})",
    lambda command: f"echo `{command}`",
    lambda command: f'echo "$({command})"',
    lambda command: f"{command} > out.txt 2>&1",
)
# Prefixes of one simple command: an assignment, or a launcher that runs the words after it.
PREFIXES = (
    "A=1", "env -i", "env -u X", "nohup", "nice -n 10", "timeout 5", "time", "command", "exec",
    "setsid", "stdbuf -oL", "systemd-inhibit", "systemd-run --user", "busybox", "chroot x",
    "echo x | xargs", "poetry run", "pdm run", "conda run -n base", "npx --yes", "pnpm exec",
    "npm exec --", "yarn dlx", "bunx", "python3 -m uv run", "python -m pipx run",
)  # fmt: skip
# Wrappers and shells that take the command as one string, and the ways the string is quoted.
STRING_WRAPPERS: tuple[str, ...] = (
    "sh -c {}", "bash -lc {}", "bash -ec {}", "dash -c {}", "watch {}", "watch -n1 {}",
    "flock lock -c {}", "env -S {}", "ssh host {}", "trap {} EXIT", "script -qc {} /dev/null",
    "timeout 5 sh -c {}", "systemd-run --user sh -c {}", "xargs sh -c {}", "eval {}",
)  # fmt: skip
QUOTERS: tuple[Callable[[str], str], ...] = (single, double, escaped)


@st.composite
def wrapped(draw: st.DrawFn) -> str:
    """Return a serious command inside up to three layers of shell syntax, wrappers and quotes."""
    line = draw(commands())
    for _ in range(draw(st.integers(0, 3))):
        layers = ["list", "block", "string", "substitution"] + (["prefix"] if line.simple else [])
        match draw(st.sampled_from(layers)):
            case "list":
                inert = draw(st.sampled_from(INERT))
                line = Line(draw(st.sampled_from(_listed(inert)))(line.text), simple=False)
            case "block":
                line = Line(draw(st.sampled_from(BLOCKS))(line.text), simple=False)
            case "substitution":
                around = [  # backticks do not nest unescaped
                    wrap for wrap in SUBSTITUTIONS if "`" not in wrap("") or "`" not in line.text
                ]
                line = Line(draw(st.sampled_from(around))(line.text), simple=line.simple)
            case "prefix":
                line = Line(f"{draw(st.sampled_from(PREFIXES))} {line.text}")
            case _:
                quoted = draw(st.sampled_from(QUOTERS))(line.text)
                line = Line(draw(st.sampled_from(STRING_WRAPPERS)).format(quoted))
    return line.text


@pytest.mark.parametrize("words", SERIOUS, ids=" ".join)
def test_each_serious_command_is_serious_as_it_stands(words: tuple[str, ...]) -> None:
    assert serious_command(" ".join(words))


# `derandomize` keeps the suite repeatable; the harnesses in fuzz/ explore without a fixed seed.
@settings(max_examples=1500, derandomize=True, database=None, deadline=None)
@given(command=wrapped())
def test_a_serious_command_is_caught_however_it_is_wrapped_and_quoted(command: str) -> None:
    assert serious_command(command), command


@settings(max_examples=300, derandomize=True, database=None, deadline=None)
@given(inert=st.sampled_from(INERT), words=st.sampled_from(SERIOUS))
def test_a_hash_inside_a_word_hides_nothing_after_it(inert: str, words: tuple[str, ...]) -> None:
    assert serious_command(f"{inert}; {' '.join(words)}")
    assert serious_command(f"{inert}\n{' '.join(words)}")


@settings(max_examples=300, derandomize=True, database=None, deadline=None)
@given(text=st.text(max_size=200))
def test_any_text_is_judged_without_an_error(text: str) -> None:
    assert isinstance(serious_command(text), str)
