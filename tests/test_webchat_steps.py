"""The browser trace is an honest, bounded projection of audited operations."""

import json
from typing import TYPE_CHECKING

import pytest

from jarvis.agent.hooks import CallShown, Progress
from jarvis_host.webchat import steps
from jarvis_host.webchat.sandbox import WorkerEvents, clean_step
from jarvis_host.webchat.steps import MAX_STEPS, OperationSteps, StepTrace, read_trace
from jarvis_host.webchat.store import Chats

if TYPE_CHECKING:
    from pathlib import Path


def test_a_call_shows_its_arguments_masked_and_its_safe_target() -> None:
    activity = OperationSteps()
    inputs = [
        ("web_read", {"url": "https://user:password@docs.example.org/page"}),
        ("web_read", {"result": 4}),
        ("read_file", {"path": "/workspace/app/README.md"}),
        ("read_file", {"path": ".env"}),
        ("run_command", {"command": "echo hello\nls"}),
        ("web_search", {"query": "python release"}),
        ("show_image", {"image": 2, "caption": "A cat"}),
    ]
    rows = []
    for op, args in inputs:
        assert activity.call(CallShown(op, args, op)) is None  # kept for the audit event
        rows.append(activity.event({"event": "tool_call", "op": op, "action": op, "args": args}))
    assert all(rows)
    assert [(row["name"], row["call"]) for row in rows if row is not None] == [
        ("Fetch", "[redacted]@docs.example.org/page"),
        ("Fetch", "search result #4"),
        ("Read", "/workspace/app/README.md"),
        ("Read", ".env"),
        ("Bash", "echo hello ls"),
        ("Search", '"python release"'),
        ("Show image", "image=2, caption=A cat"),
    ]
    assert rows[4] is not None
    assert rows[4]["input"] == "command: echo hello\nls"
    assert "password" not in json.dumps(rows)
    assert [row.get("detail") for row in rows if row is not None][:4] == [
        "docs.example.org",
        "Search result #4",
        "README.md",
        None,
    ]
    assert activity.event({"event": "tool_call", "op": "no_action"}) is None
    # The page shows the todo list itself; its calls' JSON and the model's note are no step.
    activity.call(CallShown("todo_write", {"todos": []}, "t"))
    assert activity.event({"event": "tool_call", "op": "todo_write", "action": "t"}) is None
    assert activity.event({}) is None
    activity.call(CallShown("no_action", {"reason": "chat"}, "n"))
    assert not activity.given  # a call that is never a step keeps nothing


def test_a_result_reaches_its_step_whether_told_before_or_after_its_outcome() -> None:
    times = iter([10.0, 11.0, 12.5, 21.0])
    ops = OperationSteps(clock=lambda: next(times))
    trace = StepTrace()
    for digest in ("ok", "bad"):
        ops.call(CallShown("run_command", {"command": digest}, digest))
        trace.observe(
            clean_step(ops.event({"event": "tool_call", "op": "run_command", "action": digest}))
            or {}
        )
    # The result of a call that ran is told before its audit event ...
    detail = ops.call(CallShown("run_command", {}, "ok", "line one\nsk-" + "a" * 30, ok=True))
    assert detail is not None
    assert detail["summary"] == "line one"
    assert "[redacted]" in str(detail["output"])
    done = ops.event({"event": "tool_result", "op": "run_command", "action": "ok", "ok": True})
    assert done is not None
    assert done["seconds"] == pytest.approx(2.5)
    # ... and a failure's after it.
    failed = ops.event({"event": "tool_failed", "op": "run_command", "action": "bad"})
    late = ops.call(CallShown("run_command", {}, "bad", "Timed out after 15 s", ok=False))
    for raw in (detail, done, failed, late):
        assert raw is not None
        clean = clean_step(raw)
        assert clean is not None
        trace.observe(clean)
    rows = read_trace(trace.saved())
    assert [(row["status"], row.get("summary")) for row in rows] == [
        ("done", "line one"),
        ("failed", "Timed out after 15 s"),
    ]
    assert rows[0]["seconds"] == pytest.approx(2.5)
    assert ops.call(CallShown("run_command", {}, "ok", "again")) is None  # told once


