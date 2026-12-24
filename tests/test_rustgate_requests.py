"""Whole requests of the voice agent, the same with Python's gate and with Rust's (ADR 0086).

The agent is built as the voice service builds it, with all its tools: their descriptions, checks
and `prepare` steps are the real ones, and only what they would do is left out. A made-up model
calls them, with random arguments, on requests of every kind. What the user hears, what the model
reads, the audit log and what ran have to be the same. Needs `JARVIS_TOOLS_PROGRAM`.
"""

from __future__ import annotations

import json
import random
import re
from collections import Counter
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import rust_reports
from test_agent import ScriptedModel

from jarvis import paths
from jarvis.agent import Agent, Hooks
from jarvis.audit import AuditLog
from jarvis.config import AgentConfig, AudioConfig, BoundariesConfig, Config, SpotifyConfig
from jarvis.config_tools import ToolsConfig
from jarvis.operations import Operation, Result
from jarvis.policy import Origin
from jarvis.ratelimit import ActionRate
from jarvis.secretfile import ensure_api_key
from jarvis_host.activity import VOICE_VIA
from jarvis_host.app import build, strata_key_file
from jarvis_host.rustgate import RustGate

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from jarvis.agent import Limits
    from jarvis.operations import Registry

    type Json = dict[str, Any]

pytestmark = pytest.mark.skipif(not rust_reports.PROGRAM, reason="needs the program")

REQUESTS, CALLS_EACH = 250, 4
FILES = ("notes.txt", "plans/tea.md", "~/Documents/notes.txt", "~/Jarvis/shop/a.md")
WORDS = (*FILES, "overwrite", "shut down", "mute", "30", "open", "firefox", "remember", "tea at 5")
WORDS += (
    "green door",
    "\u05d3\u05dc\u05ea \u05d9\u05e8\u05d5\u05e7\u05d4",
    "jazz",
    "terminal",
    "do",
    "1",
)
ORIGINS = (Origin.WEB, Origin.FILE, Origin.SHELL, Origin.PROCESS, Origin.SPOTIFY, Origin.TRANSCRIPT)
_MOVES = re.compile(r"\d{4}-\d\d-\d\d[T ][\d:.]+(?:[+-]\d\d:\d\d)?|\d+(?:\.\d+)? ?m?s\b")


class Maker:
    """Makes the same requests for the same seed."""

    def __init__(self, seed: int) -> None:
        super().__init__()
        self.random = random.Random(seed)  # ruff: ignore[suspicious-non-cryptographic-random-usage]

    def text(self, most: int = 4) -> str:
        return " ".join(self.random.choices(WORDS, k=self.random.randint(1, most)))

    def value(self, spec: Json) -> object:
        """Return an argument that mostly fits its schema."""
        pick = self.random.choice
        if "enum" in spec:
            return pick(spec["enum"])
        match spec.get("type"):
            case "integer" | "number":
                low, high = spec.get("minimum", 0), spec.get("maximum", 40)
                return min(max(pick((1, 2, 30, -10)), low), high)
            case "boolean":
                return self.random.random() < 0.5
            case "array":
                items = spec.get("items", {})
                return [self.value(items) for _ in range(max(1, spec.get("minItems", 1)))]
            case "object":
                return {key: self.value(one) for key, one in spec.get("properties", {}).items()}
            case _:
                return self.text(2)[: spec.get("maxLength", 60)]

    def call(self, op: Operation) -> Json:
        needed = op.parameters.get("required", [])
        args = {
            key: self.value(spec)
            for key, spec in op.parameters.get("properties", {}).items()
            if key in needed or self.random.random() < 0.4
        }
        if "path" in args:
            args["path"] = self.random.choice(FILES)
        function = {"name": op.name, "arguments": json.dumps(args)}
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": f"c{self.random.random()}", "type": "function", "function": function}
            ],
        }


def _stubbed(op: Operation, ran: list[object], results: Callable[[], Result]) -> Operation:
    """Return the operation as it is but for what it does."""

    def run(args: Json) -> Result:
        ran.append((op.name, json.dumps(args, default=str, sort_keys=True)))
        return Result("Done.", acted=True) if op.side_effect else results()

    return replace(op, run=run, slow=False)


def _agent(
    gate: RustGate | None, made: Callable[..., Agent], monkeypatch: pytest.MonkeyPatch
) -> Agent:
    """Return the voice service's agent, which `made` makes from what the service gives it."""
    config = Config(
        agent=AgentConfig(engine="python"),
        spotify=SpotifyConfig(client_id="id"),
        audio=AudioConfig(listen_to_pc=True),
        boundaries=BoundariesConfig(classes={"weather": "deny", "remember": "deny"}),
        tools=ToolsConfig.without_program().model_copy(
            update={"gate": "rust" if gate else "python"}
        ),
    )
    monkeypatch.setattr("jarvis_host.rustgate.decides", lambda _tools: gate)
    monkeypatch.setattr("jarvis_host.enginechoice.Agent", made)
    return build(config, via=VOICE_VIA).agent


