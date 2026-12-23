"""What the user's words let one request change, decided by this server for the Rust engine.

The Python worker asks the model once what a request wants before anything may change ("only
answer", "run no commands", "only this folder"; `taskcheck.task_check`) and holds every action to it
(`Proof.allow`). The engine asks here before each edit and command, and so does the program that
runs the other tools (`toolhost`), so both keep to one verdict. The model reads the user's own
words for it and nothing else.
"""

from __future__ import annotations

import logging
import os.path
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from jarvis.agent.limits import Limits
from jarvis.agent.narration import DEPTH, THOROUGH
from jarvis.model import ModelCancelledError
from jarvis.operations import OperationRefusedError, handling
from jarvis_host.pc.boundary import Boundary
from jarvis_host.webchat import taskcheck
from jarvis_host.webchat.proof import UNFINISHED, Proof
from jarvis_host.webchat.verification import KNOWN

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from jarvis.config import ChatConfig
    from jarvis.operations import Request
    from jarvis_host.webchat.engine_model import OwnCalls
    from jarvis_host.webchat.store import Message

log = logging.getLogger(__name__)

WORKSPACE: Final = "/workspace"  # the user's folder, as the engine names it
STOPPED: Final = "Stopped before it began."
# Not "denied", which would tell the engine to try no other change in this request.
ACTION_LIMIT: Final = "action_limit"
READ_ONLY: Final = KNOWN["read_only"]
ONE_FOLDER: Final = "Only {} was writable, as the user asked."


@dataclass(slots=True)
class Lookups:
    """How often a request may still look something up on the web (`[chat] max_lookups`)."""

    most: int = 0  # 0: no limit
    deep: int = 0  # of a request that asked for a thorough look; 0: no limit then
    more: Mapping[str, int] = field(default_factory=dict[str, int])  # that request gets, on top
    done: int = 0
    thorough: bool = False

    @classmethod
    def of(cls, chat: ChatConfig, window: int) -> Lookups:
        """Read them as the Python agent does, with the time and steps of a thorough look."""
        limits = Limits.of(chat, window)
        seconds = max(0, int(limits.thorough_seconds - limits.max_seconds))
        return cls(
            limits.max_lookups,
            limits.thorough_lookups,
            {"seconds": seconds, "steps": limits.deeper, "calls": limits.deeper},
        )

    def _cap(self) -> int:
        if self.most and self.thorough:
            return max(self.most, self.deep) if self.deep else 0
        return self.most

    def spent(self) -> bool:
        """Whether the request may only answer now."""
        cap = self._cap()
        return bool(cap) and self.done >= cap

    def last(self, under_way: int) -> bool:
        """Whether those under way may be all that are left, so that the next call waits."""
        cap = self._cap()
        return bool(cap and under_way) and self.done + under_way >= cap

    def ended(self, args: Mapping[str, object]) -> bool:
        """Count one that brought something from the web, asked for with `args`.

        Return whether the request is a thorough one from now on.
        """
        self.done += 1
        deepened = not self.thorough and args.get(DEPTH) == THOROUGH
        self.thorough |= deepened
        return deepened


@dataclass(slots=True)
class RequestLimits:
    """One request's limits. The questions come from several threads and are answered in turn."""

    workspace: Path
    session: str
    run: str
    request: Request
    history: list[Message]
    calls: OwnCalls
    records: Path  # the folder of the checks' records, open until `ended`
    _over: bool = False
    _begun: threading.Lock = field(default_factory=threading.Lock)
    _proof: Proof | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _new_words: bool = False

    def _checked(self) -> Proof:
        """Return the request's record, begun with the first question.

        Raises:
            ModelCancelledError: the request is over.
        """
        with self._begun:
            if self._over:
                raise ModelCancelledError
            return self._record()

    def _record(self) -> Proof:
        if self._proof is None:
            root = self.workspace
            proof = self._proof = Proof(
                Boundary(root, (root,), (root,), opens_every_name=True),
                root=root,
                session=self.session,
                run=self.run,
                words=self.request.typed,
                resume=None,
                recovering=False,
                records=self.records,
            )
            proof.change_check = taskcheck.task_check(
                proof, self.calls.model, self.calls.turn, self.history
            )
        if self._new_words:
            self._new_words = False
            self._proof.event({"event": "steered"}, 0)
        return self._proof

    def allows(self, name: str, args: Mapping[str, object]) -> dict[str, object]:
        """Return the `checked` answer for an edit or command of the engine."""
        asked = dict(args)
        if isinstance(path := asked.get("path"), str):
            asked["path"] = path.removeprefix(f"{WORKSPACE}/")
        try:
            with self._lock, handling(self.request):
                allowed = self._checked().allow(name, asked)
        except OperationRefusedError as exc:
            return {"ok": False, "text": str(exc), "reason": exc.category or "denied"}
        except ModelCancelledError:
            return {"ok": False, "text": STOPPED, "reason": "cancelled"}
        if allowed.get("read_only"):
            return {"ok": True, "read_only": True, "text": READ_ONLY}
        if folder := allowed.get("project"):
            return {"ok": True, "folder": folder, "text": ONE_FOLDER.format(folder)}
        return {"ok": True}

    def scope(self) -> tuple[str, dict[str, str]]:
        """Return what the words ask for, and what the check read in them, for the other tools."""
        try:
            with self._lock, handling(self.request):
                proof = self._checked()
                label = proof.change_check(self.request) if proof.change_check else UNFINISHED
                return label, dict(proof.task)
        except ModelCancelledError:
            return "READ", {}

    def beyond_a_site(self, action: Mapping[str, object]) -> bool:
        """Whether an action was a separate artifact, where the user asked for a site alone.

        It was refused, and the site is no less finished without it.
        """
        if self._proof is None or self._proof.task.get("site_only") != "yes":
            return False
        target = str(action.get("target", "")).removeprefix(f"{WORKSPACE}/")
        inside = os.path.normpath(target).split("/")[0] == "artifacts"
        return inside or str(action.get("name", "")).startswith("artifact_")

    def steered(self) -> None:
        """The user added words, so the next question is about all of them. Never waits."""
        self._new_words = True

    def intent(self) -> dict[str, str | int]:
        """Return how the check went, in numbers and fixed words, for the usage page."""
        return dict(self._proof.record.intent) if self._proof is not None else {}

    def ended(self, *, complete: bool) -> None:
        """Keep whether the request's work is done, for a later "go on", and nothing after it."""
        with self._begun:
            self._over = True
        if self._proof is None:
            return
        try:
            self._proof.keep_goal(complete=complete)
        except OperationRefusedError:
            log.warning("What a web request left to do could not be kept.")
        finally:
            self._proof.close()
