"""tools/audit_stats.py on a fixture log: the numbers it prints and the words it never does."""

import json
from typing import TYPE_CHECKING, Any

import audit_stats
import pytest
from audit_stats import latency, main, read_events, tool_health

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

SECRET = "the owner said something private"


def line(event: str, **fields: object) -> str:
    """Return one audit line as the log writes it, with a private text field on it."""
    return json.dumps(
        {
            "ts": "2026-11-30T10:00:00+00:00",
            "event": event,
            "text": SECRET,
            "args": SECRET,
            **fields,
        }
    )


def write_log(path: Path, lines: Sequence[str]) -> Path:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def calls(op: str, count: int, *, failed: int = 0, rejected: int = 0, **tags: str) -> list[str]:
    return [
        *(line("tool_call", op=op, verdict="allow", **tags) for _ in range(count)),
        *(line("tool_failed", op=op, error=SECRET, **tags) for _ in range(failed)),
        *(line("tool_rejected", op=op, reason=SECRET, **tags) for _ in range(rejected)),
    ]


def events(*groups: Sequence[str], tmp: Path) -> list[dict[str, Any]]:
    return read_events(write_log(tmp / "audit.jsonl", [row for g in groups for row in g]))


def test_each_tool_gets_its_calls_failures_rejections_and_rate(tmp_path: Path) -> None:
    found = events(
        calls("sing", 10, failed=3, rejected=2),
        calls("weather", 20),
        [line("tool_repeated", op="spotify_queue")],
        tmp=tmp_path,
    )

    health = tool_health(found, 500)

    by_op = {t.op: t for t in health.tools}
    assert (by_op["sing"].calls, by_op["sing"].failed, by_op["sing"].rejected) == (10, 3, 2)
    assert by_op["sing"].rate == pytest.approx(5 / 12)  # failed + rejected, over calls + rejected
    assert by_op["weather"].rate == 0
    assert by_op["spotify_queue"].repeated == 1
    assert health.calls == 30
    assert next(t.op for t in health.tools) == "sing"  # the worst first


def test_only_the_newest_calls_are_counted(tmp_path: Path) -> None:
    found = events(calls("sing", 10, failed=10), calls("sing", 5), tmp=tmp_path)

    health = tool_health(found, 5)

    assert (health.tools[0].calls, health.tools[0].failed) == (5, 0)


def test_a_window_larger_than_the_log_counts_all_of_it(tmp_path: Path) -> None:
    found = events(calls("sing", 2, failed=1), tmp=tmp_path)

    assert tool_health(found, 500).calls == 2
    assert tool_health([], 500).tools == ()


def test_the_tools_asked_for_are_the_only_ones_counted(tmp_path: Path) -> None:
    found = events(calls("sing", 3), calls("weather", 3), tmp=tmp_path)

    health = tool_health(found, 500, ["weather"])

    assert [t.op for t in health.tools] == ["weather"]
    assert health.calls == 3


def test_a_name_that_is_not_a_tool_name_is_counted_as_other(tmp_path: Path) -> None:
    found = events(calls(SECRET, 2), tmp=tmp_path)

    assert [t.op for t in tool_health(found, 500).tools] == ["(other)"]


def test_the_older_generations_come_first_and_a_broken_line_is_skipped(tmp_path: Path) -> None:
    log = tmp_path / "audit.jsonl"
    write_log(tmp_path / "audit.jsonl.2", calls("sing", 1, failed=1))
    write_log(tmp_path / "audit.jsonl.1", ["not json", "[1, 2]", *calls("sing", 1)])
    write_log(log, calls("weather", 1))

    found = read_events(log)

    assert [e["event"] for e in found] == ["tool_call", "tool_failed", "tool_call", "tool_call"]
    assert [e["op"] for e in found] == ["sing", "sing", "sing", "weather"]


def test_one_front_end_can_be_picked(tmp_path: Path) -> None:
    log = write_log(
        tmp_path / "audit.jsonl", [*calls("sing", 2, via="voice"), *calls("sing", 3, via="chat")]
    )

    assert tool_health(read_events(log, "chat"), 500).calls == 3


def test_a_missing_log_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main([str(tmp_path / "nothing.jsonl")]) == audit_stats.EXIT_UNREADABLE
    assert "no audit log" in capsys.readouterr().err


def timing(**fields: object) -> str:
    return line("voice_timing", **fields)


def test_each_timing_gets_its_percentiles_over_the_requests_that_recorded_it(
    tmp_path: Path,
) -> None:
    found = events(
        [timing(capture_s=float(n), stt_s=float(n) / 10, first_audio_s=None) for n in range(1, 6)],
        [timing(capture_s="slow", wake_to_cue_ms=True), timing(wake_to_cue_ms=120)],
        tmp=tmp_path,
    )

    seen = latency(found, 500)

    assert seen.requests == 7
    capture = seen.fields["capture_s"]
    assert (capture.n, capture.median, capture.p90, capture.max) == (5, 3.0, 5.0, 5.0)
    assert seen.fields["stt_s"].median == pytest.approx(0.3)
    assert seen.fields["wake_to_cue_ms"].n == 1  # a boolean and a string are no timing
    assert "first_audio_s" not in seen.fields


