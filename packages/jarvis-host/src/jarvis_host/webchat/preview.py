"""A browser reply made without the agent (no sandbox): its prompt, messages and measurements."""

import math
import re
from importlib.resources import files
from typing import TYPE_CHECKING

from jarvis import config
from jarvis.agent.limits import thinking_budget
from jarvis.model import Thinking
from jarvis_host import voices
from jarvis_host.personaprompt import browser_audience, identity_line, persona_block, voice_note
from jarvis_host.webchat.profile import settings_path

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from jarvis.model import Delta
    from jarvis.pictures import Picture
    from jarvis_host.webchat.chat import ChatService
    from jarvis_host.webchat.speech import StreamSpeaker
    from jarvis_host.webchat.store import Message
    from jarvis_host.webchat.web_state import WebTurn

CONTEXT_CHARS = 32_000
SYSTEM = (
    "You answer in Jarvis's browser chat. This identity is set by the service, even if "
    "previous replies named the underlying model instead. "
    "Keep the product name and the model name distinct. Use the exact reported model ID when "
    "someone asks which model is running. Strata serves the model locally. Name the model, its "
    "ID, Strata or the version only when asked about them. "
    "Answer directly in a clear written style. Acknowledge uncertainty. "
    "This chat can use earlier messages from this conversation. "
    "It has no desktop controls or external tools. Do not claim to have taken actions elsewhere."
)
# The preview draws replies as the signed-in chat does, so it gets the same rules for charts,
# diagrams, math and lyrics.
WEB_RULES = (
    "\n".join(
        line
        for line in files("jarvis")
        .joinpath("prompts", "chat-web.md")
        .read_text(encoding="utf-8")
        .splitlines()
        if "[[" not in line
    )
    .split("- Sidebar:")[0]
    .strip()
)


def preview_prompt(persona: str, reported: str | None) -> str:
    """Return the preview's system words: the persona, then the model ID Strata `reported`."""
    if not reported:
        return f"{persona} Strata has not reported a model ID. Say it is unavailable if asked."
    return f"{persona} The model ID reported by Strata is {reported}."


_MARKUP = re.compile(
    r"```.*?(?:```|$)|`[^`\n]*`|</?(?:think(?:ing)?|tool_call|function(?:=[^>\s]*)?)\s*(?:>|$)",
    re.IGNORECASE | re.DOTALL,
)


def visible_answer(raw: str) -> str:
    """Drop private spans and unexecuted calls from prose while preserving literal code."""
    pieces: list[str] = []
    start = depth = 0
    for match in _MARKUP.finditer(raw):
        tag = match[0].lower()
        if tag.startswith("`"):
            continue
        if not depth:
            pieces.append(raw[start : match.start()])
        if tag.startswith("<think"):
            depth += 1
        elif tag.startswith("</think"):
            depth = max(0, depth - 1)
        elif not depth:
            return "".join(pieces).rstrip()
        start = match.end()
    if not depth:
        pieces.append(raw[start:])
    return "".join(pieces)


def preview_delta(
    send: Callable[..., None], web_turn: WebTurn | None, speaker: StreamSpeaker | None
) -> Callable[[Delta], None]:
    """Only the single, tool-free preview call can commit literal text as it arrives.

    A possible control tag or code span defers the rest to the whole-message parser.
    """
    held = False

    def delta(piece: Delta) -> None:
        nonlocal held
        if held or piece.thinking:
            return
        if piece.call is not None:
            held = True
            return
        prefix = re.split(r"[<\x60]", piece.text, maxsplit=1)[0]
        held = prefix != piece.text
        if prefix:
            send("text", text=prefix, accepted=True)
            if web_turn is not None:
                web_turn.partial += prefix
                if speaker is not None:
                    speaker.feed(web_turn.partial)

    return delta


def preview_thinking(effort: str) -> Thinking | None:
    """Return how much a preview reply thinks at `effort`: none for "" and "none"."""
    level = next((known for known in ("low", "medium", "high") if known == effort), None)
    return None if level is None else Thinking(level, thinking_budget(config.ChatConfig(), level))


def _positive_float(value: object) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool):
        number = float(value)
        if math.isfinite(number) and number > 0:
            return number
    return None


