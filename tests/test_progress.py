# SPDX-FileCopyrightText: 2026 Jarvis contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""While the model writes, the window hears how it goes, so long thinking never looks stalled."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, override

from rust_agent import Agent
from test_agent import Clock, ScriptedModel

from jarvis.audit import AuditLog
from jarvis.hooks import Hooks, Progress
from jarvis.model import Delta
from jarvis.operations import Registry
from jarvis_host.activity import Doing, progress_label, progress_parts
from jarvis_host.app import no_action_operation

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
