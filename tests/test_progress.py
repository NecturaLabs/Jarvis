# SPDX-FileCopyrightText: 2026 Jarvis contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""While the model writes, the window hears how it goes, so long thinking never looks stalled."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, override

from scripted_model import call
from test_agent import Clock, Counter, ScriptedModel

from jarvis.agent import Agent, Hooks, Progress
from jarvis.audit import AuditLog
from jarvis.model import Delta
from jarvis.operations import Registry
from jarvis_host.activity import Doing, progress_label, progress_parts
from jarvis_host.app import no_action_operation
from jarvis_host.cli.frontends import PACE_EVERY_S, Pace

if TYPE_CHECKING:
    from collections.abc import Callable


class _Ticking(ScriptedModel):
    """A streaming model whose clock moves a second with every piece it sends."""

    clock: Clock | None = None

    @override
    def chat(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], **kw: Any
    ) -> dict[str, Any]:
        on_delta: Callable[[Delta], None] | None = kw.get("on_delta")
        if on_delta is not None and self.clock is not None:
            for _ in range(4):  # thinking first, 35 characters each
                self.clock.now += 1.0
                on_delta(Delta(thinking=True, thought=35))
            kw = {**kw, "on_delta": _ticked(on_delta, self.clock)}
        return super().chat(messages, tools, **kw)


def _ticked(feed: Callable[[Delta], None], clock: Clock) -> Callable[[Delta], None]:
    def tick(piece: Delta) -> None:
        clock.now += 1.0
        feed(piece)

    return tick


def _reply(text: str) -> dict[str, Any]:
    return {"role": "assistant", "content": text}


def test_the_window_hears_the_thinking_and_the_reply_as_they_are_written() -> None:
    clock = Clock()
    model = _Ticking([_reply("All done, the board draws its marks now.")])
    model.clock = clock
    agent = Agent(
        model,
        Registry([no_action_operation()]),
        "system",
        AuditLog(None),
        {},
        clock=clock,
    )
    heard: list[Progress] = []

    agent.handle(
        "fix the board",
        Hooks(draft=lambda _t: None, progress=heard.append),
    )

    assert heard[0].doing == "thinking"
    assert heard[-1].doing == "reply"
    assert [p.tokens for p in heard] == sorted(p.tokens for p in heard)
    assert heard[-1].tokens >= 40  # 140 characters of thinking alone
    assert heard[-1].rate > 0


def test_progress_says_which_step_the_request_is_on_and_its_last_action() -> None:
    """Regression: a 331 s request showed only a label that did not change between its 15 steps."""
    clock = Clock()
    model = _Ticking(
        [
            call("make", {"q": "game.js"}, "c1"),
            call("make", {"q": "style.css"}, "c2"),
            _reply("Both files are ready."),
        ]
    )
    model.clock = clock
    ops = [Counter().op("make", spoken="Created a file.")]
    agent = Agent(
        model, Registry([*ops, no_action_operation()]), "system", AuditLog(None), {}, clock=clock
    )
    heard: list[Progress] = []

    agent.handle("go", Hooks(progress=heard.append))

    steps = {p.step: p.last for p in heard}
    assert steps == {1: "", 2: "Created a file.", 3: "Created a file."}


def test_progress_comes_without_a_reply_stream_too() -> None:
    clock = Clock()
    model = _Ticking([_reply("The board looks fine to me.")])
    model.clock = clock
    agent = Agent(
        model, Registry([no_action_operation()]), "system", AuditLog(None), {}, clock=clock
    )
    heard: list[Progress] = []

    agent.handle("go", Hooks(progress=heard.append))

    assert heard
    assert heard[0].doing == "thinking"


def test_a_failing_listener_never_breaks_the_answer() -> None:
    clock = Clock()
    model = _Ticking([_reply("The board looks fine to me.")])
    model.clock = clock
    agent = Agent(
        model, Registry([no_action_operation()]), "system", AuditLog(None), {}, clock=clock
    )

    def broken(_progress: Progress) -> None:
        raise RuntimeError

    hooks = Hooks(draft=lambda _t: None, progress=broken)

    assert agent.handle("go", hooks) == "The board looks fine to me."


def test_the_working_line_says_what_how_much_and_how_fast() -> None:
    assert progress_label("thinking", 1240, 66.4) == "Thinking · about 1.2k tokens · 66 tok/s"
    assert progress_label("reply", 80, 0.0) == "Writing the reply · about 80 tokens"
    assert (
        progress_label("write_file", 512, 60.0)
        == "Preparing write file · about 512 tokens · 60 tok/s"
    )


def test_the_working_line_comes_in_parts_for_the_chat_to_fit() -> None:
    assert progress_parts("thinking", 1240, 66.4) == Doing("Thinking", "1.2k", "66 tok/s")
    assert progress_parts("reply", 80, 0.0) == Doing("Writing the reply", "80", "")
    assert progress_parts("write_file", 512, 60.0) == Doing(
        "Preparing write file", "512", "60 tok/s"
    )


def test_the_terminal_hears_a_line_when_the_work_changes_and_every_so_often_meanwhile() -> None:
    clock = Clock()
    lines: list[str] = []
    pace = Pace(lines.append, clock)

    pace.heard(Progress("thinking", 100, 2.0))
    clock.now += 1
    pace.heard(Progress("thinking", 160, 3.0))  # the same work, soon after: nothing
    clock.now += PACE_EVERY_S
    pace.heard(Progress("thinking", 1200, 18.0))  # still thinking, a while later: a line
    pace.heard(Progress("write_file", 1300, 19.0))  # other work: a line at once

    assert lines == [
        "Thinking · about 100 tokens · 50 tok/s",
        "Thinking · about 1.2k tokens · 67 tok/s",
        "Preparing write file · about 1.3k tokens · 68 tok/s",
    ]


class _Quick(ScriptedModel):
    """A streaming model that thinks in many small pieces, a tenth of a second apart."""

    clock: Clock | None = None

    @override
    def chat(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], **kw: Any
    ) -> dict[str, Any]:
        on_delta: Callable[[Delta], None] | None = kw.get("on_delta")
        if on_delta is not None and self.clock is not None:
            for _ in range(30):  # three seconds of thinking
                self.clock.now += 0.1
                on_delta(Delta(thinking=True, thought=10))
        return super().chat(messages, tools, **kw)


def test_the_window_hears_at_most_twice_a_second() -> None:
    clock = Clock()
    model = _Quick([_reply("The board looks fine to me.")])
    model.clock = clock
    agent = Agent(
        model, Registry([no_action_operation()]), "system", AuditLog(None), {}, clock=clock
    )
    heard: list[Progress] = []

    agent.handle("go", Hooks(progress=heard.append))

    thinking = [p for p in heard if p.doing == "thinking"]
    assert 2 <= len(thinking) <= 7  # 30 pieces over 3 s, at most one each 0.5 s


def test_the_reply_event_carries_how_fast_the_model_wrote() -> None:
    """The voice's replies showed no TPS in the chat (the owner, 2026-12-03): the log had none."""
    clock = Clock()
    model = _Ticking([_reply("All done, the board draws its marks now.")])
    model.clock = clock
    audit = AuditLog(None)
    agent = Agent(model, Registry([no_action_operation()]), "system", audit, {}, clock=clock)

    agent.handle("fix the board", Hooks(draft=lambda _t: None))  # streamed, as the voice is

    replies = [e for e in audit.events if e["event"] == "reply"]
    assert replies
    rate = replies[-1]["rate"]
    assert isinstance(rate, float)
    assert rate > 0
