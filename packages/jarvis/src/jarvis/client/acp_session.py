"""Private editor conversations and per-project recovery receipts."""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import secrets
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from jarvis import config, paths
from jarvis.client import coding, creds, project
from jarvis.efforts import effort_label
from jarvis.secretfile import private_folder, read_private, write_private
from jarvis.statefile import StateFile
from jarvis.tui.sessions import SessionStore

if TYPE_CHECKING:
    from pathlib import Path

    from jarvis.client.client import EditorTransport
    from jarvis.client.runtime import TesterRuntime

SESSION_ID = re.compile(r"jarvis-([a-f0-9]{32})")
_MAX_SAVED = 200

# Session modes for ACP configOptions (category: "mode")
MODE_CODING = "coding"
MODE_PLANNING = "planning"
MODES = [MODE_CODING, MODE_PLANNING]


def account(state: Path | None) -> str:
    """Return a private comparison value tied to this server and device sign-in."""
    saved = creds.load(state)
    if not saved:
        return ""
    return hashlib.sha256(f"{saved.server}\0{saved.scope}".encode()).hexdigest()


def _prune(folder: Path, cfg: config.Config) -> None:
    days = cfg.privacy.keep_days
    cutoff = time.time() - days * 86400 if days else 0
    limit = _MAX_SAVED if cfg.chat.archive_keep else 0
    entries = [
        (p.lstat().st_mtime, p) for p in folder.glob("*.json") if SESSION_ID.fullmatch(p.stem)
    ]
    for i, (stamp, path) in enumerate(sorted(entries, reverse=True)):
        if i < limit and stamp >= cutoff:
            continue
        lock = path.with_suffix(".lock")
        with contextlib.suppress(OSError):
            fd = creds.lease(lock)
            try:
                if path.lstat().st_mtime == stamp:
                    path.unlink()
                    (folder / f"{path.stem.removeprefix('jarvis-')}.conv.json").unlink(
                        missing_ok=True
                    )
                    if os.name != "nt":
                        lock.unlink(missing_ok=True)
            finally:
                os.close(fd)


