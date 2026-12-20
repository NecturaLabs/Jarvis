"""Drive offline terminal and ACP sessions against the same private model relay."""

from __future__ import annotations

import json
import subprocess
import time
from copy import deepcopy
from dataclasses import dataclass
from typing import TYPE_CHECKING

from guide_eval import SOURCE

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path
    from typing import IO

    from guide_eval import Row


def shared(tools: list[Row]) -> list[Row]:
    """Restrict diagnosis to common schemas, never enabling an omitted tool."""
    result = []
    for item in deepcopy(tools):
        fn = item["function"]
        name = fn["name"]
        if (
            name.startswith(("redact_", "preview_"))
            or name.endswith("_document")
            or name == "serve_site"
        ):
            continue
        if name == "use_tools":
            groups = fn["parameters"]["properties"]["groups"]
            choices = groups["items"]["enum"]
            if "preview" in choices:
                choices.remove("preview")
                groups["maxItems"] = min(groups["maxItems"], len(choices))
                fn["description"] = fn["description"].replace(
                    " preview: Test a local page in an isolated browser.", ""
                )
            if not choices:
                continue
        result.append(item)
    return result


@dataclass
class FixtureReview:
    """One exact, disposable edit. No generic permission, command or second approval."""

    accepted: bool = False

    def review(self, params: Row) -> bool:
        """A mismatched path, before image, replacement or form never qualifies."""
        message = params.get("message")
        prefix = "Review the entire replacement.\n"
        if (
            self.accepted
            or params.get("mode") != "form"
            or not params.get("toolCallId")
            or not isinstance(message, str)
            or not message.startswith(prefix)
        ):
            return False
        try:
            diff = json.loads(message.removeprefix(prefix))
        except ValueError:
            return False
        return self._accept(diff)

    def permission(self, params: Row) -> bool:
        """Only accept a single displayed diff for the expected file."""
        call = params.get("toolCall") or {}
        if (
            not call.get("toolCallId")
            or call.get("status") != "pending"
            or call.get("kind") != "edit"
            or call.get("locations") != [{"path": "/home/me/project/main.py"}]
        ):
            return False
        content = call.get("content")
        return isinstance(content, list) and len(content) == 1 and self._accept(content[0])

    def _accept(self, diff: object) -> bool:
        if self.accepted:
            return False
        self.accepted = diff == {
            "type": "diff",
            "path": "/home/me/project/main.py",
            "oldText": SOURCE,
            "newText": SOURCE.replace("a - b", "a + b"),
        }
        return self.accepted


def terminal_answer(transcript: str) -> str:
    """Read the last turn only. Errors, prompts and tools are never answer text."""
    turn = transcript.removesuffix("You > ").rpartition("You > ")[2]
    _, marker, answer = ("\n" + turn).partition("\nJarvis > ")
    return answer.strip() if marker else ""


class PromptRejectedError(RuntimeError):
    """The editor returned an error for a prompt request."""


def request(  # ruff: ignore[complex-structure,too-many-parameters] - ACP frames and optional timing
    tx: IO[str],
    rx: IO[str],
    uid: int,
    method: str,
    params: Row,
    *,
    timing: Row | None = None,
    review: FixtureReview | None = None,
) -> Row:
    """Read ACP, denying each permission except an explicitly scripted fixture diff.

    Raises:
        PromptRejectedError: the editor rejected the prompt.
        RuntimeError: the editor closed or rejected setup.
    """

    def send(frame: Row) -> None:
        print(json.dumps({"jsonrpc": "2.0", **frame}), file=tx, flush=True)

    send({"id": uid, "method": method, "params": params})
    chunks = []
    for line in rx:
        frame = json.loads(line)
        if frame.get("method") == "session/request_permission":
            accepted = review is not None and review.permission(frame["params"])
            kind = "allow_once" if accepted else "reject_once"
            selected = next(o for o in frame["params"]["options"] if o["kind"] == kind)
            send(
                {
                    "id": frame["id"],
                    "result": {
                        "outcome": {"outcome": "selected", "optionId": selected["optionId"]}
                    },
                }
            )
        elif frame.get("method") == "elicitation/create":
            if review is not None and review.review(frame["params"]):
                send(
                    {
                        "id": frame["id"],
                        "result": {"action": "accept", "content": {"reviewed": True}},
                    }
                )
            else:
                send({"id": frame["id"], "result": {"action": "decline"}})
        elif frame.get("method") == "session/update":
            event = frame["params"]["update"]
            if event.get("sessionUpdate") == "agent_message_chunk":
                if timing is not None and not chunks:
                    timing["accepted_s"] = time.monotonic() - timing["launch"]
                chunks.append(event["content"]["text"])
        elif frame.get("id") == uid:
            if "error" in frame:
                if method == "session/prompt":
                    raise PromptRejectedError("Editor rejected fixture request")
                raise RuntimeError("Editor rejected fixture request")
            return {**frame["result"], "text": "".join(chunks)}
    raise RuntimeError("Editor closed during fixture request")


