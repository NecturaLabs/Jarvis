"""What is kept of a web chat run to resume it after a restart, and the words it starts from."""

import contextlib
import json
import math
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from jarvis import config, contract
from jarvis.transcript import SESSION_ID
from jarvis_host.webchat.chaterrors import ChatBusyError, ChatStoppedError
from jarvis_host.webchat.images import MAX_IMAGES_PER_TURN, discard_pictures, image_id
from jarvis_host.webchat.runs import ProfileLease, Run, write_private
from jarvis_host.webchat.stopped_turns import keep_waiting
from jarvis_host.webchat.store import chat_id
from jarvis_host.webchat.wire import CHECKPOINT_VERSION, ENGINE_CHECKPOINT, clean_checkpoint

if TYPE_CHECKING:
    import threading
    from collections.abc import Callable
    from pathlib import Path

    from jarvis_host.webchat.store import Chats

_STOPS: dict[str, int] = contract.LIMITS["early_stop"]
MAX_INPUT: int = contract.LIMITS["message"]["characters"]


def _stop_file(folder: Path, request: str) -> Path:
    return folder / f"{request}.stop"


def _is_fresh(stop: Path) -> bool:
    try:
        return time.time() - stop.lstat().st_mtime < _STOPS["seconds"]
    except OSError:
        return False


def keep_stop(folder: Path, request: str) -> None:
    """Keep a stop that came before its request, over a slow line, also for after a restart.

    `host-rs/web/src/runs/early.rs` reads and writes the same files.
    """
    with contextlib.suppress(OSError):  # it still holds until a restart
        kept = [stop for stop in folder.glob("*.stop") if _is_fresh(stop)]
        kept = sorted(kept, key=lambda stop: stop.lstat().st_mtime)[1 - _STOPS["account"] :]
        for stop in folder.glob("*.stop"):
            if stop not in kept:
                stop.unlink(missing_ok=True)
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        _stop_file(folder, request).touch(0o600)


def take_stop(folder: Path, request: str) -> bool:
    """Return whether the request was stopped before it came. That stop is used up."""
    stop = _stop_file(folder, request)
    if not _is_fresh(stop):
        return False
    stop.unlink(missing_ok=True)
    return True


def stop_cut(folder: Path, request: str, chat: str) -> bool:
    """Stop the requests that wait on disk for the program; return whether one has either name.

    Whoever takes them up next saves what they did and does not go on (`_noted_stop`).
    """
    stopped = False
    for file in folder.glob("*.json"):
        of_chat, _, of_request = file.stem.partition(".")
        if (request and of_request == request) or (chat and of_chat == chat):
            try:
                write_private(file.with_suffix(".stopped"), b"")
            except OSError:
                file.unlink(missing_ok=True)  # sooner lost than done against someone's will
            stopped = True
    return stopped


