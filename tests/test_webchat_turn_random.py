"""Whole requests that nobody thought of, answered by the turn in Python and by the one in Rust.

Each is made from a number, so one that fails can be made again: `JARVIS_TURN_SEED` is the first
of them and `JARVIS_TURN_CASES` how many there are.
"""

import os
import random
from typing import TYPE_CHECKING, Any

import pytest
from test_webchat_turn_program import (
    CHAT,
    PLAN,
    RUN,
    SUMMARY,
    Both,
    allows,
    both_sides,
    picture,
    written,
)
from test_webchat_turn_tools import PAGE, STATE, finishes, judged, uses
from webchat_engine import called, said

from jarvis import contract
from jarvis_host.webchat.sandbox import Limits
from jarvis_host.webchat.web_state import WebTurn

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = ["both_sides"]

FIRST = int(os.environ.get("JARVIS_TURN_SEED", "1"))
CASES = int(os.environ.get("JARVIS_TURN_CASES", "16"))
FILES = {"tides.md": "High at noon.\nLow at six.\n", "log/a.txt": "1\n", "page.html": "<p>x</p>\n"}
WORDS = (
    "When is high water?",
    "Write the tides into tides.md.",
    f"Read {PAGE} and change nothing.",
    "Delete the log, then build a page of it 🌊.",
    "Was sagt der Hafen über die Flut?",
)
TEXTS = (
    "High at noon.",
    "",
    f"See {PAGE} and https://other.example/a?b=1 or harbour.invalid.",
    "The key is sk-abcdefghijklmnopqrstuvwxyz012345.",
    "Ebbe um sechs, 潮 at nine 🌊.",
    "tide " * 6000,
)
COMMANDS = (
    "echo High at noon.",
    "cat tides.md nowhere.md",
    "echo 1 >> log/a.txt",
    "exit 3",
    "ls | sort",
    "printf '\\377\\n'",
    "rm -r log",
    "true",
)


