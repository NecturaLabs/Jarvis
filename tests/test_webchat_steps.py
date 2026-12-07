"""The browser trace is an honest, bounded projection of audited operations."""

import json
from typing import TYPE_CHECKING

import pytest

from jarvis.webchat.sandbox import clean_step
from jarvis.webchat.steps import MAX_STEPS, OperationSteps, StepTrace, read_trace
from jarvis.webchat.store import Chats

if TYPE_CHECKING:
    from pathlib import Path


def test_safe_targets_without_private_inputs_or_output() -> None:
    activity = OperationSteps()
    inputs = [
        ("web_read", {"url": "https://user:password@docs.example.org/private?token=secret"}),
        ("web_read", {"result": 4}),
        ("read_file", {"path": "/workspace/app/README.md", "content": "secret"}),
        ("read_file", {"path": "/home/owner/private.md"}),
        ("read_file", {"path": "../private.md"}),
        ("read_file", {"path": ".env"}),
        ("run_command", {"command": "echo secret"}),
        ("web_search", {"query": "secret words"}),
        ("web_read", {"url": "https://[broken"}),
        ("browser_open", {"url": "file:///private"}),
    ]
    rows = [activity.event({"event": "tool_call", "op": op, "args": args}) for op, args in inputs]
    assert all(rows)
    assert [row.get("detail") for row in rows if row is not None] == [
        "docs.example.org",
        "Search result #4",
        "README.md",
        None,
        None,
        None,
        None,
        None,
        None,
        None,
    ]
    assert "secret" not in json.dumps(rows)
    assert activity.event({"event": "tool_call", "op": "no_action"}) is None
    assert activity.event({}) is None


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        ("tool_failed", "failed"),
        ("tool_uncertain", "unconfirmed"),
        ("tool_stopped", "stopped"),
        ("action_limit", "blocked"),
        ("tool_result", "done"),
    ],
)
def test_parallel_outcomes_match_ids_and_preserve_missing_confirmation(
    event: str, expected: str, tmp_path: Path
) -> None:
    operations = OperationSteps()
    trace = StepTrace()
    for digest in ("first", "second"):
        raw = operations.event({"event": "tool_call", "op": "read_file", "action": digest})
        assert raw is not None
        clean = clean_step(raw)
        assert clean is not None
        trace.observe(clean)
    result = operations.event(
        {"event": event, "op": "read_file", "action": "second", "ok": True, "text": "private"}
    )
    assert result is not None
    assert result["step_id"] == 2
    assert result["outcome"] == expected
    assert "private" not in json.dumps(result)
    clean = clean_step(result)
    assert clean is not None
    trace.observe(clean)
    trace.observe(clean)  # a duplicate result cannot rewrite a row
    rows = read_trace(trace.saved())
    assert [row["status"] for row in rows] == ["unconfirmed", expected]
    assert operations.event({"event": "tool_result", "op": "read_file", "action": "second"}) is None

    history = Chats(tmp_path / "self" / "chat.sqlite3")
    key = "a" * 32
    history.add(key, "Title", "Question", "Answer", 1, activity=trace.saved())
    raw_chat = history.get(key)
    detail = history.get(key, with_images=True)
    assert raw_chat is not None
    assert "steps" not in raw_chat[1][-1]
    assert detail is not None
    assert detail[1][-1]["steps"] == rows
    assert Chats(tmp_path / "other" / "chat.sqlite3").get(key, with_images=True) is None
    assert history.delete(key)
    assert history.get(key, with_images=True) is None


def test_sandbox_boundary_drops_unknown_metadata() -> None:
    assert clean_step({"kind": "tool_done", "step_id": True, "outcome": "done"}) is None
    assert clean_step({"kind": "tool_done", "step_id": 1, "outcome": "made-up"}) is None
    assert clean_step({"kind": "tool", "op": "read_file", "step_id": 777}) is None
    assert clean_step(
        {
            "kind": "tool",
            "op": "read_file",
            "step_id": 2,
            "detail": "private/secret.md",
            "label": "Injected",
            "command": "private",
            "outcome": "blocked",
        }
    ) == {
        "kind": "tool",
        "op": "read_file",
        "step_id": 2,
        "action": "read",
        "label": "Reading a file",
        "outcome": "blocked",
    }
    assert read_trace("[" * 24_001) == []
    assert read_trace("not JSON") == []
    assert read_trace("{}") == []
    assert read_trace('[{"action":"read","status":"running"}]') == []


def test_projection_is_bounded_and_ignores_unmatched_events() -> None:
    operations = OperationSteps()
    trace = StepTrace()
    assert not trace.saved()
    for index in range(MAX_STEPS):
        raw = operations.event({"event": "tool_rejected", "op": "unknown", "action": str(index)})
        assert raw is not None
        assert not raw["op"]
        trace.observe(raw)
    assert operations.event({"event": "tool_call", "op": "read_file"}) is None
    trace.observe({"kind": "tool_done", "step_id": 1, "outcome": "done"})
    assert all(row["status"] == "blocked" for row in read_trace(trace.saved()))
    assert len(read_trace(trace.saved())) == MAX_STEPS


def test_rejected_preparation_never_claims_later_success() -> None:
    ops = OperationSteps()
    trace = StepTrace()
    key = {"op": "read_file", "action": "same"}
    assert ops.event({"event": "tool_failed", **key}) is None  # prepare ran first
    blocked = ops.event({"event": "tool_call", "not_run": True, **key})
    retry = ops.event({"event": "tool_call", **key})
    assert blocked is not None
    assert retry is not None
    trace.observe(blocked)
    trace.observe(retry)
    finished = ops.event({"event": "tool_result", "ok": True, **key})
    assert finished is not None
    trace.observe(finished)
    assert [row["status"] for row in read_trace(trace.saved())] == ["blocked", "done"]


@pytest.mark.parametrize(
    ("op", "action", "label"),
    [
        ("memory_save", "memory", "Saving to memory"),
        ("memory_search", "memory", "Searching memory"),
        ("memory_forget", "memory", "Forgetting a memory"),
        ("remember", "note", "Updating instructions"),
    ],
)
def test_memory_and_instruction_changes_are_named_not_hidden_as_a_tool(
    op: str, action: str, label: str
) -> None:
    raw = OperationSteps().event({"event": "tool_call", "op": op, "args": {"text": "secret"}})
    assert raw == {"kind": "tool", "label": label, "op": op, "action": action, "step_id": 1}
    clean = clean_step(raw)
    assert clean is not None
    trace = StepTrace()
    trace.observe(clean)
    trace.observe({"kind": "tool_done", "step_id": 1, "outcome": "done"})
    assert read_trace(trace.saved()) == [
        {"step_id": 1, "action": action, "label": label, "status": "done"}
    ]