def test_thinking_is_a_step_with_how_long_it_took() -> None:
    ops = OperationSteps()
    ops.progress(Progress("thinking", 40, 1.0))
    ops.progress(Progress("thinking", 90, 2.3))
    ops.progress(Progress("reply", 120, 3.0))
    raw = ops.thought("  Search first.  ")
    assert raw == {"kind": "thought", "step_id": 1, "text": "Search first.", "seconds": 2.3}
    assert ops.thought("   ") is None
    trace = StepTrace()
    clean = clean_step(raw)
    assert clean == raw
    trace.observe(clean)
    assert read_trace(trace.saved()) == [
        {
            "step_id": 1,
            "action": "thought",
            "label": "Thinking",
            "status": "done",
            "text": "Search first.",
            "seconds": 2.3,
        }
    ]


def test_long_output_is_cut_with_a_note_and_saved_steps_stay_bounded() -> None:
    ops = OperationSteps()
    trace = StepTrace()
    for n in range(80):  # 80 whole outputs would be about 1 MB, over what one reply keeps
        ops.call(CallShown("read_file", {"path": f"f{n}"}, str(n)))
        trace.observe(
            clean_step(ops.event({"event": "tool_call", "op": "read_file", "action": str(n)})) or {}
        )
        detail = ops.call(CallShown("read_file", {}, str(n), "x" * 50_000))
        assert detail is not None
        assert str(detail["output"]).endswith("38,000 more characters not shown")
        trace.observe(clean_step(detail) or {})
    saved = trace.saved()
    assert 0 < len(saved) <= 640_000
    assert len(read_trace(saved)) == 80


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
    assert clean_step({"kind": "tool", "op": "read_file", "step_id": MAX_STEPS + 1}) is None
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
    saved = read_trace(trace.saved())
    assert all(row["status"] == "blocked" for row in saved)
    # A run's log is bounded by bytes, not by a count it reaches: the oldest steps go first.
    assert 0 < len(saved) <= MAX_STEPS
    assert len(trace.saved()) <= 640_000
    assert saved[-1]["step_id"] == MAX_STEPS


def test_a_call_with_wrong_arguments_shows_them_and_why_it_was_not_run() -> None:
    # Three bare "Fetch: Not run" rows said nothing of the `path` the model wrote for `url`.
    ops = OperationSteps()
    trace = StepTrace()
    ops.call(CallShown("web_read", {"path": "https://example.org/faq"}, ""))
    reason = "unknown argument 'path' (its arguments: 'result', 'url')"
    row = ops.event({"event": "tool_rejected", "op": "web_read", "reason": reason})
    assert row is not None
    assert row["outcome"] == "blocked"
    assert row["call"] == "https://example.org/faq"
    assert row["summary"] == "Unknown argument 'path' (its arguments: 'result', 'url')"
    cleaned = clean_step({"kind": "tool", **{k: v for k, v in row.items() if k != "kind"}})
    assert cleaned is not None
    assert cleaned["summary"] == row["summary"]
    trace.observe(row)
    (saved,) = read_trace(trace.saved())
    assert saved["summary"] == row["summary"]
    # A call the policy held keeps its policy words to itself.
    held = ops.event(
        {
            "event": "tool_call",
            "op": "web_read",
            "action": "x",
            "not_run": True,
            "reason": "class safe",
        }
    )
    assert held is not None
    assert "summary" not in held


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


def test_progress_ticks_never_crowd_out_the_steps_of_a_long_request() -> None:
    received: list[dict[str, object]] = []
    events = WorkerEvents(lambda _draft: None, None, None, step=received.append)
    for _ in range(400):  # a long request's working line, ticking twice a second
        events.accept(json.dumps({"step": {"kind": "progress", "label": "Thinking"}}).encode())
    tool = {"kind": "tool", "op": "read_file", "step_id": 1, "action": "read", "label": "x"}
    events.accept(json.dumps({"step": tool}).encode())
    assert received[-1]["kind"] == "tool"


