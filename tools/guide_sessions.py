"""Drive offline terminal and ACP sessions against the same private model relay."""

from __future__ import annotations

import json
import subprocess
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path
    from typing import IO

    from guide_eval import Row


class PromptRejectedError(RuntimeError):
    """The editor returned an error for a prompt request."""


def request(tx: IO[str], rx: IO[str], uid: int, method: str, params: Row) -> Row:
    """Read a complete ACP response while explicitly denying every permission request.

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
            denied = next(o for o in frame["params"]["options"] if o["kind"] == "reject_once")
            send(
                {
                    "id": frame["id"],
                    "result": {"outcome": {"outcome": "selected", "optionId": denied["optionId"]}},
                }
            )
        elif frame.get("method") == "elicitation/create":
            send({"id": frame["id"], "result": {"action": "decline"}})
        elif frame.get("method") == "session/update":
            event = frame["params"]["update"]
            if event.get("sessionUpdate") == "agent_message_chunk":
                chunks.append(event["content"]["text"])
        elif frame.get("id") == uid:
            if "error" in frame:
                if method == "session/prompt":
                    raise PromptRejectedError("Editor rejected fixture request")
                raise RuntimeError("Editor rejected fixture request")
            return {**frame["result"], "text": "".join(chunks)}
    raise RuntimeError("Editor closed during fixture request")


def editor(cmd: list[str], env: dict[str, str], prompts: list[str]) -> str:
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
        request(tx, rx, 1, "initialize", {"clientCapabilities": {}})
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
) -> tuple[str, list[Row]]:
    """Use actual session memory and the disposable client's own terminal audit events.

    Raises:
        PromptRejectedError: the editor rejected a prompt before the budget ran out.
        ValueError: line mode requires a single prompt with no terminal commands.
    """
    prompts = [m["content"] for m in case.get("prior", []) if m["role"] == "user"] + [case["words"]]
    if channel == "editor":
        try:
            answer = editor(cmd, env, prompts)
        except PromptRejectedError:
            if limited is None or not limited():
                raise
            # The relay has refused further inference. Keep receipts from before the cutoff.
            answer = ""
    else:
        if any(len(p.splitlines()) != 1 or p.lstrip().startswith(("/", "!")) for p in prompts):
            raise ValueError("Only ordinary single-line prompts can be evaluated in line mode")
        result = subprocess.run(
            [*cmd, "--no-voice", "--continue"],
            env={**env, "NO_COLOR": "1"},
            input="\n".join([*prompts, "/exit", ""]),
            capture_output=True,
            timeout=420,
            check=True,
            text=True,
            encoding="utf-8",
        )
        transcript = result.stdout.rpartition("You > ")[0]
        answer = transcript.rpartition("Jarvis > ")[2].strip()
    audit = folder / "audit.jsonl"
    records = (
        [json.loads(line) for line in audit.read_text(encoding="utf-8").splitlines()]
        if audit.is_file()
        else []
    )
    return answer, [row for row in records if row.get("event") == "tool_outcome"]