def wait_ended(ended: Callable[[float], bool], stop: threading.Event, wait_s: float) -> None:
    """Wait until the work before this one `ended`, which itself waits as long as it is told.

    Raises:
        ChatStoppedError: `stop` was set meanwhile.
        ChatBusyError: it did not end in `wait_s` seconds.
    """
    latest = time.monotonic() + wait_s
    while not ended(0.2):
        if stop.is_set():
            raise ChatStoppedError
        if time.monotonic() > latest:
            raise ChatBusyError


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
    images = raw.get("images", [])
    if not isinstance(images, list) or len(images) > MAX_IMAGES_PER_TURN:
        return None
    checked_images = [image_id(item) for item in images]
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
    if checked and checked.get("version") == ENGINE_CHECKPOINT:
        reconcile |= checked["run"] != request
    return {
        **{key: raw[key] for key in ("version", "display", "prompt", "title", "session", "effort")},
        **{key: raw[key] for key in ("resumes", "sent_ms", "started_at", "web_owner", "existing")},
        "chat": chat,
        "request": request,
        "checkpoint": checked,
        "images": checked_images,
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
    images: tuple[str, ...] = ()

    @classmethod
    def from_meta(cls, meta: dict[str, object]) -> Resume:
        """Recover steering and the checkpoint as one validated unit."""
        checked = meta.get("checkpoint")
        checkpoint = checked if isinstance(checked, dict) else None
        steers = checkpoint.get("steers") if checkpoint else None
        images = meta.get("images")
        return cls(
            checkpoint,
            str(meta["display"]),
            str(meta["prompt"]),
            str(meta["session"]),
            int(str(meta["sent_ms"])),
            tuple(steers) if isinstance(steers, list) else (),
            meta.get("reconcile") is True,
            tuple(str(item) for item in images) if isinstance(images, list) else (),
        )


@dataclass(slots=True)
class Recovery:
    """Reserve a profile before touching interrupted state, including stale jobs."""

    lease: ProfileLease
    run: Run
    meta: dict[str, object]
    resume: Resume
    key: str | None


def reserve_run(file: Path, chats: Chats) -> Recovery | str | None:
    """Hand the caller either a leased run or an already completed chat."""
    lease = ProfileLease()
    lease.acquire(file.parent)
    transferred = False
    try:
        restored = recover_run(file, chats)
        if not isinstance(restored, tuple):
            return restored
        run, meta, resume = restored
        key = run.chat if meta.get("existing") is True and chats.get(run.chat) is not None else None
        transferred = True
        return Recovery(lease, run, meta, resume, key)
    finally:
        if not transferred:
            lease.release()


def release_run(lease: ProfileLease, file: Path | None) -> None:
    """A cut run keeps its recovery data. Retire finished inputs under the lease."""
    if lease.fd is None:
        return
    try:
        if file:
            with contextlib.suppress(OSError):
                discard_run(file)
    finally:
        lease.release()


def discard_run(file: Path) -> None:
    """Prevent further recovery of a finished or explicitly stopped request."""
    file.unlink(missing_ok=True)
    discard_pictures(file)


def cut_meta(file: Path, chats: Chats) -> dict[str, object] | str | None:
    """Return a cut run's kept request to go on with, counted as one resume more.

    A string is the chat in which its reply was saved before the cut. None gives the run up.
    """
    meta = read_meta(file)
    if meta is None:
        return None
    chat, resumes = str(meta["chat"]), int(str(meta["resumes"]))
    if chats.committed(chat, str(meta["request"])) or chats.has_reply(
        chat, str(meta["session"]), int(str(meta["sent_ms"]))
    ):
        return chat
    return None if resumes >= MAX_RESUMES else {**meta, "resumes": resumes + 1}


def recover_run(file: Path, chats: Chats) -> tuple[Run, dict[str, object], Resume] | str | None:
    """Under the profile lease, restore a cut run or return its already committed chat ID."""
    meta = cut_meta(file, chats)
    events = file.with_suffix(".ndjson")
    if not isinstance(meta, dict):
        _forget(file)
        return meta
    run = Run.restore(
        events,
        chats.file.parent.name,
        str(meta["chat"]),
        str(meta["request"]),
        title=str(meta["title"]),
        words=str(meta["display"]),
        started_at=float(str(meta["started_at"])),
    )
    resume = Resume.from_meta(meta)
    how = _noted_stop(file)
    if how is None:
        return run, meta, resume
    is_kept = keep_waiting(chats, run, meta, resume, replaced=how == b"replaced")
    _forget(file)
    return run.chat if is_kept else None


def _noted_stop(file: Path) -> bytes | None:
    """Return how this run was stopped (`stop_cut`, and `host-rs/web/src/runs/run.rs`)."""
    try:
        return file.with_suffix(".stopped").read_bytes()
    except FileNotFoundError:
        return None


def _forget(file: Path) -> None:
    file.with_suffix(".ndjson").unlink(missing_ok=True)
    file.with_suffix(".cursor").unlink(missing_ok=True)
    discard_pictures(file)
    file.unlink(missing_ok=True)
    file.with_suffix(".stopped").unlink(missing_ok=True)
