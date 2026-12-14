"""What is kept of a web chat run to resume it after a restart, and the words it starts from."""

import json
import math
from dataclasses import dataclass
from typing import TYPE_CHECKING

from jarvis import config
from jarvis.transcript import SESSION_ID
from jarvis_host.webchat.store import chat_id
from jarvis_host.webchat.wire import CHECKPOINT_VERSION, clean_checkpoint

if TYPE_CHECKING:
    from pathlib import Path

MAX_INPUT = 10_000


def read_meta(file: Path) -> dict[str, object] | None:
    """Read a cut run's kept request, or None when it is not one this service wrote."""
    try:
        raw = json.loads(file.read_text(encoding="utf-8"))
    except ValueError, OSError:
        return None
    try:
        return _checked_meta(raw, file)
    except KeyError, TypeError, ValueError, OverflowError:
        return None


def _checked_meta(raw: dict[str, object], file: Path) -> dict[str, object] | None:
    chat, request = chat_id(raw["chat"]), chat_id(raw["request"])
    session, effort = raw["session"], raw["effort"]
    texts = (raw["display"], raw["prompt"], raw["title"], effort)
    resumes, sent, started = raw["resumes"], raw["sent_ms"], raw["started_at"]
    valid = (
        type(raw["version"]) is int
        and raw["version"] == META_VERSION
        and all(isinstance(text, str) and len(text) <= MAX_INPUT * 2 for text in texts)
        and isinstance(session, str)
        and (not session or SESSION_ID.fullmatch(session) is not None)
        and effort in {"", *config.EFFORTS}
        and type(resumes) is int
        and 0 <= resumes <= MAX_RESUMES
        and type(sent) is int
        and 0 <= sent <= 2**63 - 1
        and isinstance(started, int | float)
        and not isinstance(started, bool)
        and math.isfinite(started)
        and 0 <= started <= 2**53
        and isinstance(raw["web_owner"], bool)
        and isinstance(raw["existing"], bool)
        and file.stem in {chat, f"{chat}.{request}"}  # one run's files; once, the chat's
    )
    if not valid:
        return None
    checkpoint = raw.get("checkpoint")
    checked = clean_checkpoint(checkpoint) if checkpoint is not None else None
    reconcile = raw.get("reconcile") is True or (checkpoint is not None and checked is None)
    if checked and checked.get("version") == CHECKPOINT_VERSION:
        proof = checked.get("proof")
        reconcile |= (
            not isinstance(proof, dict)
            or proof.get("run") != request
            or checked["words"] != raw["prompt"]
        )
    return {
        **{key: raw[key] for key in ("version", "display", "prompt", "title", "session", "effort")},
        **{key: raw[key] for key in ("resumes", "sent_ms", "started_at", "web_owner", "existing")},
        "chat": chat,
        "request": request,
        "checkpoint": checked,
        **({"reconcile": True} if reconcile else {}),
    }


def request_words(words: str, images: int) -> tuple[str, str]:
    """Return how a request reads in the chat and to the model, standing in for a picture alone."""
    if words:
        return words, words
    if images == 1:
        return "[Image]", "What is in this picture?"
    return f"[{images} images]", "What is in these pictures?"


MAX_RESUMES = 3  # a run that a restart cut this often is given up: it may be what brings it down
META_VERSION = 1


@dataclass(frozen=True, slots=True)
class Resume:
    """What a run cut by a restart carries into the worker that takes it up again."""

    checkpoint: dict[str, object] | None
    display: str  # the request's words as the chat shows them
    prompt: str  # and as the model reads them
    session: str  # the chat's transcript session
    sent_ms: int  # when the request was first sent
    steers: tuple[str, ...] = ()  # the words steered in before the cut, taken by the agent
    reconcile: bool = False

    @classmethod
    def from_meta(cls, meta: dict[str, object]) -> Resume:
        """Recover steering and the checkpoint as one validated unit."""
        checked = meta.get("checkpoint")
        checkpoint = checked if isinstance(checked, dict) else None
        steers = checkpoint.get("steers") if checkpoint else None
        return cls(
            checkpoint,
            str(meta["display"]),
            str(meta["prompt"]),
            str(meta["session"]),
            int(str(meta["sent_ms"])),
            tuple(steers) if isinstance(steers, list) else (),
            meta.get("reconcile") is True,
        )