@pytest.mark.parametrize(
    ("op", "action", "name", "label"),
    [
        ("memory_save", "memory", "Memory", "Saving to memory"),
        ("memory_search", "memory", "Memory search", "Searching memory"),
        ("memory_forget", "memory", "Forget", "Forgetting a memory"),
        ("remember", "note", "Remember", "Checking standing instructions"),
    ],
)
def test_memory_and_instruction_changes_are_named_not_hidden_as_a_tool(
    op: str, action: str, name: str, label: str
) -> None:
    raw = OperationSteps().event({"event": "tool_call", "op": op, "args": {"text": "secret"}})
    assert raw == {
        "kind": "tool",
        "label": label,
        "op": op,
        "action": action,
        "step_id": 1,
        "name": name,
    }
    clean = clean_step(raw)
    assert clean is not None
    trace = StepTrace()
    trace.observe(clean)
    trace.observe({"kind": "tool_done", "step_id": 1, "outcome": "done"})
    assert read_trace(trace.saved()) == [
        {"step_id": 1, "action": action, "label": label, "status": "done", "name": name}
    ]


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
    # The server masks what reaches it too, whatever the worker sent.
    assert steps.clean_operation_step(
        {"kind": "tool_detail", "step_id": 1, "output": "read /home/me/.config/x"}
    ) == {"kind": "tool_detail", "step_id": 1, "output": "read /home/[user]/.config/x"}


def test_the_service_own_values_are_read_but_never_the_workspace() -> None:
    steps.private_values.cache_clear()
    values = steps.private_values()
    assert values
    kept = {"/", "/workspace", "/tmp", "/usr"}  # ruff: ignore[hardcoded-temp-file] - never masked
    assert not any(value in kept for value in values)
    assert all(len(value) >= 6 for value in values)


def test_a_model_that_cannot_answer_reads_as_maintenance_on_the_web() -> None:
    from jarvis.agent import constants  # ruff: ignore[import-outside-top-level]
    from jarvis_host.webchat.worker import web_reply  # ruff: ignore[import-outside-top-level]

    for reply in (
        constants.MODEL_DOWN,
        constants.MODEL_MISSING,
        constants.MODEL_NO_ROOM,
        constants.MODEL_OFF,
    ):
        assert web_reply(reply) == constants.MAINTENANCE
        assert (
            web_reply(f"Note saved. {reply}") == f"Note saved. {constants.MAINTENANCE}"
        )  # after an action
    assert web_reply("Hello.") == "Hello."


def test_a_watched_video_shows_its_masked_link_and_its_site() -> None:
    activity = OperationSteps()
    args = {"source": "https://user:password@video.example/watch?v=1"}
    activity.call(CallShown("watch_video", args, "watch_video"))

    row = activity.event(
        {"event": "tool_call", "op": "watch_video", "action": "watch_video", "args": args}
    )

    assert row is not None
    assert row["name"] == "Watch"
    assert row["call"] == "[redacted]@video.example/watch?v=1"
    assert row.get("detail") == "video.example"
    assert "password" not in json.dumps(row)


@pytest.mark.parametrize(
    "query",
    [
        # The step log showed Search("Hearth and Hollow \"General Magician Changes\" 3.0").
        'Hearth and Hollow patch notes "General Magician Changes" 3.0',
        # ... and, once unescaped, Search(""Python 3.14" "what's new"").
        '"Python 3.14" "what\'s new"',
    ],
)
def test_a_search_with_quotes_in_it_shows_them_as_written(query: str) -> None:
    activity = OperationSteps()
    activity.call(CallShown("web_search", {"query": query}, "s"))

    row = activity.event({"event": "tool_call", "op": "web_search", "action": "s"})

    assert row is not None
    assert row["call"] == query  # its own quotes, no second pair around them
    assert "\\" not in str(row["call"])


def test_a_search_without_quotes_is_shown_in_quotes() -> None:
    activity = OperationSteps()
    activity.call(CallShown("web_search", {"query": "python 3.14 release"}, "s"))

    row = activity.event({"event": "tool_call", "op": "web_search", "action": "s"})

    assert row is not None
    assert row["call"] == '"python 3.14 release"'