class Voice:
    """The voice agent with one gate, its tools stubbed, and all that came of its requests."""

    def __init__(self, seed: int, gate: RustGate | None, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__()
        self.maker, self.gate = Maker(seed), gate
        self.audit, self.model, self.now = AuditLog(None), ScriptedModel([]), 0.0
        self.actions = ActionRate(None, clock=lambda: self.now)
        self.ran, self.seen, self.said = list[object](), list[object](), list[str]()
        self.offered: list[Operation] = []
        self.granted = False
        self.agent = _agent(gate, self._made, monkeypatch)
        self.agent.forget()  # the conversation that the run before kept
        self.audit.events.clear()  # what making the agent said, before any request
        self.acting = [op for op in self.offered if op.side_effect]
        assert self.acting

    def _made(
        self,
        _model: object,
        registry: Registry,
        prompt: str,
        _audit: object,
        classes: Mapping[str, str],
        *,
        limits: Limits,
        **more: Any,  # ruff: ignore[any-type] - passed on
    ) -> Agent:
        """Return the agent with all it was to have but the model, what tools do and the log."""
        found = (registry.get(name) for name in registry.names() if name != "no_action")
        ops = [op for op in found if op is not None]
        self.offered = [op for op in ops if op.name != "switch_model"]
        stubbed = registry.with_replaced(_stubbed(op, self.ran, self._looked_up) for op in ops)
        assert stubbed.decides is self.gate
        own: Any = {
            "limits": replace(limits, tools="all"),
            "actions": self.actions,
            "audio_authorized": lambda _at: self.granted,
            "modes": None,  # it stays in the one it starts in
        }
        return Agent(self.model, stubbed, prompt, self.audit, classes, **(more | own))

    def _looked_up(self) -> Result:
        origin = self.maker.random.choice(ORIGINS)
        return Result(self.maker.text(8), origin=origin)

    def ask(self) -> None:
        """Make one request of a random kind, with a few random calls."""
        chance = self.maker.random
        few = [chance.choice(self.acting if n % 2 else self.offered) for n in range(CALLS_EACH)]
        done = {"role": "assistant", "content": "Done."}
        self.model.replies, self.model.seen = [*map(self.maker.call, few), *[done] * 6], []
        self.now += 1000  # so that each request has its own count
        self.actions.limit = chance.choice((1, 30, 30))
        self.granted = chance.random() < 0.5
        how = chance.choice(("owner", "owner", "owner", "heard", "job", "note"))
        origin = Origin.PC_AUDIO if how == "heard" else Origin.OWNER_SPEECH
        hooks = Hooks(pc_overlap=chance.random() < 0.2)
        noted = "timed_out" if how == "note" else ""
        handle = partial(self.agent.handle, scheduled=how == "job", noted=noted)
        paths.select_profile(paths.SANDBOX if chance.random() < 0.2 else paths.LIVE)
        try:
            self.said.append(handle(self.maker.text(6), hooks, origin))
        finally:
            paths.select_profile(paths.LIVE)
        # A plain command, such as "mute", asks no model.
        self.seen += [[m for m in asked if m["role"] == "tool"] for asked in self.model.seen[-1:]]

    def told(self) -> Json:
        """Return what came of all, as text with nothing in it that tells the time."""
        new = {"ts", "session", "request_id", "seconds"}  # in every run
        lines = [{k: v for k, v in one.items() if k not in new} for one in self.audit.events]
        told = {"said": self.said, "seen": self.seen, "ran": self.ran, "audit": lines}
        return {key: _MOVES.sub("·", json.dumps(all_, default=str)) for key, all_ in told.items()}


def _answers(seed: int, gate: RustGate | None, monkeypatch: pytest.MonkeyPatch) -> Json:
    voice = Voice(seed, gate, monkeypatch)
    for number in range(REQUESTS):
        voice.ask()
        if number % 5 == 0:
            voice.agent.forget()
    return voice.told()


@pytest.mark.timeout(120)  # 250 requests on each side, which a busy computer needs over 30 s for
@pytest.mark.parametrize("seed", [1, 2])
def test_random_requests_of_the_voice_agent_go_the_same_with_each_gate(
    seed: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    ensure_api_key(strata_key_file())
    python = _answers(seed, None, monkeypatch)
    gate = RustGate(Path(rust_reports.PROGRAM))
    try:
        rust = _answers(seed, gate, monkeypatch)
    finally:
        gate.close()
    for part, ours in python.items():
        at = next((n for n, (a, b) in enumerate(zip(ours, rust[part], strict=False)) if a != b), 0)
        around = slice(max(0, at - 300), at + 300)  # a whole one is a megabyte
        assert rust[part][around] == ours[around], part
        assert rust[part] == ours, part
    lines: list[Json] = json.loads(python["audit"])
    met = Counter(str(line.get("reason", line["event"])) for line in lines)
    # Each rule that such a request can meet, and what an operation refuses itself. A tool that is
    # switched off is not even offered.
    for reason in (
        *("class safe", "not grounded in the owner's words", "after outside text"),
        *("heard without the owner's grant", "action_limit", "tool_failed", "tool_result"),
        *("serious, heard in PC audio", "volume, heard in PC audio"),
        *("serious, scheduled", "serious, PC audio just played"),
    ):
        assert met[reason], f"{reason} was never met: {met}"
