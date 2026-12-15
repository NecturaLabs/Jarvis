"""Private per-session receipts. Never re-run an intent recovered without its receipt."""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

from jarvis import paths
from jarvis.client.creds import locked, write_private_json
from jarvis.files import write_atomic_bytes
from jarvis.jsonutil import obj

MAX_BYTES = 16 * 1024 * 1024
MAX_AGE = 86400
MAX_STATE = 512 * 1024
MAX_ACTIONS = 128
MAX_CHECKS = 64
_ROLLED = 2
_SETTLED = {"ok", "failed", "withheld"}


def _fits(payload: object) -> bool:
    """Allow for the final newline and Windows text mode even on a shared volume."""
    text = json.dumps(payload, indent=2)
    return len(text) + text.count("\n") + 2 <= MAX_STATE


def _valid_undo(path: str, row: object) -> bool:
    return (
        isinstance(row, dict)
        and row.get("status") == "ok"
        and row.get("path") == path
        and isinstance(row.get("at"), (int, float))
        and all(
            isinstance(row.get(k), str) and re.fullmatch(r"[a-f0-9]{64}", row[k])
            for k in ("before", "after")
        )
    )


class RecoveryBlockedError(ValueError):
    """An expected refusal with a stable code and a public explanation."""

    def __init__(self, reason: str, explanation: str) -> None:
        """Keep a receipt code separate from the visible reason."""
        super().__init__(explanation)
        self.reason = reason


def digest(data: bytes) -> str:
    """Return the content ID of a preimage or build."""
    return hashlib.sha256(data).hexdigest()


def _key(value: str) -> str:
    return digest(value.encode())


def _prune(directory: Path) -> None:
    if directory.parent.is_symlink() or directory.is_symlink() or not directory.is_dir():
        return
    cutoff = time.time() - MAX_AGE
    for item in directory.glob("*/*"):
        if not re.fullmatch(r"[a-f0-9]{12}", item.parent.name):
            continue
        if (
            (item.name == "task.json" or re.fullmatch(r"[a-f0-9]{64}", item.name))
            and not item.parent.is_symlink()
            and item.is_file()
            and item.lstat().st_mtime < cutoff
        ):
            item.unlink(missing_ok=True)