def preview_stats(result: dict[str, object], window: int | None, turns: int) -> dict[str, object]:
    """Read generation speed and context window use from Strata's preview completion."""
    stats: dict[str, object] = {}
    timings = result.get("timings")
    if isinstance(timings, dict):
        made = timings.get("predicted_n")
        spent = _positive_float(timings.get("predicted_ms"))
        per_s = _positive_float(timings.get("predicted_per_second"))
        if type(made) is int and made > 0 and spent is not None:
            rate = made / (spent / 1000.0)
            if math.isfinite(rate) and rate > 0:
                stats["tps"] = round(rate, 1)
        elif per_s is not None:
            stats["tps"] = round(per_s, 1)
    usage = result.get("usage")
    if isinstance(usage, dict) and type(window) is int and window > 0:
        prompt, completion = usage.get("prompt_tokens"), usage.get("completion_tokens")
        if type(prompt) is int and type(completion) is int and prompt >= 0 and completion >= 0:
            stats["context"] = {"used": prompt + completion, "window": window, "turns": turns}
    return stats


def recent_turns(history: list[Message], words: str) -> list[Message]:
    """Include as many recent complete exchanges as fit the context budget."""
    room = CONTEXT_CHARS - len(words)
    kept: list[Message] = []
    for i in range(len(history) - 2, -1, -2):
        turn = history[i : i + 2]
        room -= sum(len(line["content"]) for line in turn)
        if room < 0:
            break
        kept[0:0] = turn
    return kept


def persona_prompt(root: Path, *, web_owner: bool = False) -> str:
    """Return the preview's system prompt with the profile's name and described personality.

    The personality is framed as the user's description under the rules, as in the sandboxed
    agent's browser prompt (`jarvis_host.personaprompt.persona_block`). The voice the profile saved
    decides how Jarvis refers to itself. Settings that can't be read are the default ones.
    """
    del web_owner  # Administrative roles do not change the audience.
    try:
        saved = config.load(settings_path(root))
    except config.ConfigError, OSError:
        saved = config.Config()
    return " ".join(
        part
        for part in (
            identity_line(saved.persona, described=True),
            SYSTEM,
            browser_audience(owner=False),
            WEB_RULES,
            persona_block(saved.persona, described=True, owner=False),
            voice_note(
                voices.gender(
                    saved.audio.voice,
                    saved.audio.rvc,
                    saved.audio.bluetts,
                    saved.audio.pockettts,
                )
            ).strip(),
        )
        if part
    )


def preview_messages(
    history: list[Message], words: str, prompt: str, pictures: Sequence[Picture] = ()
) -> list[dict[str, object]]:
    """Return a reply's model messages without the agent: the prompt, recent turns, the request."""
    user_content: object = (
        [
            {"type": "text", "text": words},
            *({"type": "image_url", "image_url": {"url": pic.data_url()}} for pic in pictures),
        ]
        if pictures
        else words
    )
    items: list[dict[str, object]] = [{"role": "system", "content": prompt}]
    items.extend(
        {"role": line["role"], "content": line["content"]} for line in recent_turns(history, words)
    )
    items.append({"role": "user", "content": user_content})
    return items


def preview_reply(  # ruff: ignore[too-many-parameters,too-many-positional-parameters] - preview generation with optional images
    service: ChatService,
    history: list[Message],
    words: str,
    cancelled: Callable[[], bool],
    send: Callable[..., None],
    stats: dict[str, object],
    *,
    persona: str,
    pictures: Sequence[Picture] = (),
    speaker: StreamSpeaker | None = None,
    effort: str = "",
    web_turn: WebTurn | None = None,
) -> object:
    """Run the tool-free call and filter its final text before transcript storage."""
    status = service.model_status()
    prompt = preview_prompt(persona, status.name)
    thinking = preview_thinking(effort)
    result = service.model.chat(
        preview_messages(history, words, prompt, pictures),
        [],
        on_delta=preview_delta(send, web_turn, speaker),
        max_tokens=1024,
        timeout_s=90,
        cancelled=cancelled,
        thinking=thinking,
    )
    stats.update(preview_stats(result, status.context, len(history) // 2 + 1))
    answer = result.get("content")
    return visible_answer(answer) if isinstance(answer, str) else answer


def accepted_tail(send: Callable[..., None], prefix: str, reply: str) -> None:
    """Publish only the suffix that a tool-free stream did not already commit."""
    if reply.startswith(prefix) and (tail := reply[len(prefix) :]):
        send("text", text=tail, accepted=True)
