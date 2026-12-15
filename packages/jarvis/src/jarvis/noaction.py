"""`no_action`: the model's explicit choice to answer without a tool, moved out of app.py."""

from typing import Any

from jarvis.operations import Operation, Result
from jarvis.sentences import MAX_SPOKEN_CHARS

MAX_REPLY_CHARS = 4000
MAX_REPEATS = 100  # how many times one reply may be said; its length is checked as well


def no_action_operation(
    max_reply_chars: int = MAX_REPLY_CHARS, *, allow_repeat: bool = False, client: bool = False
) -> Operation:
    """Return the explicit "nothing to do" choice the model makes for questions and chat.

    Its `reply` is the model's own answer. Voice replies can repeat a phrase by count.
    """
    properties: dict[str, Any] = {
        "reply": {
            "type": "string",
            "maxLength": max_reply_chars,
            "description": "Your final answer."
            if client
            else "Your reply to the owner, as they will hear or read it.",
        }
    }
    repetition_limit = min(max_reply_chars, MAX_SPOKEN_CHARS)
    if allow_repeat:
        properties["repeat"] = {
            "type": "integer",
            "minimum": 1,
            "maximum": MAX_REPEATS,
            "description": "How many times to say reply when explicitly asked to repeat aloud.",
        }

    def answer(args: dict[str, Any]) -> Result:
        reply = str(args.get("reply", ""))
        count = int(args.get("repeat", 1)) if allow_repeat else 1
        if client:
            return Result("Reply recorded. No action taken.", spoken=reply)
        if count > 1:
            reply = reply.strip()
            # Past the limit it is said as often as fits, never refused: a refused reply was sent
            # again and again, the request's steps spent and nothing said (owner, 2026-12-03).
            said = max(1, min(count, (repetition_limit + 1) // (len(reply) + 1)))
            reply = " ".join([reply] * said)
            if said < count:
                return Result(
                    f"Your reply was given to the owner {said} times, not {count}: that is all "
                    f"that fits in the {repetition_limit}-character spoken limit. Nothing else "
                    "was done.",
                    spoken=reply,
                )
        return Result("Your reply was given to the owner. Nothing else was done.", spoken=reply)

    repeat = "repeat playback" if allow_repeat else "repeat"
    return Operation(
        "no_action",
        "Give the final answer when work is complete or requires user input. "
        "Keep working after a progress update."
        if client
        else "Call this when the request needs no tool "
        "(a greeting, chat, or a request you can't do), "
        "with your answer in `reply`, or to answer from what earlier tools returned. Never "
        "use it when the owner asks you to play, pause, resume, skip, change volume, shuffle, "
        f"{repeat}, queue or like something, or for the time, the weather or facts you would have "
        "to look up.",
        {
            "type": "object",
            "properties": properties,
            "additionalProperties": False,
        },
        answer,
        side_effect=False,
        spoken_summary=lambda _args: "do nothing",
        contained=True,
    )