@pytest.mark.parametrize(
    ("op", "text", "summary"),
    [
        (
            "web_search",
            (
                "Results for '\"Cold Beam\" damage':\n"
                "91. Ice Wizard Guide (wiki.example)\n   https://wiki.example/ice\n   A guide.\n"
                "92. Patch notes (news.example)\n   https://news.example/p\n   Notes."
            ),
            "2 results",
        ),
        (
            "web_search",
            (
                "Results for 'x':\n7. One (a.example)\n   https://a.example/\n   Snippet.\n"
                "Result 7, One (a.example):\n1. a numbered line of the page read"
            ),
            "1 result",
        ),
        ("web_search", "The search found nothing.", "The search found nothing."),
        (
            "image_search",
            (
                "Pictures for 'panda':\n1. Panda (zoo.example), 800x600 [image_id i1]\n"
                "2. Cub (zoo.example), 640x480 [image_id i2]"
            ),
            "2 pictures",
        ),
        (
            "reddit_search",
            (
                "Reddit threads for 'kettle':\n1. r/Coffee: Descaling (score 4, 2 comments) "
                "[post_id abc123]\n   It works."
            ),
            "1 thread",
        ),
        (
            "web_read",
            "Page MapleStory | News (www.nexon.com), read in the browser:\nGAMES",
            "MapleStory | News (www.nexon.com), read in the browser",
        ),
        (
            "browser_open",
            "Page MapleStory | News (www.nexon.com): https://www.nexon.com/news\nText, part 1:",
            "MapleStory | News (www.nexon.com)",
        ),
        ("run_command", "line one\nline two", "line one"),
    ],
)
def test_the_line_under_a_call_says_what_it_found(op: str, text: str, summary: str) -> None:
    activity = OperationSteps()
    activity.call(CallShown(op, {}, "d"))
    activity.event({"event": "tool_call", "op": op, "action": "d"})

    detail = activity.call(CallShown(op, {}, "d", text, ok=True))

    assert detail is not None
    assert detail["summary"] == summary


def test_a_failed_search_keeps_its_own_words_under_it() -> None:
    activity = OperationSteps()
    activity.call(CallShown("web_search", {}, "d"))
    activity.event({"event": "tool_call", "op": "web_search", "action": "d"})

    detail = activity.call(
        CallShown("web_search", {}, "d", "Failed: the search is down.", ok=False)
    )

    assert detail is not None
    assert detail["summary"] == "Failed: the search is down."


def test_a_call_run_beside_a_slower_one_shows_its_own_time() -> None:
    times = iter([10.0, 10.0, 19.0, 19.0])
    activity = OperationSteps(clock=lambda: next(times))
    for digest in ("slow", "quick"):
        activity.call(CallShown("web_read", {"url": f"https://{digest}.example/"}, digest))
        activity.event({"event": "tool_call", "op": "web_read", "action": digest})
    # Both are told once the slower one ends, 9 s on; the quick one ran for 0.4 s of it.
    activity.call(CallShown("web_read", {}, "slow", "Page Slow (slow.example):", seconds=9.0))
    activity.call(CallShown("web_read", {}, "quick", "Page Quick (quick.example):", seconds=0.4))
    slow = activity.event({"event": "tool_result", "op": "web_read", "action": "slow", "ok": True})
    quick = activity.event(
        {"event": "tool_result", "op": "web_read", "action": "quick", "ok": True}
    )

    assert slow is not None
    assert quick is not None
    assert (slow["seconds"], quick["seconds"]) == (9.0, 0.4)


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


@pytest.mark.parametrize("op", ["browser_act", "browser_preview", "browser_screenshot"])
def test_web_verification_attempt_roundtrips_its_identity(op: str) -> None:
    events = OperationSteps(count=51)
    start = clean_step(events.event({"event": "tool_call", "op": op}))
    assert start
    assert start["op"] == op
    assert start["step_id"] == 52
    done = clean_step(events.event({"event": "tool_result", "op": op, "ok": False}))
    assert done
    assert done["step_id"] == 52
    assert done["outcome"] == "failed"


