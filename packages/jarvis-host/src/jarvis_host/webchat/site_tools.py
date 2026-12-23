"""The tool for Sites. A proposal reaches the server only when a request completes normally."""

import json
import re
from typing import TYPE_CHECKING, Any

from jarvis.artifacts import ARTIFACT_TEMPLATES, load_artifact_template
from jarvis.operations import (
    FileReference,
    Operation,
    OperationRefusedError,
    Result,
    current_request,
)
from jarvis.policy import Origin
from jarvis_host.webchat.proof import UNFINISHED
from jarvis_host.webchat.site_build import collect, fingerprint
from jarvis_host.webchat.site_store import (
    DEFAULT_TTL_HOURS,
    MAX_TTL_HOURS,
    MIN_TTL_HOURS,
    SITE_ID,
    SiteError,
    validate_ttl_hours,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis_host.webchat.proof import Proof


INCOMPLETE = "\n\nSites made no change. Final verification is incomplete."


class SiteTools:
    """One profile snapshot and at most one staged change per turn."""

    def __init__(self, proof: Proof, rows: list[dict[str, Any]]) -> None:
        """Keep only this turn's account inventory."""
        self.proof = proof
        self.rows = rows
        self.proposal: dict[str, object] = {}
        self.sequence = -1
        self.bound: tuple[int, str, str] | None = None

    def operation(self) -> Operation:
        """Offer a closed set of server operations without accepting account identifiers."""
        return Operation(
            "site_manage",
            "List/inspect Sites, load report/plan sidebar HTML (template), stage final build "
            f"after checks, or resume expired site ({DEFAULT_TTL_HOURS}h default, "
            f"{MAX_TTL_HOURS}h max).",
            {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "list",
                            "inspect",
                            "template",
                            "build",
                            "resume",
                            "rename",
                            "private",
                            "public",
                            "rollback",
                            "stop",
                        ],
                    },
                    "template": {"type": "string", "enum": list(ARTIFACT_TEMPLATES)},
                    "id": {"type": "string", "pattern": SITE_ID},
                    "path": {"type": "string", "maxLength": 512, "minLength": 1},
                    "title": {"type": "string", "maxLength": 200, "minLength": 1},
                    "ttl_hours": {
                        "type": "number",
                        "minimum": MIN_TTL_HOURS,
                        "maximum": MAX_TTL_HOURS,
                    },
                },
                "required": ["action"],
                "additionalProperties": False,
            },
            self.run,
            targets=(),
            audit_text=False,
            hashed=frozenset({"title", "path", "ttl_hours"}),
            side_effect=True,
            spoken_summary=lambda args: f"manage site {args.get('id', '')}",
        )

    def run(self, args: dict[str, Any]) -> Result:
        """Select a site only from the server-provided inventory.

        Raises:
            OperationRefusedError: the target, user intent or build is missing.
        """
        action = args["action"]
        if action == "list":
            return Result(
                json.dumps(self.rows, ensure_ascii=False),
                Origin.FILE if self.rows else Origin.TOOL_STATUS,
                file_report="sites",
                entries=tuple(
                    FileReference(str(row["path"]), "", "site_manage", "sites", str(row["path"]))
                    for row in self.rows
                ),
            )
        if action == "template":
            kind = args.get("template")
            if not isinstance(kind, str) or kind not in ARTIFACT_TEMPLATES:
                raise OperationRefusedError(f"Choose template: {', '.join(ARTIFACT_TEMPLATES)}.")
            return Result(load_artifact_template(kind))
        row = next((r for r in self.rows if r["id"] == args.get("id")), None)
        if row is None and (action != "build" or "id" in args):
            raise OperationRefusedError("List Sites and use the matching site ID.")
        if action == "inspect":
            return Result(json.dumps(row, ensure_ascii=False), Origin.FILE)
        request = current_request()
        proof = self.proof
        if (
            request is None
            or not request.owner_asked
            or request.scheduled
            or not proof.change_check
        ):
            raise OperationRefusedError("Sites needs a direct user request.")
        scope = proof.change_check(request)
        if scope == UNFINISHED:
            raise OperationRefusedError(
                "Jarvis could not check whether the user asked for this Sites change. Say so. "
                "They can ask again."
            )
        intent = proof.task.get("site")
        if (
            request.cancelled()
            or scope not in {"CHANGE", "FILES", "SHELL"}
            or not (intent == action or (intent == "public" and action == "build"))
        ):
            raise OperationRefusedError("The requested task does not include this Sites change.")
        return self._stage(args, row, intent or "")

    @staticmethod
    def _stage_ttl(args: dict[str, Any], plan: dict[str, object]) -> None:
        if "ttl_hours" not in args:
            return
        try:
            plan["ttl_hours"] = validate_ttl_hours(args["ttl_hours"])
        except SiteError as exc:
            raise OperationRefusedError(str(exc)) from exc

    def _stage_build(
        self, args: dict[str, Any], row: dict[str, Any] | None, intent: str
    ) -> tuple[dict[str, Any] | None, dict[str, object]]:
        proof = self.proof
        path = (
            str(args.get("path") or (row or {}).get("path", ""))
            .removeprefix("/workspace/")
            .removeprefix("./")
            .rstrip("/")
            .removesuffix("/index.html")
        )
        if row and row["path"] != path:
            raise OperationRefusedError("Use the site's own output folder.")
        row = next((r for r in self.rows if r["path"] == path), None)
        if not path or not proof.in_project(path) or not proof.preview_ready(path):
            raise OperationRefusedError(
                "Open the final build with browser_preview and resolve failed checks first."
            )
        try:
            build = fingerprint(collect(proof.edits.root, path))
        except (ValueError, OSError) as exc:
            raise OperationRefusedError(str(exc)) from exc
        if not proof.preview_content:
            raise OperationRefusedError("Fix preview errors and check the final build again.")
        if not proof.preview_ready(path) or proof.preview_content != build:
            raise OperationRefusedError("The output changed. Reopen the final build.")
        plan: dict[str, object] = {"action": "build", "path": path, "build": build}
        if not row:
            plan.update(
                visibility="public" if intent == "public" else "private",
                title=args.get("title", path),
            )
        self._stage_ttl(args, plan)
        return row, plan

    def _stage(self, args: dict[str, Any], row: dict[str, Any] | None, intent: str) -> Result:
        proof = self.proof
        action = args["action"]
        if action == "build":
            row, plan = self._stage_build(args, row, intent)
        else:
            plan = {"action": action}
            if action == "rename":
                if not args.get("title"):
                    raise OperationRefusedError("Supply the requested title.")
                plan["title"] = args["title"]
            elif action == "resume":
                self._stage_ttl(args, plan)
        words = self._bind(row, plan)
        self.bound = (proof.generation, words, intent)
        self.proposal = plan
        self.sequence = proof.record.sequence
        return Result(
            "Staged. The server adds the result and link to this same reply. Describe the work "
            "and checks only. Omit hosting status, internal steps and promises."
        )

    def _bind(self, row: dict[str, Any] | None, plan: dict[str, object]) -> str:
        proof = self.proof
        words = proof.task.get("words", "")
        named = [
            r
            for r in self.rows
            if any(_named(words, str(r[key])) for key in ("id", "path", "title"))
        ]
        if (row and named != [row]) or (not row and named):
            raise OperationRefusedError("Which site should change? Give its exact title or folder.")
        if (
            not row
            and not _named(words, str(plan["path"]))
            and not proof.changed_output(str(plan["path"]))
        ):
            raise OperationRefusedError("Choose the new site's verified output folder.")
        if row:
            plan.update(id=row["id"], revision=row["revision"])
        return words

    def deliver(
        self, reply: str, output: dict[str, object], *, verify: Callable[[], bool] | None = None
    ) -> str:
        """Send at most one matching proposal when the model actually completed its turn."""
        proof = self.proof
        intent = proof.task.get("site")
        if not self.proposal and intent not in {"build", "public"}:
            return reply
        if proof.complete and intent and (proposal := self.finish()):
            if proposal["action"] == "build" and (not verify or not verify()):
                return reply + "\n\nSites made no change. Completion was not verified."
            output["site_change"] = proposal
            return reply
        return reply + INCOMPLETE

    def finish(self) -> dict[str, object]:
        """Discard intermediate proposals after edits, failed checks or steering."""
        proof = self.proof
        if (
            not self.proposal
            or self.bound
            != (proof.generation, proof.task.get("words", ""), proof.task.get("site", ""))
            or self.sequence != proof.record.sequence
            or proof.record.pending
            or proof.record.reviews
        ):
            return {}
        if self.proposal["action"] == "build" and not proof.preview_ready(
            str(self.proposal["path"])
        ):
            return {}
        return self.proposal


def _named(words: str, name: str) -> bool:
    return bool(
        name
        and re.search(r"(?<![\w./-])" + re.escape(name) + r"(?![\w/-]|\.\w)", words, re.IGNORECASE)
    )
