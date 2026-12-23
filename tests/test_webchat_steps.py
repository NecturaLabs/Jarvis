"""The browser trace is an honest, bounded projection of audited operations."""

import json
from typing import TYPE_CHECKING

import pytest

from jarvis_host.webchat import steps
from jarvis_host.webchat.steps import MAX_STEPS, StepTrace, read_trace
from jarvis_host.webchat.store import Chats

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize("expected", ["failed", "unconfirmed", "stopped", "blocked", "done"])
def test_parallel_outcomes_match_ids_and_preserve_missing_confirmation(
    expected: str, tmp_path: Path
) -> None:
    trace = StepTrace()
    for number in (1, 2):
        trace.observe({"kind": "tool", "op": "read_file", "step_id": number})
    ended: dict[str, object] = {"kind": "tool_done", "step_id": 2, "outcome": expected}
    trace.observe(ended)
    trace.observe(ended | {"outcome": "done"})  # a second end cannot rewrite a row
    rows = read_trace(trace.saved())
    assert [row["status"] for row in rows] == ["unconfirmed", expected]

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


def _row(**event: object) -> list[steps.StepRow]:
    """What is kept of a call that is told so."""
    trace = StepTrace()
    trace.observe({"kind": "tool", "op": "read_file", "step_id": 2, **event})
    return read_trace(trace.saved())


def test_a_step_keeps_only_what_is_known() -> None:
    kept = {"step_id": 2, "action": "read", "label": "Reading a file", "status": "unconfirmed"}
    odd = {"detail": "private/secret.md", "label": "Injected", "command": "private"}
    assert _row(**odd, category="untrusted text") == [kept]
    assert _row(outcome="blocked") == [kept | {"status": "blocked"}]
    assert not _row(step_id=MAX_STEPS + 1)
    assert not _row(step_id=True)
    assert _row(op="unknown")[0]["label"] == "Using a tool"
    trace = StepTrace()
    trace.observe({"kind": "tool", "op": "read_file", "step_id": 1})
    trace.observe({"kind": "tool_done", "step_id": 1, "outcome": "made-up"})
    assert read_trace(trace.saved())[0]["status"] == "unconfirmed"


def test_what_a_call_gave_is_kept_with_it_whichever_is_told_first() -> None:
    trace = StepTrace()
    for number in (1, 2):
        trace.observe({"kind": "tool", "op": "run_command", "step_id": number})
    key = "sk-" + "a" * 30
    gave = {"summary": "line one", "output": f"line one\n{key}"}
    trace.observe({"kind": "tool_detail", "step_id": 1, **gave})
    trace.observe({"kind": "tool_done", "step_id": 1, "outcome": "done", "seconds": 2.5})
    trace.observe({"kind": "tool_done", "step_id": 2, "outcome": "failed"})
    trace.observe({"kind": "tool_detail", "step_id": 2, "summary": "Timed out after 15 s"})
    trace.observe({"kind": "tool_detail", "step_id": 2, "category": "stale"})
    trace.observe({"kind": "tool_detail", "step_id": 2, "category": "ok", "summary": "Later"})
    done, failed = read_trace(trace.saved())
    assert (done["status"], done["summary"], done["seconds"]) == ("done", "line one", 2.5)
    assert done["output"] == "line one\n[redacted]"
    assert (failed["status"], failed["summary"]) == ("failed", "Timed out after 15 s")
    assert failed["category"] == "stale"


def test_thinking_is_kept_with_how_long_it_took() -> None:
    trace = StepTrace()
    trace.observe({"kind": "thought", "step_id": 1, "text": "Search first.", "seconds": 2.3})
    kept = {"action": "thought", "label": "Thinking", "status": "done"}
    assert read_trace(trace.saved()) == [
        {**kept, "step_id": 1, "text": "Search first.", "seconds": 2.3}
    ]


