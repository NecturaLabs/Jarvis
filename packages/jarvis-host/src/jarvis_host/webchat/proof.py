"""Private worker receipts and observations. A todo or an answer never enters this record."""

import hashlib
import json
from dataclasses import replace
from functools import partial
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from jarvis import paths
from jarvis.files import write_atomic
from jarvis.operations import (
    Operation,
    OperationError,
    OperationRefusedError,
    Registry,
    Result,
    UncertainOutcomeError,
    current_request,
    inert,
)
from jarvis.transcript import SESSION_ID
from jarvis_host.web.inspection import EXPECT, Observation
from jarvis_host.webchat.edits import MAX_COPIES, Edits, ReviewRequiredError, scan

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from jarvis.operations import Request
    from jarvis_host.pc.files import Boundary

WRITERS = {"write_file", "artifact_create", "artifact_delete", "artifact_update"}
CHECKS = {"run_command", "browser_preview", "browser_act", "browser_screenshot"}
TRANSIENT = {"switch_model", "todo_write", "think_harder", "no_action", "browser_act"}
INTERRUPTED = (
    "This run was interrupted. I couldn't reconcile the last action with its checkpoint. "
    "I stopped without repeating it. Inspect the workspace before continuing."
)
MAX_CHECKS = 32
MAX_RECEIPTS = 256
MAX_RECORD = 65536


def digest(value: object) -> str:
    """A private comparison key, never the user's words in telemetry."""
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


class Check(BaseModel):
    """An individual observation with the artifact and request it tested."""

    model_config = ConfigDict(extra="forbid", strict=True)
    attempt: int
    run: str
    kind: Literal["command", "page", "interaction", "capture", "change"]
    expected: str
    actual: str
    state: Literal["verified", "failed", "blocked", "unverified"]
    revision: str = ""
    build: str = ""
    previous_failure: str = ""
    case: str = ""


class Record(BaseModel):
    """One private journal, replaced on every request to the same chat."""

    model_config = ConfigDict(extra="forbid", strict=True)
    version: Literal[2] = 2
    run: str
    task: str
    pending: str = ""
    effects: list[str] = Field(default_factory=list, max_length=MAX_RECEIPTS)
    checks: list[Check] = Field(default_factory=list, max_length=MAX_CHECKS)
    counters: dict[str, int] = Field(default_factory=dict)
    step: int = 0
    sequence: int = 0
    revision: str = ""
    builds: list[str] = Field(default_factory=list, max_length=MAX_CHECKS)
    stale_builds: list[str] = Field(default_factory=list, max_length=MAX_CHECKS)
    checkpoint: str = ""
    write_refused: bool = False
    reviews: dict[str, str] = Field(default_factory=dict, max_length=MAX_COPIES)


def _binding(rec: Record) -> dict[str, object]:
    return {
        "run": rec.run,
        "step": rec.step,
        "effects": len(rec.effects),
        "digest": digest(rec.model_dump(exclude={"checkpoint"})),
    }


def _signature(op: Operation, args: dict[str, Any]) -> str:
    if op.name == "write_file":
        return digest(
            [
                op.name,
                args["path"],
                args.get("mode", "create"),
                args["content"],
                args.get("find", ""),
                bool(args.get("restore")),
            ]
        )
    fields = {k: v for k, v in args.items() if k in op.parameters["properties"]}
    if op.name == "run_command" and args.get("read_only"):
        fields["read_only"] = True
    return digest([op.name, fields])