@dataclass(slots=True)
class Journal:
    """A receipt is scoped to one project identity and one local session."""

    root: Path
    state: Path = field(default_factory=paths.state_dir)
    session: str = field(default_factory=lambda: secrets.token_hex(6))
    actions: list[dict[str, Any]] = field(default_factory=list)
    checks: dict[str, dict[str, Any]] = field(default_factory=dict)
    snapshot: dict[str, Any] = field(default_factory=dict)
    recovering: bool = False
    recorded: set[str] = field(default_factory=set)
    undo: dict[str, dict[str, Any]] = field(default_factory=dict)
    on_intent: Callable[[], None] | None = None
    available: Callable[[], bool] | None = None
    project: str = field(init=False)
    builds: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Bind storage to this project and expire old private data."""
        info = self.root.stat()
        self.project = _key(f"{self.root.resolve()}:{info.st_dev}:{info.st_ino}")
        _prune(self.directory.parent)

    @property
    def directory(self) -> Path:
        """Keep recovery data below the ordinary session export glob."""
        return self.state / "sessions" / "recovery" / self.session

    def bind(self, session: str) -> None:
        """Select one local session and reconcile pending writes.

        Raises:
            ValueError: invalid session, corrupt state or a different project.
        """
        if not re.fullmatch(r"[a-f0-9]{12}", session):
            raise ValueError("Invalid local session.")
        if self.session == session:
            return
        directory = self.directory.parent / session
        self._validate(directory)
        file = directory / "task.json"
        saved = self._load(file) if file.is_file() else {}
        self.session = session
        self.builds.clear()
        self.actions = saved.get("actions", [])
        self.recorded = set(saved.get("recorded", []))
        self.undo = saved.get("undo", {})
        self.checks = saved.get("checks", {})
        self.snapshot = saved.get("snapshot", {})
        self.recovering = bool(
            saved.get("recovering")
            or self.snapshot
            or any(a["status"] in {"pending", "uncertain"} for a in self.actions)
        )
        self.on_intent = None
        self.invalidate()

    @staticmethod
    def _validate(directory: Path) -> None:
        for path in (directory.parent.parent, directory.parent, directory, directory / "task.json"):
            if path.is_symlink():
                raise ValueError("Unsafe link in recovery data.")

    @contextlib.contextmanager
    def _saving(self) -> Generator[None]:
        with locked(self.state / "sessions.lock") if self.available else contextlib.nullcontext():
            if self.available and not self.available():
                raise ValueError("Session no longer available.")
            self._validate(self.directory)
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            yield

    def _load(self, file: Path) -> dict[str, Any]:
        if file.stat().st_size > MAX_STATE or file.stat().st_nlink != 1:
            raise ValueError("Invalid recovery record.")
        saved = obj(json.loads(file.read_bytes()))
        if (saved.get("version") != 1 and saved.get("version") != _ROLLED) or saved.get(
            "project"
        ) != self.project:
            raise ValueError("Recovery belongs to a different project. Start a new session.")
        if (
            not isinstance(saved.get("actions"), list)
            or not isinstance(saved.get("checks"), dict)
            or not isinstance(saved.get("snapshot"), dict)
            or any(
                not isinstance(c, dict) or "status" not in c or "kind" not in c
                for c in saved["checks"].values()
            )
        ):
            raise ValueError("Invalid recovery record.")
        if saved["version"] == 1:
            saved.pop("recorded", None)
            saved.pop("undo", None)
        else:
            recorded = saved.get("recorded")
            undo = saved.get("undo")
            if (
                not isinstance(recorded, list)
                or not all(
                    isinstance(key, str) and re.fullmatch(r"[a-f0-9]{64}", key) for key in recorded
                )
                or not isinstance(undo, dict)
                or any(not _valid_undo(path, row) for path, row in undo.items())
            ):
                raise ValueError("Invalid recovery history.")
        for action in saved["actions"]:
            if (
                not isinstance(action, dict)
                or not {"key", "op", "path", "before", "after", "status", "at"} <= action.keys()
            ):
                raise ValueError("Invalid action in recovery record.")
            if action["before"] and not re.fullmatch(r"[0-9a-f]{64}", action["before"]):
                raise ValueError("Invalid recovery preimage.")
            if action["status"] == "pending" and action["op"] == "write_file":
                saved["recovering"] = True
                self._reconcile(action)
        return saved

    def _reconcile(self, action: dict[str, Any]) -> None:
        rel = Path(action["path"])
        if rel.is_absolute():
            # A saved receipt cannot grant new access outside this session's folder.
            return
        if rel.anchor or ".." in rel.parts or not rel.parts:
            raise ValueError("Invalid recovery path.")
        current = self.root
        for part in rel.parts:
            current /= part
            if current.is_symlink():
                return
        try:
            if (
                current.is_file()
                and current.stat().st_size <= MAX_BYTES
                and digest(current.read_bytes()) == action["after"]
            ):
                action["status"] = "ok"
        except OSError:
            return

    def save(self, *, compact: bool = False) -> None:
        """Atomically store bounded local state.

        Raises:
            RecoveryBlockedError: the recovery record is full.
        """
        payload = {
            "version": 1,
            "project": self.project,
            "actions": self.actions,
            "checks": self.checks,
            "snapshot": self.snapshot,
            "recovering": self.recovering,
        }
        actions, recorded, undo = self.actions, self.recorded, self.undo
        if recorded or undo:
            payload.update(version=_ROLLED, recorded=sorted(recorded), undo=undo)
        previous = set[str]()
        if compact or len(actions) > MAX_ACTIONS or not _fits(payload):
            previous = self._preimages()
            # Keep the live receipt: finish() and the dispatch failure path both update it.
            # Publish the smaller history only after the atomic write succeeds.
            actions, recorded, undo = self._rollover()
            payload.update(version=_ROLLED, actions=actions, recorded=sorted(recorded), undo=undo)
            if len(actions) > MAX_ACTIONS or not _fits(payload):
                raise RecoveryBlockedError(
                    "recovery_full", "Recovery record is full. No receipts can be safely retired."
                )
        with self._saving():
            write_private_json(self.directory / "task.json", payload)
            self.actions, self.recorded, self.undo = actions, recorded, undo
            if previous:
                for key in previous - self._preimages():
                    blob = self.directory / key
                    with contextlib.suppress(OSError):
                        if not blob.is_symlink() and blob.stat().st_nlink == 1:
                            blob.unlink()

    def _preimages(self) -> set[str]:
        return {a["before"] for a in (*self.actions, *self.undo.values()) if a["before"]}

    def _rollover(self) -> tuple[list[dict[str, Any]], set[str], dict[str, dict[str, Any]]]:
        """Retain replay protection and the latest restorable edit for each path."""
        recent: list[dict[str, Any]] = []
        recorded, undo = self.recorded.copy(), self.undo.copy()
        for action in self.actions[:-1]:
            if action["status"] not in _SETTLED:
                recent.append(action)
                continue
            if action["status"] == "ok":
                recorded.add(_key(action["key"]))
            if action["status"] == "ok" and (path := action["path"]):
                undo.pop(path, None)
                if _valid_undo(path, action):
                    undo[path] = {k: action[k] for k in ("path", "before", "after", "at", "status")}
        recent.extend(self.actions[-1:])
        for entry in recent:
            if entry["status"] == "ok":
                undo.pop(entry["path"], None)
        return recent, recorded, undo

    def checkpoint(self, snapshot: dict[str, object]) -> None:
        """Keep only bounded request context, separate from receipts."""
        previous = self.snapshot.get("unfinished", self.snapshot)
        self.snapshot = {
            k: v
            for k, v in snapshot.items()
            if k in {"words", "steers", "summary", "ledger", "elapsed_s"}
        }
        if len(json.dumps(self.snapshot)) > MAX_STATE // 4:
            self.snapshot = {"partial": True, "words": str(snapshot.get("words", ""))[:4096]}
        if self.recovering and previous:
            self.snapshot["unfinished"] = previous
        self.save()

    def completed(self) -> None:
        """The next independent request no longer needs the interrupted brief."""
        self.snapshot = {}
        self.recovering = False
        self.save()

    def interrupted(self) -> None:
        """Require explicit reconciliation after an interrupted request."""
        self.recovering = True
        self.invalidate()
        self.save()

    def invalidate(self) -> None:
        """Expire passes without clearing known failures."""
        for check in self.checks.values():
            if check["status"] == "verified":
                check["status"] = "unverified"

    def unresolved(self) -> list[str]:
        """Describe unconfirmed receipts without paths, commands or arbitrary data."""
        labels = {"run_command": "Command", "write_file": "File edit"}
        return [
            f"{labels.get(action['op'], 'Action')} ({action['status']})"
            for action in self.actions
            if action["status"] in {"uncertain", "pending"}
        ]

    def check_ready(self, key: str | None, *, path: str = "") -> None:
        """Check before prompting and again when persisting the intent.

        Raises:
            RecoveryBlockedError: a prior action or capacity prevents this action.
        """
        if self.recovering and key is not None and _key(key) in self.recorded:
            raise RecoveryBlockedError(
                "already_recorded",
                "Already recorded. Inspect the current result instead of repeating it.",
            )
        for action in self.actions:
            if action["status"] in {"pending", "uncertain"} and (
                action["path"] == path or not path or not action["path"]
            ):
                raise RecoveryBlockedError(
                    "unresolved_action",
                    "An earlier action has no confirmed outcome. "
                    "Check the uncertain action before continuing.",
                )
            if self.recovering and action["key"] == key and action["status"] == "ok":
                raise RecoveryBlockedError(
                    "already_recorded",
                    "Already recorded. Inspect the current result instead of repeating it.",
                )

        if sum(a["status"] not in _SETTLED for a in self.actions) >= MAX_ACTIONS:
            raise RecoveryBlockedError(
                "recovery_full", "Recovery record is full. No receipts can be safely retired."
            )

    def begin(
        self,
        operation: str,
        key: str,
        *,
        path: str = "",
        before: bytes | None = None,
        after: bytes | None = None,
    ) -> None:
        """Persist the intent before dispatch. Refuse an unresolved replay.

        Raises:
            ValueError: an earlier action needs inspection or the recovery budget is full.
            OSError: the intent could not be stored.
        """
        self.check_ready(key, path=path)
        entry = {
            "op": operation,
            "key": key,
            "path": path,
            "status": "pending",
            "at": time.time(),
            "before": digest(before) if before is not None else "",
            "after": digest(after) if after is not None else "",
        }
        if operation == "write_file":
            self.observe(key, "behavior", "unverified", "not checked", "")
        if self.on_intent:
            self.on_intent()
            self.on_intent = None
        if before is not None:
            self._store_preimage(before)
        self.actions.append(entry)
        self.invalidate()
        try:
            self.save()
        except ValueError, OSError:
            # No operation has been dispatched. Do not invent an unfinished action.
            self.actions.pop()
            raise

    def _store_preimage(self, before: bytes) -> None:
        target = self.directory / digest(before)
        for compact in (False, True):
            if compact:
                self.save(compact=True)
            with self._saving():
                used = sum(
                    p.stat().st_size
                    for p in self.directory.iterdir()
                    if p.name != "task.json" and p != target and p.is_file()
                )
                if used + len(before) + MAX_STATE <= MAX_BYTES:
                    write_atomic_bytes(target, before, 0o600)
                    return
        raise ValueError("Recovery limit reached. No file changed.")

    def finish(self, status: str) -> None:
        """Record what happened once the attempted operation returned."""
        self.actions[-1]["status"] = status
        self.save()

    def restore(self, path: str, current: bytes) -> bytes:
        """Retrieve one exact preimage for the most recent edit.

        Raises:
            ValueError: the postimage changed or recovery expired.
        """
        history = [self.undo[path]] if path in self.undo else []
        for action in reversed([*history, *self.actions]):
            if action["path"] == path and action["status"] not in {"failed", "withheld"}:
                if (
                    action["status"] != "ok"
                    or action["after"] != digest(current)
                    or not action["before"]
                    or time.time() - action["at"] >= MAX_AGE
                ):
                    break
                self._validate(self.directory)
                file = self.directory / action["before"]
                if (
                    file.is_symlink()
                    or file.stat().st_nlink != 1
                    or file.stat().st_size > MAX_BYTES
                ):
                    break
                original = file.read_bytes()
                if digest(original) == action["before"]:
                    return original
                break
        raise ValueError("No matching preimage. Read the current file and review the change.")

    def observe(self, key: str, kind: str, status: str, actual: str, revision: str) -> None:
        """Only runner observations may pass checks. Keep defects across a blocked retest."""
        previous = self.checks.get(key)
        if previous and previous["status"] == "failed" and status == "blocked":
            previous["retest"] = "blocked"
        elif previous or len(self.checks) < MAX_CHECKS:
            self.checks[key] = {
                "kind": kind,
                "status": status,
                "actual": actual,
                "expected": "0" if kind == "exit" else "match",
                "source": revision,
                "build": "",
                "environment": "local",
                "scope": kind,
                "evidence": key,
            }
        self.save()

    def measure(
        self, args: dict[str, Any], values: dict[str, Any], source: str, build: str, *, stale: bool
    ) -> dict[str, Any]:
        """Compare one named measurement on the current snapshot, never result prose.

        Raises:
            ValueError: the evidence budget is exhausted.
        """
        metric = args["metric"]
        key = _key(json.dumps([args["requirement"], metric, args["expected"]]))
        actual = values.get(metric)
        expected = args["expected"]
        observed = type(actual) is int and bool(source and build) and not stale
        status = ("verified" if actual == expected else "failed") if observed else "blocked"
        if key not in self.checks and len(self.checks) >= MAX_CHECKS:
            raise ValueError("No space for more checks.")
        self.observe(key, "rendered", status, str(actual), source)
        row = self.checks[key]
        if status != "blocked" or row["status"] != "failed":
            row.update(
                scope=metric, build=build, expected=expected, actual=actual if observed else None
            )
            self.save()
        return row

    def summary(self) -> str:
        """Describe runner outcomes without sending any paths or file contents."""
        counts = [str(entry["op"]) + " " + str(entry["status"]) for entry in self.actions[-6:]]
        counts.extend(
            str(entry["kind"]) + " " + str(entry["status"]) for entry in self.checks.values()
        )
        return ", ".join(counts)