def test_a_long_request_is_kept_within_a_bound() -> None:
    trace = StepTrace()
    assert not trace.saved()
    for number in range(1, 81):  # 80 whole outputs would be about 1 MB
        trace.observe({"kind": "tool", "op": "read_file", "step_id": number})
        trace.observe({"kind": "tool_detail", "step_id": number, "output": "x" * 12_000})
    saved = trace.saved()
    assert 0 < len(saved) <= 640_000
    assert len(read_trace(saved)) == 80
    for number in range(81, MAX_STEPS + 1):
        trace.observe({"kind": "tool", "op": "unknown", "step_id": number, "outcome": "blocked"})
    trace.observe({"kind": "tool_done", "step_id": MAX_STEPS, "outcome": "done"})
    kept = read_trace(trace.saved())
    # The oldest steps go first.
    assert (kept[-1]["step_id"], kept[-1]["status"]) == (MAX_STEPS, "blocked")
    assert 0 < len(kept) < MAX_STEPS
    assert len(trace.saved()) <= 640_000


def test_a_note_that_cannot_be_read_is_no_steps() -> None:
    assert read_trace("[" * 24_001) == []
    assert read_trace("not JSON") == []
    assert read_trace("{}") == []
    assert read_trace('[{"action":"read","status":"running"}]') == []


def test_what_names_the_service_set_up_is_masked_and_the_workspace_is_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(steps, "private_values", lambda: ("/srv/jarvis-state", "127.0.0.1:8888"))
    text = (
        "Traceback: /home/me/projects/x.py; /jarvis/src/jarvis/a.py; /profile/audit.jsonl\n"
        "search at http://127.0.0.1:8888/search, state /srv/jarvis-state/db, model 10.0.4.2:8090,\n"
        "tailnet pc.tail1234.ts.net and 100.68.1.2; fd12:3456:789a::1; /workspace/app/main.py"
        " and https://example.org/home/me"
    )
    clean = steps.mask(text)
    for hidden in (
        "/home/me/projects",
        "/jarvis/src",
        "/profile",
        "8888",
        "/srv/jarvis-state",
        "10.0.4.2",
        "ts.net",
        "100.68.1.2",
        "fd12",
    ):
        assert hidden not in clean
    assert "/workspace/app/main.py" in clean
    assert "https://example.org/home/me" in clean
    assert "/home/[user]" in clean
    # Jarvis's own preview, and where Jarvis itself is.
    assert steps.mask("http://127.0.0.1:46570/index.html") == "http://[internal address]/index.html"
    for path in ("/jarvis/packages/jarvis/src/module.py", "/jarvis/contracts/limits.json"):
        assert steps.mask(f"File {path}").startswith("File [jarvis]/")


def test_the_service_own_values_are_read_but_never_the_workspace() -> None:
    steps.private_values.cache_clear()
    values = steps.private_values()
    assert values
    kept = {"/", "/workspace", "/tmp", "/usr"}  # ruff: ignore[hardcoded-temp-file] - never masked
    assert not any(value in kept for value in values)
    assert all(len(value) >= 6 for value in values)


def test_a_saved_step_of_a_tool_the_log_hides_is_hidden_when_the_chat_loads() -> None:
    # Chats saved before todo_write was hidden still held its row (2026-12-09).
    saved = [
        {
            "step_id": "3",
            "action": "other",
            "label": "Using a tool",
            "status": "done",
            "name": "Todo write",
            "call": 'todos=[{"content": "Find sources", "status": "in_progress"}]',
            "input": 'todos: [{"content": "Find sources", "status": "in_progress"}]',
            "summary": "The todo list is updated: 1 task, 0 done.",
            "output": "The todo list is updated: 1 task, 0 done.",
            "seconds": "0.0",
        },
    ]
    assert read_trace(json.dumps(saved)) == []


def test_compaction_and_restart_notes_survive_a_reload() -> None:
    trace = StepTrace()
    trace.observe({"type": "compacted", "before": 10000, "after": 2000})
    trace.observe({"type": "resumed"})
    assert [item["action"] for item in read_trace(trace.saved())] == ["note", "note"]
    assert not trace.acted()


def test_a_coloured_key_in_a_command_s_output_is_masked() -> None:
    assert steps.mask("\x1b[32msk-abc123def456\x1b[0m ok") == "[redacted] ok"
