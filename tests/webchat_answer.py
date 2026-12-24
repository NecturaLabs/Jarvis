"""Helper: one request of Jarvis Web, answered by the real Rust engine in its real sandbox.

The test sets up what a profile has as it does for Python: `config.load`, the workspace of
`webconfig.web_files`, and Jarvis's state folder. `answer` gives the engine's profile the same.
"""

from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest import mock

import pytest
from turn_program import python_answers, require_turn
from web_turn import AskedTurn, web_turn
from webchat_engine import PROGRAM, TOOLS, require_sandbox, require_tools

from jarvis import paths
from jarvis.contract import TEXTS
from jarvis_host import toolprogram
from jarvis_host.webchat.steering import Steering

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from turn_line import Asks

    from jarvis.model import StrataModel
    from jarvis_host.webchat.store import Message
    from jarvis_host.webchat.web_state import WebTurn

BROWSER = Path(__file__).with_name("webchat_browser.py")
NO_TOOL: str = TEXTS["request"]["no_such_tool"]


def _no_unknown_tool(messages: Iterable[dict[str, Any]]) -> None:
    """Fail when the model was told that there is no such tool: such a test shows nothing."""
    told = [str(m.get("content", "")) for m in messages if m.get("role") == "tool"]
    if any(NO_TOOL in text for text in told):
        pytest.fail(f"the engine has no such tool: {told}")


def answer(  # ruff: ignore[too-many-parameters] - what a request of the web has
    model: StrataModel,
    history: list[Message],
    words: str,
    draft: Callable[[str], None] = lambda _text: None,
    *,
    turn: WebTurn | None = None,
    run_id: str = "ab" * 16,
    sites: list[dict[str, object]] | None = None,
    remembered: dict[str, object] | None = None,
    steers: Steering | Iterable[str] = (),
    report: Callable[[dict[str, object]], None] = lambda _said: None,
    browser: bool = True,
    unknown: bool = False,
    **more: Any,  # ruff: ignore[any-type] - whatever `web_turn` takes
) -> str:
    """Return the reply. `more` goes to `web_turn`.

    `run_id` and `sites` belong to the `turn` it makes when it gets none. `remembered` gets what the
    chat keeps of the request. `browser` says whether the server has one. `report` hears of
    checkpoints, the list of tasks, the window and compactions. `unknown` lets the model name a
    tool that is not there.
    """
    require_sandbox()
    require_turn()
    require_tools()
    turn = turn or AskedTurn(run_id=run_id, sites=sites or [], web_owner=True)
    if not isinstance(steers, Steering):
        words_to_add, steers = steers, Steering()
        for text in words_to_add:
            steers.add(text)
    for key in ("checkpoint", "todos", "context", "compacted"):
        more.setdefault(key, lambda said, key=key: report({key: said}))

    def through(ask: Asks, messages: list[dict[str, Any]], tools: list[Any], **how: Any) -> Any:  # ruff: ignore[any-type] - passed on
        if not unknown:
            _no_unknown_tool(messages)
        return ask(messages, tools, **how)

    with mock.patch.object(toolprogram, "BUILT", TOOLS):
        reply = web_turn(
            model,
            history,
            words,
            program=PROGRAM,
            profile=Path.home() / "profiles" / "p1",
            kept=paths.state_dir(),
            turn=turn,
            draft=draft,
            steering=steers,
            browser=BROWSER if browser else None,
            through=through,
            chat=python_answers(model),
            **more,
        )
    if remembered is not None:
        change = turn.site_change if isinstance(turn, AskedTurn) else None
        kept = {"memory": turn.memory, "summary": turn.summary, "site_change": change}
        remembered.update({key: value for key, value in kept.items() if value})
    return reply