class Maker:
    """Makes one request from its number."""

    def __init__(self, number: int) -> None:
        self.any = random.Random(number)  # ruff: ignore[suspicious-non-cryptographic-random-usage] - a test
        self.number, self.calls = number, 0

    def key(self) -> str:
        """The name of a call. The model may give one again."""
        self.calls += self.any.random() < 0.95
        return f"c{self.calls}"

    def result(self) -> dict[str, Any]:
        """What a tool beside the engine says."""
        origin = self.any.choice(["web", "web", "shell", "own", "transcript", "memory", "nowhere"])
        gives: dict[str, Any] = {"ok": True, "text": self.any.choice(TEXTS), "origin": origin}
        match self.any.randrange(5):
            case 0:
                reason = self.any.choice(["failed", "refused", "incomplete", "no such reason"])
                gives |= {"ok": False, "started": self.any.random() < 0.5, "reason": reason}
            case 1:
                gives |= {"web_state": STATE}
            case 2:
                gives |= {"web_state": "{", "uncertain": True, "ok": False}
            case 3:
                del gives["origin"]
            case _:
                pass
        return gives

    def beside(self) -> dict[str, Any]:
        """A call of a tool beside the engine."""
        name = self.any.choice(
            ["web_search", "web_search", "tide_table", "tide_save", "web_read", "browser_act",
             "site_manage", "artifact_update"]
        )  # fmt: skip
        args = {"query": self.any.choice(["tides", "low", "sk-abcdefghijklmnopqrstuvwxyz012345"])}
        if name == "web_read":
            args = {"url": self.any.choice([PAGE, "https://other.example/a?b=1", "1"])}
        gives = self.result()
        if name == "browser_act":
            # What the page said of words is known to a whole process, so each request has its own.
            args = {"text": f"{self.any.choice(['a heron', 'a tide'])} {self.number}"}
            gives["typed"] = self.any.choice(["words", "password", "x"])
        return uses(name, key=self.key(), gives=gives, **args)

    def own(self) -> dict[str, Any]:
        """A call of a tool of the engine's own, or of none."""
        path = self.any.choice([*FILES, "new.md", "../out", "/workspace/tides.md", "secret.key"])
        name, args = self.any.choice(
            [
                ("run_command", {"command": self.any.choice(COMMANDS)}),
                ("run_command", {"command": self.any.choice(COMMANDS)}),
                ("read_file", {"path": path}),
                ("write_file", {"path": path, "content": self.any.choice(TEXTS[:5])}),
                ("write_file", {"path": path, "mode": "edit", "find": "noon", "content": "one"}),
                ("list_files", {"path": self.any.choice([".", "log", "nowhere"])}),
                ("search_files", {"pattern": self.any.choice(["noon", "(", "[0-9]"])}),
                ("todo_write", PLAN),
                ("no_such_tool", {"a": 1}),
                ("read_file", {}),
            ]
        )
        return called(name, self.key(), **args)

    def answer(self) -> dict[str, Any]:
        """An answer with one call to three."""
        count = self.any.choice([1, 1, 1, 2, 3])
        first, *more = [self.any.choice([self.beside, self.own])() for _ in range(count)]
        first["tool_calls"] += [call for one in more for call in one["tool_calls"]]
        if self.any.random() < 0.2:
            first["content"] = "I look it up."
        return first

    def request(self) -> tuple[list[Any], dict[str, Any]]:
        """The answers of the model, and what is asked for."""
        answers = [self.answer() for _ in range(self.any.randrange(1, 6))]
        is_owner = self.any.random() < 0.5
        more: dict[str, Any] = {
            "words": self.any.choice(WORDS),
            "place": written(FILES, settings=self.any.choice(["", '[files]\ndeny = ["*.key"]\n'])),
            "scope": allows(self.any.choice(["CHANGE", "CHANGE", "READ", "x"])),
            "judges": self.judges(),
            "turn": lambda: WebTurn(run_id=RUN, web_owner=is_owner),
            "effort": self.any.choice(["", "low", "high"]),
            "session": self.any.choice([CHAT, CHAT, ""]),
        }
        if self.any.random() < 0.3:
            more["adds"] = {self.any.randrange(1, 4): "I mean at night, in metres."}
        if self.any.random() < 0.2:
            # Without a chat Python keeps the picture, though no transcript names it.
            more |= {"vision": True, "pictures": [picture()], "session": CHAT}
        if self.any.random() < 0.3:
            more["history"] = [
                {"role": "user", "content": "And the pier?"},
                {"role": "assistant", "content": f"See {PAGE}."},
            ]
            if self.any.random() < 0.5:
                more["turn"] = lambda: WebTurn(
                    run_id=RUN, web_owner=is_owner, prior_summary=SUMMARY, previous=STATE
                )
        return [*answers, *[said("At noon.")] * 8], more

    def judges(self) -> Callable[[str], dict[str, Any]]:
        """What the model says of what goes to the web: always the same of the same."""
        verdict = self.any.choice(["allow", "allow", next(iter(contract.filters())), "x"])
        return lambda _asked: judged(verdict)[0]

    def limits(self) -> Limits | None:
        """Now and then narrow ones."""
        if self.any.random() < 0.7:
            return None
        chat = {"max_lookups": self.any.randrange(1, 4), "max_tool_calls": self.any.randrange(2, 9)}
        return Limits(chat, {})


@pytest.mark.parametrize("number", range(FIRST, FIRST + CASES))
def test_a_request_that_nobody_thought_of_goes_the_same_way(both: Both, number: int) -> None:
    maker = Maker(number)
    both.has_filters, both.limits = True, maker.limits()
    finishes(both, notes=maker.any.choice([[], ["The page was built."]]))
    answers, more = maker.request()
    assert both.ask(*answers, loose=True, **more).ended
