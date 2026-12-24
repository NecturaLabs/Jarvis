"""The requests in `contracts/cases/agent`, asked of the agent of the PC.

The engine's own test `the_shared_requests_end_as_agreed` holds the engine to the same ends.
"""

import json
import re
from itertools import count
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from agent_words import STOPPED, STOPPED_REPLY
from rust_agent import Agent, Limits

from jarvis.audit import AuditLog
from jarvis.hooks import Hooks, Steer
from jarvis.model import Delta
from jarvis.noaction import no_action_operation
from jarvis.operations import (
    Operation,
    Registry,
    Result,
    Sound,
    UncertainOutcomeError,
)
from jarvis.policy import Origin
from jarvis.speechlang import STATUS_LINES
from jarvis.todos import TodoList
from jarvis.todos import operation as todo_operation
from jarvis_host.session import Session

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

type Json = dict[str, Any]

FOLDER = Path("contracts/cases/agent")
FILES = (
    "allowance.json",
    "answers.json",
    "effects.json",
    "heard.json",
    "languages.json",
    "looking.json",
    "refusals.json",
    "repeats.json",
    "speech.json",
    "steering.json",
    "working.json",
)
# Words that somebody writes while a request runs, which only a window sends. The test of the engine
# `the_shared_requests_end_as_agreed` has every case.
WRITTEN = frozenset(
    {
        "words added after the page count",
        "more words heard there join the request that began there",
        "once the user takes it over, what was heard names no target",
        "the user's words name the target of a request that they took over",
        "words that were written are not misheard",
        "words added while it works name a target",
        "added words reach the model before its next step",
        "words added during the last look-up come before the answer",
        "words added after the last look-up get look-ups of their own",
    }
)
CASES = [
    pytest.param(case, id=f"{name}: {case['name']}")
    for name in FILES
    for case in json.loads((FOLDER / name).read_text(encoding="utf-8"))
    if case["name"] not in WRITTEN
]
# The tools a case can name: whether each acts, and where its words come from.
TOOLS = {
    "look_up": (False, Origin.WEB),
    "read_note": (False, Origin.FILE),
    "about": (False, Origin.TOOL_STATUS),
    "save": (True, Origin.TOOL_STATUS),
    "send": (True, Origin.TOOL_STATUS),
    "glance": (False, Origin.WEB),
    "sing": (True, Origin.TOOL_STATUS),
    "stay_quiet": (False, Origin.TOOL_STATUS),
    "open_app": (True, Origin.TOOL_STATUS),
    "pc_power": (True, Origin.TOOL_STATUS),
    "pc_volume": (True, Origin.TOOL_STATUS),
    "time_now": (False, Origin.TOOL_STATUS),
}


def _parts(text: str) -> list[str]:
    """Return `text` in the parts a model could write it in: words with the space before them."""
    return re.findall(r"\s*\S+", text)


def _deltas(message: Json) -> Iterator[Delta]:
    """Return the parts of a reply before it is whole."""
    for part in _parts(message["content"]):
        yield Delta(text=part)
    for index, call in enumerate(message.get("tool_calls", [])):
        function = call["function"]
        yield Delta(call=index, name=function["name"])
        for part in _parts(function["arguments"]):
            yield Delta(call=index, arguments=part)