def editor(
    cmd: list[str],
    env: dict[str, str],
    prompts: list[str],
    timing: Row | None = None,
    review: FixtureReview | None = None,
) -> str:
    """Keep stdin open until the editor settles each turn.

    Raises:
        RuntimeError: the editor did not reach end_turn or shut down cleanly.
    """
    with subprocess.Popen(
        ["/usr/bin/timeout", "420", *cmd, "acp"],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
    ) as proc:
        tx, rx = proc.stdin, proc.stdout
        if tx is None or rx is None:
            raise RuntimeError("No editor pipes")
        caps = {"elicitation": {"form": {}}} if review is not None else {}
        request(tx, rx, 1, "initialize", {"clientCapabilities": caps})
        opened = request(tx, rx, 2, "session/new", {"cwd": "/home/me/project"})
        answer = ""
        try:
            for index, prompt in enumerate(prompts, 3):
                row = request(
                    tx,
                    rx,
                    index,
                    "session/prompt",
                    {"sessionId": opened["sessionId"], "prompt": prompt},
                    timing=timing if index == len(prompts) + 2 else None,
                    review=review if index == len(prompts) + 2 else None,
                )
                if row["stopReason"] != "end_turn":
                    raise RuntimeError("Editor did not finish")
                answer = row["text"]
        finally:
            tx.close()
            if proc.wait():
                raise RuntimeError("Editor exited with errors")
        return answer


def run(  # ruff: ignore[too-many-parameters] - session inputs and the relay budget signal
    channel: str,
    cmd: list[str],
    env: dict[str, str],
    folder: Path,
    case: Row,
    *,
    limited: Callable[[], bool] | None = None,
    review: FixtureReview | None = None,
    timing: Row | None = None,
) -> tuple[str, list[Row]]:
    """Use actual session memory and the disposable client's own terminal audit events.

    Raises:
        PromptRejectedError: the editor rejected a prompt before the budget ran out.
        ValueError: line mode requires a single prompt with no terminal commands.
    """
    prompts = [m["content"] for m in case.get("prior", []) if m["role"] == "user"] + [case["words"]]
    if timing is not None:
        timing["launch"] = time.monotonic()
    if channel == "editor":
        try:
            answer = editor(cmd, env, prompts, timing, review)
        except PromptRejectedError:
            if limited is None or not limited():
                raise
            # The relay has refused further inference. Keep receipts from before the cutoff.
            answer = ""
    else:
        if any(len(p.splitlines()) != 1 or p.lstrip().startswith(("/", "!")) for p in prompts):
            raise ValueError("Only ordinary single-line prompts can be evaluated in line mode")
        answer = terminal_answer(_terminal(cmd, env, prompts, timing))
        if timing is not None and not answer:
            timing.pop("accepted_s", None)
    if timing is not None:
        timing.pop("launch", None)
    audit = folder / "audit.jsonl"
    records = (
        [json.loads(line) for line in audit.read_text(encoding="utf-8").splitlines()]
        if audit.is_file()
        else []
    )
    return answer, [row for row in records if row.get("event") == "tool_outcome"]


def _terminal(cmd: list[str], env: dict[str, str], prompts: list[str], timing: Row | None) -> str:
    """Timestamp actual checked lines and preserve all output for scoring.

    Raises:
        RuntimeError: the client did not supply both pipes or exited abnormally.
    """
    with subprocess.Popen(
        ["/usr/bin/timeout", "420", *cmd, "--no-voice", "--continue"],
        env={**env, "NO_COLOR": "1"},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
    ) as proc:
        if proc.stdin is None or proc.stdout is None:
            raise RuntimeError("Missing terminal pipes")
        proc.stdin.write("\n".join([*prompts, "/exit", ""]))
        proc.stdin.close()
        lines = []
        for line in proc.stdout:
            if timing is not None and (line.startswith(("Jarvis > ", "You > Jarvis > "))):
                timing["accepted_s"] = time.monotonic() - timing["launch"]
            lines.append(line)
        if proc.wait():
            raise RuntimeError("Terminal exited abnormally")
        return "".join(lines)