class Proof:
    """One Web request, including mode switches, shares one bounded record and read set."""

    def __init__(  # ruff: ignore[too-many-parameters] - isolated profile, run identity and recovery state
        self,
        boundary: Boundary,
        *,
        root: Path,
        session: str,
        run: str,
        words: str,
        resume: dict[str, object] | None,
        recovering: bool,
        change_check: Callable[[Request], str] | None = None,
    ) -> None:
        """Read only this chat's state, with no preimages or browser handles restored."""
        self.edits = Edits(root, boundary)
        self.change_check = change_check
        self.file = (
            paths.xdg_state_home() / "jarvis" / "checks" / f"{session}.json"
            if SESSION_ID.fullmatch(session)
            else None
        )
        self.record = Record(run=run or uuid4().hex, task=digest(words))
        self.reconcile = False
        self.replayed: set[str] = set()
        self.active = False
        self.preview_stamp = self.preview_build = ""
        self.preview_path = ""
        self._load(resume, recovering=recovering)
        self.edits.reviews = self.record.reviews

    def _load(self, resume: dict[str, object] | None, *, recovering: bool) -> None:
        if self.file is None:
            self.reconcile = recovering
            return
        try:
            with self.file.open("rb") as source:
                prior = Record.model_validate_json(source.read(MAX_RECORD + 1))
        except FileNotFoundError:
            self.reconcile = recovering
            return
        except OSError, ValidationError:
            self.reconcile = recovering
            return
        if prior.run == self.record.run or recovering:
            same_request = (prior.run, prior.task) == (self.record.run, self.record.task)
            if (
                not (recovering and same_request)
                or prior.pending
                or resume is None
                or prior.checkpoint != digest(resume)
                or resume.get("proof") != _binding(prior)
            ):
                self.reconcile = True
                return
            self.record = prior
            self.replayed = set(prior.effects)
            self.active = bool(prior.effects or prior.checks)
        else:
            self.record.checks = [c for c in prior.checks if c.state != "verified"]
            self.record.builds = prior.builds
            self.record.stale_builds = prior.stale_builds
            self.record.revision = prior.revision
            if prior.revision and prior.revision != scan(self.edits.root).stamp:
                self._invalidate()
        for check in self.record.checks:
            if check.state == "verified" and (
                check.build or check.revision != scan(self.edits.root).stamp
            ):
                check.state = "unverified"

    def _save(self) -> None:
        if self.file is None:
            return
        data = self.record.model_dump_json()
        if len(data.encode()) > MAX_RECORD:
            msg = "The private receipt limit was reached. Stop and inspect the changes."
            raise OperationRefusedError(msg)
        try:
            write_atomic(self.file, data, 0o600)
        except OSError as exc:
            msg = "The private run record could not be saved."
            raise OperationRefusedError(msg) from exc

    def snapshot(self, snapshot: dict[str, object]) -> dict[str, object]:
        """Bind the exact checkpoint including its provenance to the last effect."""
        rec = self.record
        current = {**snapshot, "version": 2, "proof": _binding(rec)}
        rec.checkpoint = digest(current)
        self._save()
        return current

    def event(self, entry: dict[str, object], step: int) -> None:
        """Count one terminal audit event per attempt, independent of detail delivery."""
        event = entry.get("event")
        self.record.step = step
        refused = entry.get("op") in WRITERS and (
            event in {"tool_denied", "action_limit"}
            or (event == "tool_rejected" and "origin" in entry)
            or (event == "tool_call" and entry.get("not_run") is True)
        )
        if refused:
            self.record.write_refused = True
        if self.record.checkpoint and (refused or event in {"tool_call", "steer", "steered"}):
            # Until this step saves its provenance, an earlier snapshot is unsafe to replay.
            self.record.checkpoint = ""
            self._save()
        if event == "tool_result" and entry.get("ok") is True:
            return
        kind = {
            "tool_result": "unsuccessful",
            "tool_rejected": "denied",
            "tool_denied": "denied",
            "tool_repeated": "repeat",
            "tool_failed": "failed",
            "tool_uncertain": "uncertain",
            "action_limit": "denied",
            "tool_stopped": "stopped",
        }.get(str(event))
        if kind:
            counts = self.record.counters
            counts[kind] = counts.get(kind, 0) + 1

    def guidance(self) -> str:
        """Only host-owned labels may join the instructions."""
        pending = {
            c.expected for c in self.record.checks if c.state != "verified" and c.expected in EXPECT
        }
        if not pending:
            return ""
        return (
            "\nPrior preview checks need a fresh build or retest when requested: "
            + ", ".join(sorted(pending))
            + ".\n"
        )

    def registry(self, registry: Registry) -> Registry:
        """Use the same guard after every switch, preserving operation policy and lifecycle."""
        return registry.with_replaced(
            self._operation(op)
            for name in registry.names()
            if (op := registry.get(name)) is not None
        )

    def _operation(self, op: Operation) -> Operation:
        if op.name == "list_dir":
            return replace(op, run=partial(self.edits.discover, op), concurrent=False)
        if op.name == "read_file":
            return replace(op, run=partial(self.edits.read, op), concurrent=False)
        if op.name not in WRITERS | CHECKS and (not op.side_effect or op.name in TRANSIENT):
            return op
        if op.name in {"write_file", "artifact_update", "artifact_create"}:
            props = dict(op.parameters["properties"])
            desc = op.description
            if op.name == "artifact_create":
                props.pop("overwrite", None)
                desc = "Create a new requested artifact. Never save a review-only answer."
            else:
                props["review"] = {"type": "string", "pattern": "[0-9a-f]{16}"}
                desc += " Read all parts. Inspect removals and return the review code."
            if op.name == "write_file":
                props["restore"] = {
                    "type": "boolean",
                    "description": "Undo the last unchanged edit with replace and empty content.",
                }
            op = replace(
                op,
                parameters={**op.parameters, "properties": props},
                description=desc,
                targets=op.target_args,
                verbatim=op.verbatim | {"content"},
                hashed=op.hashed | {"content"},
            )
        return replace(op, run=partial(self._call, op), concurrent=False)

    def _checked(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        """Keep independent command and file restrictions for the current request.

        Raises:
            OperationRefusedError: no request for the proposed kind of change.
        """
        request = current_request()
        if request is None:
            raise OperationRefusedError("There is no current request.")
        scope = self.change_check(request) if self.change_check else "CHANGE"
        if name == "run_command" and scope in {"COMMAND", "CHANGE"}:
            if scope == "COMMAND" or self.record.write_refused or self.record.reviews:
                return {**args, "read_only": True}
            return args
        if name in WRITERS and scope in {"FILES", "CHANGE"}:
            return args
        msg = "This action is outside the requested workspace changes. Report what remains."
        raise OperationRefusedError(msg)

    def _call(self, op: Operation, args: dict[str, Any]) -> Result:
        try:
            return self._attempt(op, args)
        except OperationError as exc:
            if op.name in WRITERS and not isinstance(exc, ReviewRequiredError):
                self.record.write_refused = True
                self.record.checkpoint = ""
                self._save()
            raise

    def _attempt(self, op: Operation, args: dict[str, Any]) -> Result:
        rec = self.record
        name = op.name
        if name in WRITERS or name == "run_command":
            args = self._checked(name, args)
        effect = op.side_effect and name not in TRANSIENT
        signature = _signature(op, args)
        if effect:
            if rec.pending or signature in self.replayed or len(rec.effects) >= MAX_RECEIPTS:
                msg = "This action may already have run. Reconcile the workspace before continuing."
                raise OperationRefusedError(msg)
            rec.pending = signature
            rec.checkpoint = ""
            self._save()
        try:
            result = self._perform(op, args)
        except OperationError as exc:
            rec.pending = ""
            if name in CHECKS:
                self._add(
                    name,
                    args,
                    None,
                    "blocked" if isinstance(exc, OperationRefusedError) else "failed",
                )
            self._save()
            raise
        except UncertainOutcomeError:
            self._save()
            raise
        if effect:
            rec.effects.append(signature)
            rec.pending = ""
        if name in CHECKS:
            result = self._observe(name, args, result)
        self._save()
        return result

    def _perform(self, op: Operation, args: dict[str, Any]) -> Result:
        name = op.name
        root = self.edits.root
        if name in WRITERS:
            result = self.edits.write(op, args)
            self._invalidate()
            self.record.revision = scan(root).stamp
            self.active = True
            return result
        if name == "run_command":
            before = scan(root, copy_for=self.edits.boundary)
            try:
                result = op.run(args)
            finally:
                after = scan(root)
                if not before.stamp or before.stamp != after.stamp:
                    self._invalidate()
            changes = self.edits.compared(before, after)
            if args.get("read_only"):
                changes += " The workspace was read-only for this command."
            return replace(result, text=f"{result.text}\n{changes}")
        if name == "browser_preview":
            self.preview_stamp = self.preview_build = ""
            stamp = scan(root).stamp
            if self.record.revision and stamp != self.record.revision:
                self._invalidate()
            page = op.run(args)
            if isinstance(page, Observation) and page.build in self.record.stale_builds:
                msg = "This is the old build. Rebuild and retest on the next eligible request."
                raise OperationRefusedError(msg)
            if isinstance(page, Observation) and page.ok and stamp and stamp == scan(root).stamp:
                self.preview_stamp, self.preview_build = stamp, page.build
                self.preview_path = str(args.get("path", ""))
                self.record.builds = list(dict.fromkeys([*self.record.builds, page.build]))[
                    -MAX_CHECKS:
                ]
            return page
        preview = name == "browser_act" or (
            name == "browser_screenshot" and args.get("private_preview")
        )
        if preview and (not self.preview_stamp or self.preview_stamp != scan(root).stamp):
            raise OperationRefusedError("The workspace changed. Reopen the current build.")
        return op.run(args)

    def _invalidate(self) -> None:
        saved = self.record
        saved.stale_builds = list(dict.fromkeys([*saved.stale_builds, *saved.builds]))[-MAX_CHECKS:]
        saved.builds = []
        self.preview_stamp = self.preview_build = ""
        for check in self.record.checks:
            if check.state == "verified":
                check.state = "unverified"

    def _add(
        self,
        name: str,
        args: dict[str, Any],
        result: Result | None,
        state: Literal["failed", "blocked", "unverified"],
    ) -> Check:
        rec = self.record
        rec.sequence += 1
        self.active = True
        current = scan(self.edits.root).stamp
        if rec.revision and rec.revision != current and name != "browser_preview":
            self._invalidate()
        rec.revision = current
        kind = {
            "run_command": "command",
            "browser_preview": "page",
            "browser_act": "interaction",
            "browser_screenshot": "capture",
        }[name]
        expect = str(args.get("expect") or kind)
        build = result.build if isinstance(result, Observation) else ""
        actual = state
        if isinstance(result, Observation):
            actual = result.measured[:320]
        elif name == "run_command" and result is not None:
            actual = result.text.partition("\n")[0][:80]
        elif name == "browser_screenshot" and result is not None and result.ok:
            actual = "captured only"
        case = digest(
            [
                kind,
                expect,
                self.preview_path if kind == "interaction" else "",
                str(args.get("page", "")).split("/", 3)[-1],
                result.viewport if isinstance(result, Observation) else (),
                {
                    k: args[k]
                    for k in (
                        "command",
                        "path",
                        "action",
                        "key",
                        "dx",
                        "dy",
                        "width",
                        "height",
                        "role",
                        "name",
                    )
                    if k in args
                },
            ]
        )
        failed = next(
            (c for c in reversed(rec.checks) if c.case == case and c.state == "failed"), None
        )
        check = Check(
            attempt=rec.sequence,
            case=case,
            run=rec.run,
            kind=kind,
            expected=expect,
            actual=actual,
            state=state,
            revision=rec.revision,
            build=build,
            previous_failure=failed.actual if failed else "",
        )
        if len(rec.checks) >= MAX_CHECKS:
            oldest = next(
                (i for i, c in enumerate(rec.checks) if c.state in {"verified", "unverified"}), 0
            )
            rec.checks.pop(oldest)
        rec.checks.append(check)
        return check

    def _observe(self, name: str, args: dict[str, Any], result: Result) -> Result:
        check = self._add(name, args, result, "unverified" if result.ok else "failed")
        if not result.ok:
            if name == "run_command" and not result.text.startswith("Exit status "):
                check.state = "blocked"
            return result

        def delivered(body: str) -> None:
            if result.delivered:
                result.delivered(body)
            if inert(result.text) not in body or not check.revision:
                return
            command_ok = name == "run_command" and result.text.startswith("Exit status 0.\n")
            page_ok = (
                isinstance(result, Observation)
                and result.build
                and result.build == self.preview_build
                and check.revision == self.preview_stamp
                and (name == "browser_preview" or result.check in EXPECT)
            )
            if command_ok or page_ok:
                check.state = "verified"
                self.record.checks = [
                    prior
                    for prior in self.record.checks
                    if prior is check or prior.case != check.case or prior.state == "verified"
                ]
            self._save()

        return replace(result, delivered=delivered)

    def finish(self, reply: str) -> str:
        """Make missing or stale evidence visible even if the answer claims completion."""
        if not self.active:
            return reply
        rec = self.record
        if not rec.revision or scan(self.edits.root).stamp != rec.revision:
            self._invalidate()
        self._save()
        failed = {c.expected for c in rec.checks if c.state == "failed"}
        pending = {c.expected for c in rec.checks if c.state == "blocked"}
        notes: list[str] = []
        if failed:
            notes.append("Failed checks: " + ", ".join(sorted(failed)) + ".")
        if pending:
            notes.append(
                "Blocked checks: "
                + ", ".join(sorted(pending))
                + ". Rebuild and retest when permitted."
            )
        measured = {
            c.expected for c in rec.checks if c.kind == "interaction" and c.state == "verified"
        }
        if measured:
            notes.append(
                "Measured in the preview: "
                + ", ".join(sorted(measured))
                + ". Other behavior remains unverified."
            )
        elif any(c.kind != "command" for c in rec.checks):
            notes.append("Rendered behavior remains unverified.")
        elif any(c.state == "verified" for c in rec.checks):
            notes.append("The command exited successfully. Other behavior remains unverified.")
        else:
            notes.append("The result remains unverified.")
        if any(c.kind == "capture" for c in rec.checks):
            notes.append("A screenshot records a capture only.")
        return ("**Verification** " + " ".join(notes) + "\n\n" if notes else "") + reply
