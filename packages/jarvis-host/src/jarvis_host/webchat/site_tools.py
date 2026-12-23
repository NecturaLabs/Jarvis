"""The tool for Sites. A proposal reaches the server only when a request completes normally."""

import json
import re
from typing import TYPE_CHECKING, Any

from jarvis import contract
from jarvis.operations import (
    FileReference,
    Operation,
    OperationRefusedError,
    Result,
    current_request,
)
from jarvis.policy import Origin
from jarvis_host.webchat.proof import UNFINISHED, asks_back, instruction_text
from jarvis_host.webchat.site_build import collect, fingerprint
from jarvis_host.webchat.site_store import (
    VISIBILITY,
    SiteError,
    validate_ttl_hours,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis_host.webchat.proof import Proof


_SAID = contract.TEXTS["site_check"]
_NOT_ASKED = _SAID["not_asked"]
INCOMPLETE = "\n\n" + _SAID["incomplete"]
# How the check says that the user's words only point at a site, name one, or want another made.
_POINTS, _, _NEW = contract.GATE["web"]["tool"]["function"]["parameters"]["properties"][
    "site_meant"
]["enum"]


class SiteTools:
    """One profile snapshot and at most one staged change per turn."""

    def __init__(
        self,
        proof: Proof,
        rows: list[dict[str, Any]],
        chat_site: str = "",
        *,
        went_on: bool = False,
    ) -> None:
        """Keep only this turn's account inventory.

        `chat_site` is the address of the site that the chat's latest replies delivered, and
        `went_on` whether the chat has worked on something since.
        """
        self.proof = proof
        self.rows = rows
        self.chat_site = chat_site
        self.went_on = went_on
        self.asks_which = False
        self.proposal: dict[str, object] = {}
        self.sequence = -1
        self.bound: tuple[int, str, str] | None = None

    def operation(self) -> Operation:
        """Offer a closed set of server operations without accepting account identifiers."""
        return Operation.of(
            "site_manage",
            self.run,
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
        # What is hosted lies outside the workspace: only a build needs the right to change files.
        allows = {"CHANGE", "FILES", "SHELL"} | ({"COMMAND"} if action != "build" else set[str]())
        if (
            request.cancelled()
            or scope not in allows
            or not (intent == action or (action == "build" and intent in VISIBILITY))
        ):
            raise OperationRefusedError(_NOT_ASKED)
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
        if row and intent == "private":  # words that make a site private build only a new one
            raise OperationRefusedError(_NOT_ASKED)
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
        self.asks_which = False
        return Result(
            "Staged. The server adds the result and link to this same reply. Describe the work "
            "and checks only. Omit hosting status, internal steps and promises."
        )

    def _bind(self, row: dict[str, Any] | None, plan: dict[str, object]) -> str:
        proof = self.proof
        words = proof.task.get("words", "")
        if row:
            is_meant = self._meant(str(plan["action"]), words) == [row]
        else:
            is_meant = not self._told_in(words) or proof.task.get("site_meant") == _NEW
        if not is_meant:
            self.asks_which = True
            raise OperationRefusedError(_SAID["which"])
        if (
            not row
            and not _named(words, str(plan["path"]))
            and not proof.changed_output(str(plan["path"]))
        ):
            raise OperationRefusedError("Choose the new site's verified output folder.")
        if row:
            plan.update(id=row["id"], revision=row["revision"])
        return words

    def _named_in(self, words: str) -> list[dict[str, Any]]:
        """Return the sites that the words name by ID, title, address or folder."""
        return [
            r
            for r in self.rows
            if any(_named(words, str(r.get(key, ""))) for key in ("id", "title", "url"))
            or _names_folder(words, str(r["path"]))
        ]

    def _told_in(self, words: str) -> list[dict[str, Any]]:
        """Return those sites, and any whose folder is called like an ordinary word in the words."""
        named = self._named_in(words)
        return [r for r in self.rows if r in named or _named(words, str(r["path"]))]

    def _meant(self, action: str, words: str) -> list[dict[str, Any]]:
        """Return the site of the account that the words mean."""
        task = self.proof.task
        named = self._named_in(words)
        meant = task.get("site_meant")
        if meant == _NEW and action != "build":
            return []
        if meant != _POINTS or (named and task.get("constraints")):  # an answer may be a name alone
            return named
        # Where words only point, a name in them is an ordinary word, like that of a folder "site".
        pointed = self._pointed(action)
        return pointed if self._told_in(words) in ([], pointed) else []

    def _pointed(self, action: str) -> list[dict[str, Any]]:
        task = self.proof.task
        # Without a word of the user's for it, the check did not find how they mean it.
        said = task.get("site_words", "").strip("\"'“”„«» ")
        if not said or said not in instruction_text(task.get("words", "")):
            return []
        site = self._named_in(task.get("constraints", ""))  # what the request goes on with
        if not site and self.chat_site:
            site = [r for r in self.rows if r.get("url") == self.chat_site]
            # What was made since, here or in the chat, may be what everybody is to see.
            if action == "public" and (
                self.went_on or any(self.proof.looked_beside(str(r["path"])) for r in site)
            ):
                return []
        # "It" may also be something the chat has not hosted, which must not open another site.
        elif not site and action != "public" and len(self.rows) == 1:
            site = self.rows
        return site

    def deliver(
        self, reply: str, output: dict[str, object], *, verify: Callable[[], bool] | None = None
    ) -> str:
        """Send at most one matching proposal when the model actually completed its turn."""
        proof = self.proof
        intent = proof.task.get("site")
        if not self.proposal:
            wants_a_site = intent in {"build", "public"}
            if self.asks_which and (asks_back(reply) or not wants_a_site):
                return f"{_SAID['unchanged']}\n\n{reply}"  # whatever the reply claims
            if not wants_a_site:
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


def _names_folder(words: str, path: str) -> bool:
    """Whether the words name a site by its folder.

    One that is called like an ordinary word, as `site`, has to be written as a path: "take my
    recipe site offline" is not about it.
    """
    if not path.isalpha():
        return _named(words, path) or _named(words, f"/workspace/{path}")
    return any(_named(words, name) for name in (f"/workspace/{path}", f"./{path}", f"{path}/"))


def _named(words: str, name: str) -> bool:
    return bool(
        name
        and re.search(r"(?<![\w./-])" + re.escape(name) + r"(?![\w/-]|\.\w)", words, re.IGNORECASE)
    )
