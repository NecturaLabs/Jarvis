"""Per-turn editor decisions and tool evidence. The shared runtime admits each action first."""

from __future__ import annotations

import json
import re
import threading
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from jarvis.client.gate import project_path
from jarvis.client.trust import display_folder
from jarvis.policy import action_hash
from jarvis.tui.console import sanitize_terminal

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from jarvis.agent import CallShown
    from jarvis.client.acp_session import Session

type Frame = dict[str, Any]
_MAX_REVIEW = 32 * 1024
_SECRET = re.compile(r"(?i)\b[\w-]*(?:token|api[_-]?key|password|secret)\s*[\"']?\s*[:=]\s*\S+")
_KINDS = {
    "write_file": "edit",
    "read_file": "read",
    "run_command": "execute",
    "search_files": "search",
    "list_files": "search",
    "workspace_write": "edit",
    "workspace_delete": "delete",
}


def _safe(value: str) -> bool:
    return (
        display_folder(value) == value
        and not _SECRET.search(value)
        and not re.search(r"(?i)\bauthorization\s*:\s*\S+", value)
        and "\r" not in value.replace("\r\n", "")
        and not re.search(r"(?i)--[\w-]*(?:password|token|key|secret)\s+\S+", value)
        and all(c.isprintable() or c in "\n\r\t" for c in value)
    )


def _text(text: str) -> Frame:
    return {"type": "content", "content": {"type": "text", "text": text}}


def _detail(call: CallShown) -> str:
    if call.op == "run_command" and (match := re.match(r"exit (-?\d+)\b", call.text or "")):
        label = "Direct check" if call.args.get("mode") == "check" else "Shell"
        return f"{label} exit {match[1]}."
    if call.ok:
        return ""
    # Results can contain arbitrary file text, command output or a server traceback.
    message = call.text or ""
    if "refused" in message.lower():
        return "Permission refused. No action taken."
    if "changed" in message.lower() or "revision" in message.lower():
        return "The target changed. Inspect its current contents."
    return "Could not complete this action. Check its target and permissions."


@dataclass(slots=True)
class Decision:
    """A response is consumed at most once, by the request that issued its random ID."""

    ready: threading.Event = field(default_factory=threading.Event)
    result: Frame = field(default_factory=dict)


