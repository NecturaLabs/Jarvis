"""Requests of the voice service answered by both programs, each in a home of its own.

Both are driven by the same hooks (`voice_talk.py`), and all that a request leaves is compared:
what the hooks were told and in which order, what the model was sent, the audit log, the transcript
and the files.
"""

import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ask_sides import WAIT_S, Answer, Side, nothing, serving, settings_of
from frozen_agent import sent

from jarvis import contract

if TYPE_CHECKING:
    from collections.abc import Callable

# Of sessions: in the list of earlier ones, and as files.
_NAMES = re.compile(r"\[[0-9a-f]{6}\]|(?<=/)\d{8}-\d{6}-[0-9a-f]{6}(?=\.jsonl)")
# The tools that ask another computer. With an address, only one of this computer may be named.
GOES_OUT = frozenset(
    name
    for group in ("web", "music", "browser")
    for name in contract.operations(group)["operations"]
) | {"weather"}


def _first(file: Path) -> str:
    return json.loads(file.read_text(encoding="utf-8").splitlines()[0])["timestamp"]


def _unnamed(value: object) -> object:
    return json.loads(_NAMES.sub("[<name>]", json.dumps(value)))


def _in_order(told: list[list[Any]]) -> list[list[Any]]:
    """What the hooks were told, with one order for two things that may come in either.

    The stand-in's answer is whole as soon as it begins, so that it begins may be told just before
    or just after it was noted.
    """
    told = list(told)
    for at in range(len(told) - 1):
        if told[at] == ["answering"] and told[at + 1][:2] == ["row", "model_call"]:
            told[at : at + 2] = told[at + 1], told[at]
    return told


DRIVER = Path(__file__).with_name("voice_talk.py")


@dataclass
class Spoke:
    """What a talk left."""

    side: Side
    came: list[dict[str, Any]]
    asked: list[dict[str, Any]]
    err: str

    def _sessions(self) -> list[Path]:
        """The transcripts, the oldest first: their names say nothing of that."""
        found = (self.side.state / "transcripts").glob("*.jsonl")
        return sorted(found, key=_first)

    def all(self) -> dict[str, object]:
        """All of it, as the other program must leave it too."""
        clean = self.side.clean
        return {
            "replies": clean([one["reply"] for one in self.came if "reply" in one]),
            "read ahead": [one["reads"] for one in self.came if "reads" in one],
            "downloaded": [one["downloaded"] for one in self.came if "downloaded" in one],
            "seen": [one["seen"] for one in self.came if "seen" in one],
            "told": clean([_in_order(one["told"]) for one in self.came if "told" in one]),
            "asked": _unnamed(clean(sent(self.asked))),
            "audit": self.side.audit(),
            "transcript": [_unnamed(self.side.lines(file)) for file in self._sessions()],
            "files": self.side.files(),
            "conversation": self._conversation(),
        }

    def _conversation(self) -> object:
        """The file of the conversation, without what only the old chat window needed in it."""
        file = self.side.state / "conversation.json"
        if not file.exists():
            return None
        read = json.loads(file.read_text(encoding="utf-8"))
        for name in ("budgets", "views"):
            del read[name]
        del read["saved_at"]
        read["revision"], read["era"] = len(read["revision"]), len(read["era"])
        for turn in read["turns"]:
            # Times, one of them of the process that wrote it, and a name of the program's own.
            turn["when"] = turn["when"] > 0
            del turn["at"], turn["uid"]
        return _unnamed(self.side.clean(read))


@dataclass
class Talk:
    """Requests that come one after the other, and the model's answers to them."""

    asks: list[dict[str, Any]]
    answers: list[Answer] = field(default_factory=list["Answer"])
    settings: str = ""
    before: Callable[[Side], object] = nothing
    loaded: str = "loaded"

    def __post_init__(self) -> None:
        """Refuse a talk whose tools would reach another computer: a test never does."""
        made = [
            call
            for answer in self.answers
            if isinstance(answer, dict)
            for call in answer.get("tool_calls", ())
        ]
        for call in made:
            name, args = call["function"]["name"], json.loads(call["function"]["arguments"])
            own = str(args.get("url", "")).startswith("http://127.0.0.1:")
            assert name not in GOES_OUT or own, f"{name} would leave this computer"

    def with_program(self, program: str, root: Path, checkout: Path) -> Spoke:
        """Have one program answer."""
        side = Side(root / program, checkout)
        chosen = settings_of(self.settings).replace("[agent]", f'[agent]\nprogram = "{program}"', 1)
        with serving(self.answers, self.loaded) as model:
            side.make(chosen, model.server_port, self.before)
            asks = side.root / "asks.json"
            asks.write_text(json.dumps(self.asks), encoding="utf-8")
            done = subprocess.run(
                [sys.executable, "-P", str(DRIVER), str(asks)],
                env=side.env,
                cwd=side.root / "home",
                capture_output=True,
                timeout=WAIT_S * 2,
                check=False,
            )
        asks.unlink()
        assert done.returncode == 0, done.stderr.decode()[-3000:]
        return Spoke(side, json.loads(done.stdout), model.asked, done.stderr.decode())

    def both(self, root: Path, checkout: Path) -> tuple[Spoke, Spoke]:
        """Have both answer: Python first."""
        mine = self.with_program("python", root, checkout)
        return mine, self.with_program("rust", root, checkout)