@dataclass(slots=True)
class Session:
    """Hold a lease until all work has stopped, including during a cancelled close."""

    sid: str
    runtime: TesterRuntime
    cfg: config.Config
    transport: EditorTransport
    owner: str
    effort: config.Effort
    root_id: tuple[int, int]
    lease: int | None = None
    closing: bool = False
    generation: str = ""
    model_id: str = "jarvis"
    model_label: str = "Jarvis"
    model_known: bool = False
    opening: bool = False
    mode: str = MODE_CODING

    @property
    def folder(self) -> Path:
        """Editors never load a terminal's session by guessing its ID or prefix."""
        return (self.runtime.options.state_dir or paths.state_dir()) / "sessions" / "editor"

    @property
    def metadata(self) -> StateFile:
        """Session binding and effort are independent of the current tool and permission state."""
        return StateFile(self.folder / f"{self.sid}.json", 1, "editor session")

    @property
    def conversation(self) -> Path:
        """Use the same private conversation format as the terminal."""
        return SessionStore(self.folder).conversation_path(self.sid.removeprefix("jarvis-"))

    def signed_in(self) -> bool:
        """Do not cross a logout, a different account or a gateway change."""
        return bool(self.owner and account(self.runtime.options.state_dir) == self.owner)

    @property
    def lock(self) -> Path:
        """The deletion lock stays outside the tree removed by forget."""
        return self.folder.parent.with_suffix(".lock")

    def retained(self) -> bool:
        """Forget invalidates in-flight checkpoints as well as the next prompt."""
        return (
            not self.folder.parent.is_symlink()
            and not self.folder.is_symlink()
            and (self.lease is None or self.metadata.path.is_file())
            and (
                not self.generation or read_private(self.folder / ".generation") == self.generation
            )
        )

    def valid(self) -> bool:
        """A replaced root, forgotten session or revoked project cannot reuse prior memory."""
        runtime = self.runtime
        try:
            return (
                self.signed_in()
                and runtime.folder.resolve(strict=True) == runtime.folder
                and project.identity(runtime.folder) == self.root_id
                and (not runtime.options.project_access or runtime.gate.allowed())
                and self.retained()
            )
        except OSError, RuntimeError, ValueError:
            return False

    def _binding(self) -> dict[str, object]:
        return {
            "owner": self.owner,
            "project": self.runtime.gate.journal.project,
            "trusted": self.runtime.options.project_access,
        }

    def bind(self, *, restore: bool) -> None:
        """Claim one exact session, verifying its scope before reading any prior turns.

        Raises:
            ValueError: invalid, expired or mismatched session.
        """
        if not self.valid():
            raise ValueError
        access = self.runtime.gate.allowed
        self.runtime.gate.allowed = lambda: access() and self.signed_in() and self.retained()
        self.runtime.gate.journal.available = self.retained
        with creds.locked(self.lock):
            self._bind(restore=restore)
        journal = self.runtime.gate.journal
        if restore and journal.recovering:
            journal.interrupted()

    def _bind(self, *, restore: bool) -> None:
        private_folder(self.folder)
        marker = self.folder / ".generation"
        self.generation = read_private(marker) or ""
        if not self.generation:
            self.generation = secrets.token_hex(16)
            write_private(marker, self.generation)
        _prune(self.folder, self.cfg)
        if not self.cfg.chat.archive_keep:
            if restore:
                raise ValueError
            return
        if restore and not self.metadata.path.is_file():
            raise ValueError
        self.lease = creds.lease(self.metadata.path.with_suffix(".lock"))
        journal = self.runtime.gate.journal
        if restore:
            self._restore_metadata()
        else:
            self.metadata.write({**self._binding(), "effort": self.effort, "mode": self.mode})
            self.runtime.agent.memory.save(self.conversation)
            _prune(self.folder, self.cfg)
        journal.bind(self.sid[-12:])
        if restore:
            self.runtime.agent.memory.read(self.conversation)
            self.runtime.agent.memory.last = time.monotonic()

    def _restore_metadata(self) -> None:
        meta = self.metadata.read_strict()
        if not meta or any(meta.get(k) != v for k, v in self._binding().items()):
            raise ValueError
        if meta.get("effort") not in config.EFFORTS:
            raise ValueError
        self.set_effort(meta["effort"])
        saved_mode = meta.get("mode")
        if saved_mode is not None:
            if not isinstance(saved_mode, str) or saved_mode not in MODES:
                raise ValueError
            self.set_mode(saved_mode)

    def set_effort(self, value: config.Effort) -> None:
        """Use the terminal's coding and reasoning budgets for the next request."""
        self.runtime.agent.set_thinking(coding.settings(self.cfg, value))
        self.effort = value

    def set_mode(self, value: str) -> None:
        """Switch the editor's catalog between coding and read-only planning.

        Raises:
            ValueError: a mode outside MODES.
        """
        if value not in MODES:
            raise ValueError("Session unavailable.")
        self.mode = value
        self.runtime.registry.planning = value == MODE_PLANNING

    def identify_model(self) -> bool:
        """Read the public name, retaining a fallback when the gateway is unavailable."""
        cancelled = self.transport.cancelled
        deadline = time.monotonic() + 2
        self.transport.cancelled = lambda: cancelled() or time.monotonic() >= deadline
        try:
            if identity := self.runtime.session.editor_model():
                self.model_id, self.model_label = identity
                self.model_known = True
            return self.model_known
        finally:
            self.transport.cancelled = cancelled

    def options(self) -> dict[str, Any]:
        """Advertise the same gateway model and efforts to both ACP pickers."""
        efforts = [{"value": v, "name": effort_label(v)} for v in config.EFFORTS]
        return {
            "configOptions": [
                {
                    "id": "effort",
                    "name": "Thinking effort",
                    "category": "thought_level",
                    "type": "select",
                    "currentValue": self.effort,
                    "options": efforts,
                },
                {
                    "id": "model",
                    "name": "Model",
                    "category": "model",
                    "type": "select",
                    "currentValue": self.model_id,
                    "options": [{"value": self.model_id, "name": self.model_label}],
                },
                {
                    "id": "mode",
                    "name": "Mode",
                    "category": "mode",
                    "type": "select",
                    "currentValue": self.mode,
                    "options": [{"value": m, "name": m.title()} for m in MODES],
                },
            ],
            "models": {
                "currentModelId": self.model_id,
                "availableModels": [
                    {
                        "modelId": self.model_id,
                        "name": self.model_label,
                        "_meta": {
                            "reasoningEffort": self.effort,
                            "reasoningEfforts": [
                                {"value": v["value"], "label": v["name"]} for v in efforts
                            ],
                        },
                    }
                ],
            },
        }

    def save_options(self, effort: config.Effort, *, mode: str | None = None) -> None:
        """Persist only the binding and selection. Permissions are never restored."""
        selected_mode = self.mode if mode is None else mode
        with creds.locked(self.lock):
            self._check()
            if self.lease is not None:
                self.metadata.write({**self._binding(), "effort": effort, "mode": selected_mode})

    def _check(self) -> None:
        if not self.valid():
            raise ValueError("Session unavailable.")

    def finish(self, *, completed: bool) -> None:
        """Keep committed replies only. The receipt log survives an interrupted generation."""
        if self.lease is None or not self.valid():
            return
        journal = self.runtime.gate.journal
        if completed:
            with creds.locked(self.lock):
                self._check()
                self.runtime.agent.memory.save(self.conversation)
                os.utime(self.metadata.path, follow_symlinks=False)
            if journal.snapshot or journal.recovering:
                journal.completed()
        else:
            if journal.snapshot or journal.actions:
                journal.interrupted()
            self.runtime.agent.memory.read(self.conversation)
            self.runtime.agent.memory.last = time.monotonic()

    def close(self) -> None:
        """Release previews and the interprocess lease even if a cleanup callback fails."""
        try:
            self.runtime.agent.release_operations()
            self.runtime.model.close()
        finally:
            if self.lease is not None:
                os.close(self.lease)
                self.lease = None