@dataclass(slots=True)
class Tools:
    """Bind decisions and paired updates to a single prompt."""

    session: Session
    send: Callable[[Frame], None]
    form: bool
    cancel: threading.Event = field(default_factory=threading.Event)
    active: dict[str, deque[str]] = field(default_factory=lambda: defaultdict(deque))
    pending: dict[str, Decision] = field(default_factory=dict)
    failure: tuple[int, str] | None = None

    def update(self, update: Frame) -> None:
        """Send evidence without exposing tool arguments, hidden reasoning or raw results."""
        self.send(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": self.session.sid, "update": update},
            }
        )

    def stop(self) -> None:
        """Interrupt waiting decisions as well as cooperative runtime work."""
        self.cancel.set()
        for decision in self.pending.copy().values():
            decision.ready.set()

    def resolve(self, key: str, response: Frame) -> bool:
        """Accept only the matching reply, dropping malformed or unsupported answers."""
        decision = self.pending.pop(key, None)
        if not decision:
            return False
        result = response.get("result")
        if (
            response.get("jsonrpc") == "2.0"
            and set(response) == {"jsonrpc", "id", "result"}
            and isinstance(result, dict)
        ):
            decision.result = result
        decision.ready.set()
        return True

    def _ask(self, method: str, params: Frame) -> Frame:
        key = uuid.uuid4().hex
        decision = self.pending[key] = Decision()
        try:
            if self.cancel.is_set() or not self.session.valid():
                return {}
            self.send(
                {
                    "jsonrpc": "2.0",
                    "method": method,
                    "id": key,
                    "params": {"sessionId": self.session.sid, **params},
                }
            )
            if not decision.ready.wait(self.session.cfg.chat.ask_timeout_s or None):
                return {}
            if self.cancel.is_set() or not self.session.valid():
                return {}
            return decision.result
        finally:
            self.pending.pop(key, None)

    def _call(self, op: str, args: Mapping[str, Any], digest: str) -> Frame:
        key = uuid.uuid4().hex
        self.active[digest].append(key)
        title = op.replace("_", " ") if re.fullmatch(r"[a-z_]{1,64}", op) else "Tool"
        call: Frame = {
            "toolCallId": key,
            "title": title,
            "kind": _KINDS.get(op, "other"),
            "status": "in_progress",
        }
        if (
            op in {"read_file", "write_file", "list_files", "search_files"}
            and self.session.runtime.gate.allowed()
        ):
            try:
                path = project_path(self.session.runtime.folder, str(args.get("path", ".")))
            except OSError, ValueError:
                return call
            if _safe(str(path)) and str(path).isprintable():
                call["locations"] = [{"path": str(path)}]
        return call

    def shown(self, call: CallShown) -> None:
        """Match repeated calls in admission order. Only publish safe outcome details."""
        if call.op == "no_action":
            return
        queue = self.active.get(call.digest)
        if call.text is None or not queue:
            initial = self._call(call.op, call.args, call.digest)
            self.update({"sessionUpdate": "tool_call", **initial})
            if call.text is None:
                return
        key = self.active[call.digest].popleft()
        update: Frame = {
            "sessionUpdate": "tool_call_update",
            "toolCallId": key,
            "status": "completed" if call.ok else "failed",
        }
        if detail := _detail(call):
            update["content"] = [_text(detail)]
        self.update(update)

    def settle(self) -> None:
        """No tool remains in progress after a stopped or failed turn."""
        for pending in self.active.values():
            while pending:
                self.update(
                    {
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": pending.popleft(),
                        "status": "failed",
                        "content": [_text("Interrupted. Check the result before retrying.")],
                    }
                )

    def _permission(self, call: Frame) -> bool:
        option = uuid.uuid4().hex
        self.update({"sessionUpdate": "tool_call", **call})
        result = self._ask(
            "session/request_permission",
            {
                "toolCall": call,
                "options": [
                    {"optionId": uuid.uuid4().hex, "name": "Deny", "kind": "reject_once"},
                    {"optionId": option, "name": "Allow once", "kind": "allow_once"},
                ],
            },
        )
        outcome = result.get("outcome")
        return (
            isinstance(outcome, dict)
            and outcome.get("outcome") == "selected"
            and outcome.get("optionId") == option
        )

    def edit(self, args: Frame, old: str | None, new: str) -> bool:
        """Ask about exactly the preimage and postimage held by project.Edit."""
        if len(old or "") + len(new) > _MAX_REVIEW or not _safe(old or "") or not _safe(new):
            return False
        call = self._call("write_file", args, action_hash("write_file", args))
        if "locations" not in call:
            self.active[action_hash("write_file", args)].pop()
            return False
        path = call["locations"][0]["path"]
        diff = {"type": "diff", "path": path, "oldText": old, "newText": new}
        call.update(title=f"Edit {path}", content=[diff], kind="edit")
        if old is None or args.get("mode") != "write":
            return self._permission(call)
        # An editor can select allow_once automatically. A replacement requires a review form.
        self.update({"sessionUpdate": "tool_call", **call})
        if not self.form:
            return False
        result = self._ask(
            "elicitation/create",
            {
                "mode": "form",
                "toolCallId": call["toolCallId"],
                "message": "Review this entire replacement before accepting.\n"
                + json.dumps(diff, ensure_ascii=True),
                "requestedSchema": {
                    "type": "object",
                    "required": ["reviewed"],
                    "properties": {
                        "reviewed": {
                            "type": "boolean",
                            "title": "I reviewed and approve this replacement",
                            "default": False,
                        }
                    },
                },
            },
        )
        content = result.get("content")
        return (
            result.get("action") == "accept"
            and isinstance(content, dict)
            and content.get("reviewed") is True
        )

    def action(self, op: str, args: Frame, label: str) -> bool:
        """Keep service actions independent of project approval and local command settings."""
        if not _safe(label) or any(
            not _safe(value) for value in args.values() if isinstance(value, str)
        ):
            return False
        raw = json.dumps(args, ensure_ascii=False, sort_keys=True)
        if len(raw) > _MAX_REVIEW or not _safe(raw) or sanitize_terminal(raw) != raw:
            return False
        call = self._call(op, args, action_hash(op, args))
        if op == "run_command":
            title = "Run direct check" if args.get("mode") == "check" else "Run shell command"
            call.update(title=title + " outside a sandbox", kind="execute")
        elif not op.startswith("preview_"):
            call["title"] = label or "Remote " + call["title"]
        call["content"] = [_text(raw)]
        return self._permission(call)
