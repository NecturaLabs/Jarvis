"""What a reply says of how its request went: each action's status and the words for a stop."""

import re
from typing import TYPE_CHECKING

from jarvis.agent.constants import (
    ACTED_FIRST,
    ACTED_THEN_TOO_LONG,
    MAX_DONE_SHOWN,
    MAYBE_DONE,
    MAYBE_FIRST,
    NO_ANSWER,
    NO_PROGRESS,
    NOT_CLEAN,
    RAN_OUT,
    STOPPED_AFTER_LOOKING,
    STOPPED_REPLY,
    TOO_LONG,
    TOO_MANY_STEPS,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from jarvis.agent.hooks import Hooks, Outcome
    from jarvis.agent.turn import TurnState
    from jarvis.operations import Result


_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})", re.MULTILINE)


def noted(reply: str, note: str) -> str:
    """Return `reply` with Jarvis's own `note` after it, set apart from the answer's words.

    The note is a paragraph of its own in italics, so it never reads as part of a quote, list or
    table the answer ended in; a code block the answer left open is closed first. Speech says
    it as plain words.
    """
    body = reply.rstrip()
    fence = ""
    for mark in _FENCE.findall(body):
        if not fence:
            fence = mark
        elif mark[0] == fence[0] and len(mark) >= len(fence):
            fence = ""
    if fence:
        body = f"{body}\n{fence}"
    return f"{body}\n\n_{note}_" if body else f"_{note}_"


def tally(turn: TurnState, name: str, result: Result, *, known: bool) -> None:
    """Count an action tried in `turn` as one that succeeded, or one that did not."""
    if known and (result.ok or result.acted):
        turn.succeeded = True
        turn.wins += 1
        turn.won.add(name)
        if result.spoken:
            turn.done.append(result.spoken)
    elif name not in turn.lost:
        turn.lost.append(name)


def with_status(reply: str, turn: TurnState, lines: Mapping[str, str]) -> str:
    """Return a reply with Jarvis's own word on an action that did not go through.

    The checks on what a reply claims read English only, so after an action that failed, was
    refused or may not have gone through, a reply in another language ends with a sentence that
    says so in that language (`lines`, from `speechlang.STATUS_LINES`), whatever it claims
    (practices audit A-05).
    """
    if turn.uncertain:
        status = lines["maybe"]
    elif missed_actions(turn):
        status = lines["not_all" if turn.succeeded else "undone"]
    elif turn.tried and not turn.succeeded:
        status = lines["undone"]
    else:
        return reply
    return f"{reply} {status}".strip()


def missed_actions(turn: TurnState) -> list[str]:
    """Return the actions tried in `turn` that failed and never succeeded on a later try."""
    return [name for name in turn.lost if name not in turn.won]


def outcome_of(turn: TurnState) -> Outcome:
    """Say how a request ended: stopped, failed or completed."""
    if turn.stopped:
        return "stopped"
    return "failed" if turn.failed else "completed"


def out_of_time(turn: TurnState) -> str:
    """Say that the request ran out of time, and what it did first if it acted."""
    turn.failed = turn.failed or turn.client or not turn.succeeded
    if not turn.succeeded:
        said = TOO_LONG
    elif turn.done:
        said = f"{turn.done[-1]} {RAN_OUT}"
    elif turn.client and turn.won == {"run_command"}:
        said = f"I ran a command. {RAN_OUT}"
    else:
        said = ACTED_THEN_TOO_LONG
    return f"{said} {MAYBE_FIRST}" if turn.uncertain else said


def nothing_said(turn: TurnState) -> str:
    """Say what the owner hears when the model had no words after a request's work."""
    if turn.uncertain:
        return MAYBE_DONE
    if turn.clean:
        return "Done."
    return NOT_CLEAN if turn.succeeded else NO_ANSWER


def too_many_steps(turn: TurnState) -> str:
    """Say that the request took too many steps (or went nowhere), and what it did first."""
    turn.failed = turn.failed or turn.client
    said = NO_PROGRESS if turn.stalled else TOO_MANY_STEPS
    return after_acting(turn, said) if turn.succeeded or turn.uncertain else said


def after_acting(turn: TurnState, said: str) -> str:
    """Put what an action already did, or may have done, before `said`: it is not asked twice."""
    fallback = (
        "I ran a command first." if turn.client and turn.won == {"run_command"} else ACTED_FIRST
    )
    first = [turn.done[-1] if turn.done else fallback] if turn.succeeded else []
    return " ".join([*first, *([MAYBE_FIRST] if turn.uncertain else []), said])


def stopped_words(turn: TurnState, hooks: Hooks) -> str:
    """Say what a request the owner stopped had done, for a window that shows the reply.

    The sentences of the actions that went through, the newest few. A request that only looked
    things up says nothing was changed. "" when it had done nothing, and for a voice, where a
    stopped request goes quiet.
    """
    if hooks.draft is None or hooks.speak is not None:
        return ""
    if turn.done:
        shown = turn.done[-MAX_DONE_SHOWN:]
        earlier = len(turn.done) - len(shown)
        before = f" ({earlier} earlier not listed)" if earlier else ""
        return f"{STOPPED_REPLY} Done so far{before}: {' '.join(shown)}"
    return STOPPED_AFTER_LOOKING if turn.actions and not turn.tried else ""