class Played:
    """One case, with its scripted model and tools and what came of it."""

    def __init__(self, case: Json, folder: Path) -> None:
        super().__init__()
        self.case = case
        self.replies = iter(case["model"])
        self.results = iter(case["results"])
        self.numbers = count()
        self.ran: list[str] = []
        self.read: list[Json] = []
        self.asked: list[tuple[int, list[str]]] = []
        self.steers: list[Steer] = []
        self.after: Json | None = None
        self.stopped = False
        offered = [self._tool(name) for name in case["tools"] if name in TOOLS]
        if "todo_write" in case["tools"]:
            offered.append(todo_operation(TodoList()))
        limits = Limits(**case.get("limits", {}))
        registry = Registry([*offered, no_action_operation()])
        self.agent = Agent(
            self,
            registry,
            "system",
            AuditLog(None),
            {},
            limits=limits,
            pc_audio_source="the speakers",
            audio_authorized=lambda _at: bool(case.get("granted")),
            language=lambda: "es" if "status" in case else "",
            shared=Session(folder / "chat.json", "voice") if case.get("hears") else None,
        )
        self.said: list[str] = []
        self.hushed = False
        self.lines: list[str] = []
        self.quiet = False
        hooks = Hooks(
            steer=self._steer,
            cancelled=lambda: self.stopped,
            speak=self.said.append if case.get("speaks") else None,
            hush=self._hush,
            steering=lambda: bool(self.steers) and bool(case.get("speaks")),
            until_heard=self._until_heard,
            narrate=lambda line: self.lines.append(line) is None,
            quiet=self._stay_quiet,
            play=lambda _sound: None,
        )
        origin = Origin(case.get("from", Origin.OWNER_SPEECH))
        self.answer = self.agent.handle(case["request"], hooks, origin)

    def _until_heard(self) -> bool:
        after, self.after = self.after, None
        if after is not None:
            self.steers.append(Steer(after["steer"], heard=after["heard"]))
        return after is not None

    def _steer(self) -> list[Steer]:
        words, self.steers = self.steers, []
        return words

    def _hush(self) -> None:
        self.hushed = True

    def _stay_quiet(self) -> None:
        self.quiet = True

    def _tool(self, name: str) -> Operation:
        acts, origin = TOOLS[name]

        def run(args: Json) -> Result:
            self.ran.append(name)
            # Look-ups side by side run in no order, so their results say whose they are.
            named = [r for r in self.case["results"] if r.get("for") == args["target"]]
            result = named[0] if named else next(self.results)
            if "steer" in result:
                whose = Origin(result.get("origin", Origin.OWNER_SPEECH))
                self.steers.append(Steer(result["steer"], whose))
            self.stopped |= result.get("stop", False)
            if result.get("uncertain"):
                raise UncertainOutcomeError(result["text"])
            ok = result.get("ok", True)
            acted = not ok and result.get("started", True)
            return Result(
                result["text"],
                origin,
                ok=ok,
                acted=acted,
                quiet=result.get("quiet", False),
                sound=Sound(b"", 8000) if result.get("sound") else None,
            )

        text = {"type": "string", "maxLength": 2000}
        parameters = {
            "type": "object",
            "properties": {"target": text, "text": text},
            "required": ["target"],
            "additionalProperties": False,
        }
        return Operation(
            name,
            name,
            parameters,
            run,
            side_effect=acts,
            verbatim=frozenset({"text"}),
            narrated=name == "glance",
            concurrent=name == "glance",
        )

    def chat(
        self,
        messages: list[Json],
        tools: list[Json],
        *,
        on_delta: Callable[[Delta], None] | None = None,
        **how: object,
    ) -> Json:
        """Give the next scripted reply, as the model server would."""
        self.asked.append((len(tools), sorted(how)))
        self.read = [dict(m) for m in messages]
        reply = next(self.replies, "Out of replies.")
        if on_delta is not None and isinstance(reply, dict) and "stopped" in reply:
            for part in _parts(reply["stopped"]):
                on_delta(Delta(text=part))
            self.stopped = True
            on_delta(Delta(text="."))
        if on_delta is not None and isinstance(reply, dict) and "over" in reply:
            for part in _parts(reply["over"]):
                on_delta(Delta(text=part))
            self.steers.append(Steer(reply["steer"], heard=reply["heard"]))
            on_delta(Delta(text="."))
        self.after = reply.get("after") if isinstance(reply, dict) else None
        message = self._message(reply)
        if on_delta is not None:
            for delta in _deltas(message):
                on_delta(delta)
        return message

    def _message(self, reply: str | Json) -> Json:
        if isinstance(reply, str):
            return {"role": "assistant", "content": reply}
        if "calls" not in reply and "call" not in reply and "text" in reply:
            return {"role": "assistant", "content": reply["text"]}
        if "cut" in reply:
            cut = {"role": "assistant", "content": reply["cut"], "finish_reason": "length"}
            if "call" not in reply:
                return cut
            args = json.dumps({"reply": reply["cut"]}).removesuffix('"}')
            call = {"name": reply["call"], "arguments": args}
            return cut | {
                "content": "",
                "tool_calls": [{"id": "c0", "type": "function", "function": call}],
            }
        calls = [
            {
                "id": f"c{next(self.numbers)}",
                "type": "function",
                "function": {"name": call["call"], "arguments": json.dumps(call["args"])},
            }
            for call in reply.get("calls", [reply])
        ]
        return {"role": "assistant", "content": reply.get("text", ""), "tool_calls": calls}

    @staticmethod
    def is_loaded() -> bool:
        """Say that the model is ready."""
        return True

    def missed(self, expected: Json) -> list[str]:
        """Return what the case expects and did not get."""
        turn = self.agent.memory.turns[-1] if self.agent.memory.turns else None
        texts = [str(m.get("content")) for m in self.read]
        # A stopped request ends without words, with what it had done or with what was said of it.
        said = self.stopped and bool(self.said) and self.answer == " ".join(self.said)
        stopped = said or not self.answer or self.answer.startswith(STOPPED_REPLY)
        got = {
            "ran": self.ran,
            "answer": self.answer,
            "outside": bool(turn and turn.outside),
            "kept": turn.request if turn else "",
            "reply": turn.reply.removesuffix(STOPPED).strip() if turn else "",
            "said": self.said,
            "hushed": self.hushed,
            "lines": self.lines,
            "quiet": self.quiet,
            "outcome": "stopped" if stopped else "completed",
        }
        # The reasons of a refusal are the engine's own words. What did not run is in `ran`.
        unknown = expected.keys() - got.keys() - {"refused", "unsaid", "tells", "untold", "order"}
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
        results = [str(m["content"]) for m in self.read if m["role"] == "tool"]
        wrong += [
            f"wanted {want!r} in {text!r}"
            for want, text in zip(expected.get("order", []), results, strict=False)
            if want not in text
        ]
        wrong += [
            f"the model read {kept!r}"
            for kept in expected.get("untold", [])
            if any(kept in text for text in texts)
        ]
        return wrong


@pytest.mark.parametrize("case", CASES)
def test_a_shared_request_ends_as_agreed(case: Json, tmp_path: Path) -> None:
    # The voice on the PC lets a file name no target.
    expected = case["expect"] | case.get("strict", {}).get("expect", {})
    assert case.get("status", STATUS_LINES["es"]) == STATUS_LINES["es"]
    assert not Played(case, tmp_path).missed(expected)


def test_every_shared_request_is_run() -> None:
    """A new file of requests has to be named here and in the engine's own test."""
    assert sorted(file.name for file in FOLDER.iterdir()) == sorted(FILES)