def test_only_the_newest_requests_are_timed(tmp_path: Path) -> None:
    found = events([timing(agent_s=100.0)], [timing(agent_s=1.0)] * 3, tmp=tmp_path)

    assert latency(found, 3).fields["agent_s"].max == pytest.approx(1.0)


def test_a_log_without_timings_says_so(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    log = write_log(tmp_path / "audit.jsonl", calls("sing", 1))

    assert main(["--latency", str(log)]) == 0
    assert "No `voice_timing` events in the log: a log written before" in capsys.readouterr().out

    assert main(["--latency", "--json", str(log)]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "requests": 0,
        "first_day": "",
        "last_day": "",
        "fields": {},
    }


def test_the_tool_table_and_json_hold_numbers_and_names_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = write_log(tmp_path / "audit.jsonl", [*calls("sing", 4, failed=1), timing(stt_s=1.0)])

    assert main([str(log)]) == 0
    table = capsys.readouterr().out
    assert main(["--json", str(log)]) == 0
    document = json.loads(capsys.readouterr().out)
    assert main(["--latency", str(log)]) == 0
    timings = capsys.readouterr().out

    assert "| sing | 4 | 1 | 0 | 0 | 25.0% (over) |" in table
    assert "2026-11-30" in table
    assert document["tools"][0]["op"] == "sing"
    assert document["first_day"] == "2026-11-30"
    assert "| stt_s | 1 | 1.00 |" in timings
    for output in (table, json.dumps(document), timings):
        assert SECRET not in output


def test_a_name_that_is_not_one_of_jarvis_tools_is_never_printed(tmp_path: Path) -> None:
    secret = "my_password_is_hunter2"  # shaped like a tool name, and not one
    found = events(calls(secret, 2), calls("weather", 1), tmp=tmp_path)

    names = [t.op for t in tool_health(found, 500).tools]

    assert sorted(names) == ["(other)", "weather"]
    assert secret not in table_of(tool_health(found, 500))


def table_of(health: audit_stats.Health) -> str:
    return audit_stats.health_text(health, 500) + json.dumps(audit_stats.asdict(health))


def test_a_timestamp_that_is_not_a_date_prints_no_day(tmp_path: Path) -> None:
    rows = [
        json.dumps({"ts": ts, "event": "tool_call", "op": "weather"})
        for ts in ("hunter2 is the pass", "2026-1-3x", 20261130, None)
    ]
    health = tool_health(read_events(write_log(tmp_path / "audit.jsonl", rows)), 500)

    assert (health.first_day, health.last_day) == ("", "")
    assert "no dates" in audit_stats.health_text(health, 500)


def test_a_deeply_nested_line_is_skipped(tmp_path: Path) -> None:
    deep = "[" * 100_000 + "]" * 100_000
    log = write_log(tmp_path / "audit.jsonl", [deep, *calls("weather", 1)])

    assert [e["op"] for e in read_events(log)] == ["weather"]


def test_percentiles_are_nearest_rank() -> None:
    assert audit_stats.nearest_rank([4.0, 1.0, 3.0, 2.0], 0.5) == pytest.approx(2.0)
    assert audit_stats.nearest_rank([1.0, 2.0, 3.0, 4.0, 5.0], 0.9) == pytest.approx(5.0)
    assert audit_stats.nearest_rank([7.0], 0.99) == pytest.approx(7.0)


def test_client_outcomes_count_once_without_mixing_old_metrics(tmp_path: Path) -> None:
    rows: list[str] = []
    for op, counts in (
        ("write_file", (24, 1, 5, 1)),
        ("run_command", (17, 6, 7, 0)),
        ("workspace_write", (1, 0, 0, 0)),
        ("list_files", (1, 0, 0, 0)),
        (SECRET, (0, 1, 0, 0)),
    ):
        for outcome, n in zip(("ok", "failed", "denied", "repeated"), counts, strict=True):
            for _ in range(n):
                record = line(
                    "tool_outcome", version=1, attempt=str(len(rows)), op=op, outcome=outcome
                )
                rows.extend([line("tool_result", op=op, ok=False), record, record])
    counts_by_op = audit_stats.outcomes(events(rows, tmp=tmp_path), 500)
    assert counts_by_op["write_file"] == {"ok": 24, "failed": 1, "denied": 5, "repeated": 1}
    assert counts_by_op["run_command"] == {"ok": 17, "failed": 6, "denied": 7}
    assert counts_by_op["workspace_write"] == counts_by_op["list_files"] == {"ok": 1}
    assert counts_by_op[audit_stats.OTHER] == {"failed": 1}
    assert SECRET not in str(counts_by_op)


def test_default_report_shows_terminal_attempts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = write_log(
        tmp_path / "audit.jsonl",
        [
            line("tool_call", op="preview_open"),
            line("tool_outcome", version=1, attempt="a", op="preview_open", outcome="blocked"),
        ],
    )
    assert main([str(path)]) == 0
    assert "blocked" in capsys.readouterr().out