def test_preview_addresses_stay_out_of_activity() -> None:
    activity = OperationSteps()
    args = {"page": "http://127.0.0.1:46570/index.html", "action": "key", "key": "Tab"}
    activity.call(CallShown("browser_act", args, "page"))
    row = activity.event(
        {"event": "tool_call", "op": "browser_act", "action": "page", "args": args}
    )
    assert row
    assert "127.0.0.1" not in str(row)
    assert "46570" not in str(row)
    for path in ("/jarvis/packages/jarvis/src/module.py", "/jarvis/contracts/limits.json"):
        assert steps.mask(f"File {path}").startswith("File [jarvis]/")


def test_terminal_codes_follow_the_action_and_keep_existing_details() -> None:
    ops = OperationSteps()
    trace = StepTrace()
    for action in ("a", "b"):
        start = ops.event({"event": "tool_call", "op": "read_file", "action": action})
        assert start
        trace.observe(start)
    for action, category in [("b", "stale"), ("a", "ok")]:
        done = ops.event(
            {"event": "tool_result", "op": "read_file", "action": action, "ok": category == "ok"}
        )
        details = ops.call(CallShown("read_file", {}, action, action, ok=category == "ok"))
        result = ops.event(
            {"event": "tool_outcome", "op": "read_file", "action": action, "outcome": category}
        )
        for event in (done, result, details):
            clean = clean_step(event)
            assert clean
            trace.observe(clean)
    assert [(r["output"], r.get("category")) for r in read_trace(trace.saved())] == [
        ("a", "ok"),
        ("b", "stale"),
    ]
    assert clean_step({"kind": "tool_detail", "step_id": 2, "category": "untrusted text"}) is None


def test_document_call_card_keeps_payloads_out_of_saved_steps() -> None:
    activity = OperationSteps()
    args = {
        "path": "example.docx",
        "output": "case.docx",
        "changes": [{"target": "Name", "value": "private mock"}],
    }
    activity.call(CallShown("edit_document", args, "edit_document"))
    row = activity.event(
        {"event": "tool_call", "op": "edit_document", "args": args, "action": "edit_document"}
    )
    assert row
    assert row["action"] == "write"
    assert "input" not in row
    assert "private mock" not in json.dumps(row)


def test_compaction_and_restart_notes_survive_a_reload() -> None:
    trace = StepTrace()
    trace.observe({"type": "compacted", "before": 10000, "after": 2000})
    trace.observe({"type": "resumed"})
    assert [item["action"] for item in read_trace(trace.saved())] == ["note", "note"]
    assert not trace.acted()


def test_a_coloured_key_in_a_command_s_output_is_masked() -> None:
    assert steps.mask("\x1b[32msk-abc123def456\x1b[0m ok") == "[redacted] ok"


def test_an_argument_named_as_a_secret_is_masked_whatever_it_is() -> None:
    activity = OperationSteps()
    args = {"command": "login", "password": "hunter2", "with": {"api_key": "b1", "tries": 2}}
    assert activity.call(CallShown("host_plugin", args, "host_plugin")) is None
    row = activity.event(
        {"event": "tool_call", "op": "host_plugin", "action": "host_plugin", "args": args}
    )

    assert row is not None
    assert row["input"] == (
        'command: login\npassword: [redacted]\nwith: {"api_key": "[redacted]", "tries": 2}'
    )
    assert args["password"] == "hunter2"


def test_no_half_of_a_key_with_a_colour_in_it_is_shown() -> None:
    activity = OperationSteps()
    args = {"command": "echo sk-abcdefghij\x1b[1mREST1234567890"}
    assert activity.call(CallShown("run_command", args, "run_command")) is None
    row = activity.event(
        {"event": "tool_call", "op": "run_command", "action": "run_command", "args": args}
    )

    assert row is not None
    assert row["input"] == "command: echo [redacted]"
    assert "REST" not in str(row)
