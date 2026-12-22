"""The requests in `contracts/cases/agent`, which the Rust engine answers as well."""

import json
from itertools import count
from pathlib import Path
from typing import Any

import pytest

from jarvis.agent import Agent, Hooks, Limits
from jarvis.agent.constants import STOPPED_REPLY
from jarvis.audit import AuditLog
from jarvis.noaction import no_action_operation
from jarvis.operations import (
    Operation,
    Registry,
    Result,
    UncertainOutcomeError,
)
from jarvis.policy import Origin
from jarvis.todos import TodoList
from jarvis.todos import operation as todo_operation

type Json = dict[str, Any]

FOLDER = Path("contracts/cases/agent")
FILES = ("allowance.json", "answers.json", "refusals.json", "repeats.json", "steering.json")
CASES = [
    pytest.param(case, id=f"{name}: {case['name']}")
    for name in FILES
    for case in json.loads((FOLDER / name).read_text(encoding="utf-8"))
]
# The tools a case can name: whether each acts, and where its words come from.
TOOLS = {
    "look_up": (False, Origin.WEB),
    "read_note": (False, Origin.FILE),
    "about": (False, Origin.TOOL_STATUS),
    "save": (True, Origin.TOOL_STATUS),
    "send": (True, Origin.TOOL_STATUS),
}


class Played:
    """One case, with its scripted model and tools and what came of it."""

    def __init__(self, case: Json) -> None:
        super().__init__()
        self.replies = iter(case["model"])
        self.results = iter(case["results"])
        self.numbers = count()
        self.ran: list[str] = []
        self.read: list[Json] = []
        self.asked: list[tuple[int, list[str]]] = []
        self.steers: list[str] = []
        self.stopped = False
        offered = [self._tool(name) for name in case["tools"] if name in TOOLS]
        if "todo_write" in case["tools"]:
            offered.append(todo_operation(TodoList()))
        limits = Limits(**case.get("limits", {}))
        registry = Registry([*offered, no_action_operation()])
        self.agent = Agent(self, registry, "system", AuditLog(None), {}, limits=limits)
        hooks = Hooks(steer=self._steer, cancelled=lambda: self.stopped)
        self.answer = self.agent.handle(case["request"], hooks)

    def _steer(self) -> list[str]:
        words, self.steers = self.steers, []
        return words

    def _tool(self, name: str) -> Operation:
        acts, origin = TOOLS[name]

        def run(_args: Json) -> Result:
            self.ran.append(name)
            result = next(self.results)
            self.steers += [result["steer"]] if "steer" in result else []
            self.stopped |= result.get("stop", False)
            if result.get("uncertain"):
                raise UncertainOutcomeError(result["text"])
            ok = result.get("ok", True)
            acted = not ok and result.get("started", True)
            return Result(result["text"], origin, ok=ok, acted=acted)

        text = {"type": "string", "maxLength": 2000}
        parameters = {
            "type": "object",
            "properties": {"target": text, "text": text},
            "required": ["target"],
            "additionalProperties": False,
        }
        return Operation(
            name, name, parameters, run, side_effect=acts, verbatim=frozenset({"text"})
        )

    def chat(self, messages: list[Json], tools: list[Json], **how: object) -> Json:
        """Give the next scripted reply, as the model server would."""
        self.asked.append((len(tools), sorted(how)))
        self.read = [dict(m) for m in messages]
        reply = next(self.replies, "Out of replies.")
        if isinstance(reply, str):
            return {"role": "assistant", "content": reply}
        if "cut" in reply:
            return {"role": "assistant", "content": reply["cut"], "finish_reason": "length"}
        calls = [
            {
                "id": f"c{next(self.numbers)}",
                "type": "function",
                "function": {"name": call["call"], "arguments": json.dumps(call["args"])},
            }
            for call in reply.get("calls", [reply])
        ]
        return {"role": "assistant", "content": "", "tool_calls": calls}

    @staticmethod
    def is_loaded() -> bool:
        """Say that the model is ready."""
        return True

    def missed(self, expected: Json) -> list[str]:
        """Return what the case expects and did not get."""
        turn = self.agent.memory.turns[-1] if self.agent.memory.turns else None
        texts = [str(m.get("content")) for m in self.read]
        # A stopped request ends without words, or with what it had done.
        stopped = not self.answer or self.answer.startswith(STOPPED_REPLY)
        got = {
            "ran": self.ran,
            "answer": self.answer,
            "outside": bool(turn and turn.outside),
            "kept": turn.request if turn else "",
            "outcome": "stopped" if stopped else "completed",
        }
        # The reasons of a refusal are the engine's own words. What did not run is in `ran`.
        unknown = expected.keys() - got.keys() - {"refused", "unsaid", "tells"}
        assert not unknown, unknown
        wrong = [
            f"{key}: wanted {want!r}, got {got[key]!r}"
            for key, want in expected.items()
            if key in got and got[key] != want
        ]
        if (unsaid := expected.get("unsaid")) and unsaid in self.answer:
            wrong.append(f"said {self.answer!r}")
        wrong += [
            f"the model never read {want!r}"
            for want in expected.get("tells", [])
            if not any(want in text for text in texts)
        ]
        return wrong


@pytest.mark.parametrize("case", CASES)
def test_a_shared_request_ends_as_agreed(case: Json) -> None:
    """Hold the Python agent to the shared answer, or to the one it is known to give instead."""
    expected = case["expect"] | case.get("python", {}).get("expect", {})
    assert not Played(case).missed(expected)


def test_every_shared_request_is_run() -> None:
    """A new file of requests has to be named here and in the engine's own test."""
    assert sorted(file.name for file in FOLDER.iterdir()) == sorted(FILES)
