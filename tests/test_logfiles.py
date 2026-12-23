"""Structured diagnostic logs: JSON lines in dated folders, kept a few days (#126)."""

import contextlib
import dataclasses
import json
import logging
import os
import stat
import string
import subprocess
import sys
import threading
import time
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest
from test_agent import NO_HOOKS, Clock, ScriptedModel

from jarvis import config, logfiles, logread, paths
from jarvis.agent import Agent
from jarvis.audit import AuditLog
from jarvis.config import Config
from jarvis.operations import Operation, Registry, Result
from jarvis_host import cli, privacy
from jarvis_host.app import no_action_operation
from jarvis_host.cli import main

if TYPE_CHECKING:
    from collections.abc import Iterator
    from types import TracebackType

    type ExcInfo = tuple[type[BaseException], BaseException, TracebackType | None]


def _call(name: str) -> dict[str, Any]:
    function = {"name": name, "arguments": "{}"}
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": "c1", "type": "function", "function": function}],
    }


def _say(text: str) -> dict[str, Any]:
    return {"role": "assistant", "content": text}


@pytest.fixture
def plus_two(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Run in a time zone two hours east of UTC, so a local time differs from UTC."""
    monkeypatch.setenv("TZ", "TST-2")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def at(
    day: int, hour: int, minute: int = 0, second: int = 0, *, ms: int = 0, month: int = 7
) -> float:
    """Return the epoch time of 2026-`month`-`day` at that local time."""
    return datetime(2026, month, day, hour, minute, second, ms * 1000).astimezone().timestamp()


def _boom(message: str) -> None:
    """Raise a `ValueError`.

    Raises:
        ValueError: always, with `message`.
    """
    raise ValueError(message)


def failure(message: str) -> ExcInfo:
    """Return the exception information of a `ValueError` raised and caught here."""
    try:
        _boom(message)
    except ValueError as exc:
        return (type(exc), exc, exc.__traceback__)
    return pytest.fail("nothing was raised")


def record(
    msg: str = "hello",
    level: int = logging.INFO,
    created: float | None = None,
    *,
    name: str = "jarvis.test",
    args: tuple[object, ...] = (),
    exc_info: ExcInfo | None = None,
    **extra: object,
) -> logging.LogRecord:
    made = logging.LogRecord(name, level, __file__, 1, msg, args or None, exc_info)
    if created is not None:
        made.created = created
        made.msecs = (created % 1) * 1000
    for key, value in extra.items():
        setattr(made, key, value)
    return made


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "logs"


def handler_for(
    root: Path, process: str = "run", *, max_bytes: int = 10_000_000, keep_days: int = 3
) -> logfiles.LogFiles:
    return logfiles.LogFiles(root, process, max_bytes=max_bytes, keep_days=keep_days)


def lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def written(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*.jsonl"))


@pytest.mark.usefixtures("plus_two")
def test_a_record_has_every_field_with_a_local_timestamp_and_offset(root: Path) -> None:
    handler = handler_for(root, "run")
    handler.handle(record("heard %s", args=("it",), created=at(1, 14, 0, 0, ms=123)))
    handler.close()

    (entry,) = lines(written(root)[0])
    assert entry["ts"] == "2026-07-01T14:00:00.123+02:00"
    assert entry["level"] == "INFO"
    assert entry["logger"] == "jarvis.test"
    assert entry["msg"] == "heard it"
    assert entry["process"] == "run"
    assert entry["pid"] == os.getpid()
    assert entry["thread"] == threading.current_thread().name
    assert "request" not in entry
    assert "exc" not in entry


def test_the_timestamp_is_local_not_utc(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "TST+5")
    time.tzset()
    try:
        handler = handler_for(root)
        stamp = datetime(2026, 7, 1, 20, 30, 0, tzinfo=UTC).timestamp()
        handler.handle(record(created=stamp))
        handler.close()
        assert lines(written(root)[0])[0]["ts"] == "2026-07-01T15:30:00.000-05:00"
    finally:
        monkeypatch.undo()
        time.tzset()


def test_request_labels_appear_inside_a_request_and_not_outside(root: Path) -> None:
    handler = handler_for(root)
    handler.handle(record("before"))
    with logfiles.request_labels(channel="voice", source="mic"):
        logfiles.label(session="abc123")
        handler.handle(record("inside"))
    handler.handle(record("after"))
    handler.close()

    before, inside, after = [e for p in written(root) for e in lines(p)]
    assert not {"request", "session", "channel", "source"} & set(before)
    assert inside["channel"] == "voice"
    assert inside["source"] == "mic"
    assert inside["session"] == "abc123"
    assert len(inside["request"]) == 8
    assert not {"request", "session", "channel", "source"} & set(after)


def test_each_request_has_its_own_id_and_labels_nest_back() -> None:
    with logfiles.request_labels(channel="chat", source="typed"):
        first = logfiles.current()["request"]
    with logfiles.request_labels(channel="chat", source="typed"):
        second = logfiles.current()["request"]
        with logfiles.request_labels(channel="voice", source="typed"):
            assert logfiles.current()["channel"] == "voice"
        assert logfiles.current()["channel"] == "chat"
    assert first != second
    assert logfiles.current() == {}


def test_label_outside_a_request_does_nothing() -> None:
    logfiles.label(session="x")

    assert logfiles.current() == {}


def test_extra_fields_become_keys_and_cannot_overwrite_the_core_ones(root: Path) -> None:
    handler = handler_for(root)
    handler.handle(record("done", took_s=1.5, ts="forged", tool="search"))
    handler.close()

    (entry,) = lines(written(root)[0])
    assert entry["took_s"] == pytest.approx(1.5)
    assert entry["tool"] == "search"
    assert entry["ts"] != "forged"
    assert entry["x_ts"] == "forged"


def test_what_a_library_adds_is_not_kept(root: Path) -> None:
    handler = handler_for(root)
    handler.handle(
        record("to %s", name="httpcore", args=("the plan",), address="https://a.test/plan")
    )
    handler.handle(record("to %s", name="root", args=("the plan",)))
    handler.close()

    entries = lines(written(root)[0])
    assert [entry["msg"] for entry in entries] == ["to %s", "to %s"]
    assert "plan" not in json.dumps(entries)


def test_an_exception_is_kept_with_its_traceback_and_without_its_message(root: Path) -> None:
    handler = handler_for(root)
    handler.handle(record("failed", logging.ERROR, exc_info=failure("broken")))
    handler.close()

    (entry,) = lines(written(root)[0])
    assert entry["level"] == "ERROR"
    assert "Traceback (most recent call last)" in entry["exc"]
    assert entry["exc"].endswith("ValueError")
    assert "in _boom" in entry["exc"]
    assert "broken" not in entry["exc"]  # a message often repeats what was asked


def test_secrets_are_masked_in_the_message_the_traceback_and_the_extras(root: Path) -> None:
    token = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2"
    handler = handler_for(root)
    handler.handle(
        record(
            "sent %s",
            args=(token,),
            exc_info=failure(f"bad key {token}"),
            header=f"Authorization: Bearer {'x' * 30}",
        )
    )
    handler.close()

    text = written(root)[0].read_text(encoding="utf-8")
    assert token not in text
    assert "x" * 30 not in text
    assert "[redacted]" in text


def test_a_long_message_is_cut(root: Path) -> None:
    handler = handler_for(root)
    handler.handle(record("w" * (logfiles.MAX_MESSAGE_CHARS * 2)))
    handler.close()

    (entry,) = lines(written(root)[0])
    assert len(entry["msg"]) <= logfiles.MAX_MESSAGE_CHARS + 20
    assert entry["msg"].endswith("[cut]")


@pytest.mark.usefixtures("plus_two")
def test_files_land_in_a_local_date_folder_named_by_the_local_time(root: Path) -> None:
    handler = handler_for(root, "chat")
    handler.handle(record(created=at(1, 23, 30, 5)))  # 21:30:05 UTC the same day
    handler.close()

    assert written(root) == [root / "2026-07-01" / "23-30-05-chat.jsonl"]


def test_a_file_rolls_over_at_the_size_cap_into_a_later_sorted_name(root: Path) -> None:
    handler = handler_for(root, max_bytes=600)
    for number in range(12):
        handler.handle(record(f"line {number} " + "x" * 80, created=at(1, 10, 0, number)))
    handler.close()

    files = written(root)
    assert len(files) > 1
    assert files == sorted(files)
    assert {p.parent.name for p in files} == {"2026-07-01"}
    kept = [e["msg"].split()[1] for p in files for e in lines(p)]
    assert kept == [str(n) for n in range(12)]  # every line, in order, none split
    assert all(p.stat().st_size <= 600 for p in files)


def test_two_files_started_in_the_same_second_do_not_clash(root: Path) -> None:
    handler = handler_for(root, max_bytes=300)
    for number in range(6):
        handler.handle(record("y" * 100 + str(number), created=at(1, 10, 0, 0)))
    handler.close()

    files = written(root)
    assert len(files) == len(set(files)) > 1
    assert sum(len(lines(p)) for p in files) == 6


def test_a_record_larger_than_the_cap_is_still_written_alone(root: Path) -> None:
    handler = handler_for(root, max_bytes=50)
    handler.handle(record("z" * 200, created=at(1, 10, 0, 0)))
    handler.close()

    assert len(written(root)) == 1
    assert len(lines(written(root)[0])) == 1


def test_a_file_rolls_over_when_the_local_date_changes(root: Path) -> None:
    handler = handler_for(root)
    handler.handle(record("late", created=at(1, 23, 59, 59)))
    handler.handle(record("early", created=at(2, 0, 0, 1)))
    handler.close()

    assert [(p.parent.name, p.name[:8]) for p in written(root)] == [
        ("2026-07-01", "23-59-59"),
        ("2026-07-02", "00-00-01"),
    ]


def test_a_record_stamped_a_moment_before_the_day_it_rolled_to_is_kept_in_the_open_file(
    root: Path,
) -> None:
    handler = handler_for(root)
    handler.handle(record("a", created=at(2, 0, 0, 1)))
    handler.handle(record("b", created=at(1, 23, 59, 59)))  # another thread's, a moment older
    handler.close()

    assert [e["msg"] for p in written(root) for e in lines(p)] == ["a", "b"]
    assert len(written(root)) == 1


def make_days(root: Path, *days: str) -> None:
    for day in days:
        folder = root / day
        folder.mkdir(parents=True)
        (folder / "00-00-00-run.jsonl").write_text("{}\n", encoding="utf-8")


def test_prune_deletes_folders_older_than_keep_days_and_never_today(root: Path) -> None:
    make_days(
        root, "2026-06-26", "2026-06-27", "2026-06-28", "2026-06-29", "2026-06-30", "2026-07-01"
    )

    gone = logfiles.prune(root, 3, date(2026, 7, 1))

    assert gone == ["2026-06-26", "2026-06-27", "2026-06-28"]
    assert sorted(p.name for p in root.iterdir()) == ["2026-06-29", "2026-06-30", "2026-07-01"]


def test_prune_never_deletes_today_even_when_keep_days_is_one(root: Path) -> None:
    make_days(root, "2026-06-30", "2026-07-01")

    logfiles.prune(root, 1, date(2026, 7, 1))

    assert (root / "2026-07-01").is_dir()
    assert not (root / "2026-06-30").exists()


def test_prune_leaves_what_is_not_a_date_folder_and_links_alone(root: Path, tmp_path: Path) -> None:
    make_days(root, "2026-01-01")
    (root / "notes").mkdir()
    (root / "2026-13-45").mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep", encoding="utf-8")
    (root / "2026-01-02").symlink_to(outside)

    logfiles.prune(root, 3, date(2026, 7, 1))

    assert not (root / "2026-01-01").exists()
    assert (root / "notes").is_dir()
    assert (root / "2026-13-45").is_dir()
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "keep"


def test_prune_of_a_missing_folder_is_quiet(tmp_path: Path) -> None:
    assert logfiles.prune(tmp_path / "none", 3, date(2026, 7, 1)) == []


def test_old_folders_go_when_a_process_starts_writing_and_when_it_rolls_over(root: Path) -> None:
    make_days(root, "2026-06-20", "2026-06-29")
    handler = handler_for(root, keep_days=3)

    handler.handle(record("start", created=at(1, 9)))
    assert not (root / "2026-06-20").exists()
    assert (root / "2026-06-29").is_dir()

    make_days(root, "2026-06-25")
    handler.handle(record("next day", created=at(2, 0, 0, 1)))
    handler.close()
    assert not (root / "2026-06-25").exists()
    assert not (root / "2026-06-29").exists()  # now more than 3 days before the 2nd
    assert (root / "2026-07-02").is_dir()


def test_the_folders_and_files_are_private_whatever_the_umask(root: Path) -> None:
    old = os.umask(0)
    try:
        handler = handler_for(root)
        handler.handle(record(created=at(1, 10)))
        handler.close()
    finally:
        os.umask(old)

    (path,) = written(root)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(root.stat().st_mode) == 0o700


def test_a_wider_logs_folder_of_ours_is_narrowed(root: Path) -> None:
    root.mkdir()
    root.chmod(0o755)

    handler = handler_for(root)
    handler.handle(record(created=at(1, 10)))
    handler.close()

    assert stat.S_IMODE(root.stat().st_mode) == 0o700


def test_the_handler_adds_no_thread(root: Path) -> None:
    before = threading.active_count()
    handler = handler_for(root)
    for number in range(50):
        handler.handle(record(f"n{number}"))
    during = threading.active_count()
    handler.close()

    assert during == before == threading.active_count()


# In a process of its own: what other tests left running here also uses the processor, and may start
# threads.
IDLE = """
import sys, threading, time
from pathlib import Path
from test_logfiles import at, handler_for, record

handler = handler_for(Path(sys.argv[1]))
handler.handle(record("start", created=at(1, 10)))
started = time.process_time()
time.sleep(0.4)
print(time.process_time() - started < 0.05, threading.active_count())
handler.close()
"""


def test_an_installed_handler_uses_no_cpu_and_starts_nothing_while_idle(root: Path) -> None:
    done = subprocess.run(
        [sys.executable, "-c", IDLE, root],
        env=dict(os.environ) | {"PYTHONPATH": str(Path(__file__).parent)},
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )

    assert (done.stdout, done.returncode) == ("True 1\n", 0), done.stderr


def test_a_failing_write_never_raises_and_the_next_record_tries_again(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    handler = handler_for(root)
    root.parent.chmod(0o500)
    try:
        if os.access(root.parent, os.W_OK):
            pytest.skip("this user can write through the permission")
        handler.handle(record("lost"))
        handler.handle(record("lost too"))
    finally:
        root.parent.chmod(0o700)
    handler.handle(record("kept", created=at(1, 10)))
    handler.close()

    assert [e["msg"] for p in written(root) for e in lines(p)] == ["kept"]
    assert capsys.readouterr().err.count("could not write") == 1


def test_forget_closes_the_open_file_so_the_next_record_opens_a_new_one(root: Path) -> None:
    handler = handler_for(root)
    handler.handle(record("one", created=at(1, 10, 0, 0)))
    for path in written(root):
        path.unlink()

    handler.reopen()
    handler.handle(record("two", created=at(1, 10, 0, 5)))
    handler.close()

    assert [e["msg"] for p in written(root) for e in lines(p)] == ["two"]


def test_forget_everything_deletes_the_logs() -> None:
    folder = paths.logs_dir() / "2026-07-01"
    folder.mkdir(parents=True)
    (folder / "10-00-00-run.jsonl").write_text('{"msg": "x"}\n', encoding="utf-8")

    assert "the diagnostic logs" in [item.what for item in privacy.present()]
    deleted, failed = privacy.forget_everything()

    assert "the diagnostic logs" in deleted
    assert not failed
    assert not paths.logs_dir().exists()


def test_the_logs_live_in_a_folder_of_the_state_folder() -> None:
    assert paths.logs_dir() == paths.state_dir() / "logs"


def test_the_config_has_the_logging_settings_with_their_defaults() -> None:
    cfg = Config()

    assert cfg.logging.level == "info"
    assert cfg.logging.max_file_mb == 10
    assert cfg.logging.keep_days == 7
    assert cfg.logging.max_total_mb == 500


@pytest.mark.parametrize(
    "bad", [{"max_file_mb": 0}, {"keep_days": 0}, {"level": "loud"}, {"keep_days": 400}]
)
def test_the_logging_settings_refuse_nonsense(bad: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="logging"):
        Config.model_validate({"logging": bad})


@pytest.fixture
def clean_root_logger() -> Iterator[logging.Logger]:
    """Put the root logger back as it was after a test that set logging up."""
    root = logging.getLogger()
    level, handlers = root.level, list(root.handlers)
    yield root
    logfiles.uninstall()
    root.setLevel(level)
    for each in list(root.handlers):
        if each not in handlers:
            root.removeHandler(each)


@pytest.mark.usefixtures("clean_root_logger")
def test_setup_logging_writes_info_records_to_a_file_in_the_state_folder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("JARVIS_LOG_LEVEL", raising=False)

    cli.setup_logging("run")
    logging.getLogger("jarvis.test").info("a lifecycle line")
    logging.getLogger("jarvis.test").debug("a measurement")

    (path,) = written(paths.logs_dir())
    assert path.name.endswith("-run.jsonl")
    assert [e["msg"] for e in lines(path)] == ["a lifecycle line"]


@pytest.mark.usefixtures("clean_root_logger")
def test_setup_logging_twice_adds_no_second_file_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JARVIS_LOG_LEVEL", raising=False)

    cli.setup_logging("run")
    cli.setup_logging("run")
    logging.getLogger("jarvis.test").info("once")

    entries = [e for p in written(paths.logs_dir()) for e in lines(p)]
    assert [e["msg"] for e in entries] == ["once"]


def said_here() -> list[str]:
    """The messages of the test's own logger. Threads other tests left behind may log as well."""
    kept = [e for p in written(paths.logs_dir()) for e in lines(p)]
    return [e["msg"] for e in kept if e["logger"] == "jarvis.test"]


@pytest.mark.usefixtures("clean_root_logger")
def test_the_config_sets_the_file_level_and_the_environment_overrides_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths.config_dir().mkdir(parents=True)
    paths.config_file().write_text('[logging]\nlevel = "warning"\n', encoding="utf-8")
    monkeypatch.delenv("JARVIS_LOG_LEVEL", raising=False)

    cli.setup_logging("run")
    logging.getLogger("jarvis.test").info("quiet")
    logging.getLogger("jarvis.test").warning("loud")
    assert config.load().logging.level == "warning"
    first = said_here()
    assert first == ["loud"]

    monkeypatch.setenv("JARVIS_LOG_LEVEL", "debug")
    cli.setup_logging("run")
    logging.getLogger("jarvis.test").debug("measured")
    again = said_here()
    assert "measured" in again


@pytest.mark.usefixtures("clean_root_logger")
def test_a_broken_config_still_logs_with_the_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    paths.config_dir().mkdir(parents=True)
    paths.config_file().write_text("this is [not toml", encoding="utf-8")
    monkeypatch.delenv("JARVIS_LOG_LEVEL", raising=False)

    cli.setup_logging("run")
    logging.getLogger("jarvis.test").info("still written")

    assert said_here() == ["still written"]


def test_a_process_name_is_made_safe_for_a_file_name(root: Path) -> None:
    handler = handler_for(root, "../evil name")
    handler.handle(record(created=at(1, 10)))
    handler.close()

    (path,) = written(root)
    assert path.parent == root / "2026-07-01"
    assert "/" not in path.name[9:]


def _answering_agent(audit: AuditLog, log_line: list[str]) -> tuple[Agent, ScriptedModel]:
    def run(_args: dict[str, Any]) -> Result:
        logging.getLogger("jarvis.test").info("inside the tool")
        log_line.append("ran")
        return Result("done")

    op = Operation("ping", "ping", {"type": "object", "properties": {}}, run)
    model = ScriptedModel([_call("ping"), _say("Done.")])
    agent = Agent(model, Registry([op, no_action_operation()]), "system", audit, {}, clock=Clock())
    return agent, model


def test_a_request_labels_its_log_records_with_its_channel_source_and_session(root: Path) -> None:
    handler = handler_for(root)
    log = logging.getLogger("jarvis.test")
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    try:
        agent, _ = _answering_agent(AuditLog(None, tags={"via": "chat"}), [])
        agent.handle("ping", NO_HOOKS)
        log.info("after")
    finally:
        log.removeHandler(handler)
        handler.close()

    inside, after = [e for p in written(root) for e in lines(p)]
    assert inside["msg"] == "inside the tool"
    assert inside["channel"] == "chat"
    assert inside["source"] == "typed"
    assert len(inside["request"]) == 8
    assert "request" not in after


def test_the_voice_service_s_requests_are_labelled_voice_and_mic(root: Path) -> None:
    handler = handler_for(root)
    log = logging.getLogger("jarvis.test")
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    try:
        agent, _ = _answering_agent(AuditLog(None), [])
        agent.handle("ping", NO_HOOKS)
    finally:
        log.removeHandler(handler)
        handler.close()

    (inside,) = [e for p in written(root) for e in lines(p)]
    assert (inside["channel"], inside["source"]) == ("voice", "mic")


def _sample(root: Path) -> str:
    """Write four records, two of them in one request, and a file of garbage; return its id."""
    handler = handler_for(root, "run")
    handler.handle(record("old news", created=at(1, 8, 0, 0, month=7), name="jarvis_host.voice"))
    with logfiles.request_labels(channel="voice", source="mic") as labels:
        handler.handle(record("heard it", created=at(1, 9, 0, 0), name="jarvis_host.voice"))
        handler.handle(record("slow", logging.WARNING, created=at(1, 9, 0, 5), name="jarvis.agent"))
        wanted = labels["request"]
    handler.handle(record("broke", logging.ERROR, created=at(1, 9, 0, 9), name="jarvis.agent"))
    handler.close()
    (root / "2026-07-01" / "garbage.jsonl").write_text("not json\n\n{}\n", encoding="utf-8")
    return wanted


def test_reading_the_files_returns_every_record_oldest_first_and_skips_garbage(root: Path) -> None:
    _sample(root)

    found = logread.read(root)

    assert [e["msg"] for e in found] == ["old news", "heard it", "slow", "broke"]


def test_reading_by_level_keeps_that_level_and_above(root: Path) -> None:
    _sample(root)

    assert [e["msg"] for e in logread.read(root, logread.LogQuery(level=logging.WARNING))] == [
        "slow",
        "broke",
    ]
    assert [e["msg"] for e in logread.read(root, logread.LogQuery(level=logging.ERROR))] == [
        "broke"
    ]


def test_reading_by_request_keeps_only_that_request(root: Path) -> None:
    wanted = _sample(root)

    found = logread.read(root, logread.LogQuery(request=wanted))

    assert [e["msg"] for e in found] == ["heard it", "slow"]


def test_reading_since_keeps_only_newer_records(root: Path) -> None:
    _sample(root)
    now = datetime.fromtimestamp(at(1, 9, 0, 12)).astimezone()

    found = logread.read(root, logread.LogQuery(since=logread.parse_since("10s")), now=now)

    assert [e["msg"] for e in found] == ["slow", "broke"]


def test_reading_keeps_the_newest_limit_records(root: Path) -> None:
    _sample(root)

    assert [e["msg"] for e in logread.read(root, logread.LogQuery(limit=2))] == ["slow", "broke"]


def test_reading_a_folder_that_is_not_there_gives_nothing(tmp_path: Path) -> None:
    assert logread.read(tmp_path / "none") == []


@pytest.mark.parametrize(
    ("text", "seconds"), [("30s", 30), ("2h", 7200), ("15m", 900), ("1d", 86400), (" 2H ", 7200)]
)
def test_since_takes_a_number_and_a_unit(text: str, seconds: int) -> None:
    assert logread.parse_since(text).total_seconds() == seconds


@pytest.mark.parametrize("text", ["", "2", "h", "-1h", "2 weeks", "1.5h", "0h"])
def test_since_refuses_what_is_not_a_span(text: str) -> None:
    with pytest.raises(ValueError, match="since"):
        logread.parse_since(text)


def test_a_line_shows_when_who_and_what_happened(root: Path) -> None:
    _sample(root)

    shown = [logread.render(e) for e in logread.read(root, logread.LogQuery(level=logging.WARNING))]

    assert shown[0].startswith("2026-07-01 09:00:05 WARNING jarvis.agent")
    assert "slow" in shown[0]
    assert "voice/mic" in shown[0]
    assert "broke" in shown[1]


def _logs_main(*words: str, capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    code = main(["logs", *words])
    return code, capsys.readouterr().out


def test_jarvis_logs_files_prints_the_records(capsys: pytest.CaptureFixture[str]) -> None:
    _sample(paths.logs_dir())

    code, out = _logs_main("--files", "--level", "warning", capsys=capsys)

    assert code == 0
    assert out.count("\n") == 2
    assert "slow" in out
    assert "heard it" not in out


def test_jarvis_logs_files_by_request(capsys: pytest.CaptureFixture[str]) -> None:
    wanted = _sample(paths.logs_dir())

    code, out = _logs_main("--files", "--request", wanted, capsys=capsys)

    assert code == 0
    assert "heard it" in out
    assert "broke" not in out


def test_jarvis_logs_files_since_a_span_with_nothing_in_it_says_so(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _sample(paths.logs_dir())

    code, out = _logs_main("--limit", "1", capsys=capsys)  # a filter reads the files by itself
    assert (code, len(out.splitlines())) == (0, 1)

    code, out = _logs_main("--files", "--since", "1m", capsys=capsys)

    assert code == 0
    assert out.strip() == "no log records match"


def test_jarvis_logs_files_agent_gives_one_line_of_json(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _sample(paths.logs_dir())

    code, out = _logs_main("--files", "--level", "error", "--agent", capsys=capsys)

    answer = json.loads(out)
    assert code == 0
    assert answer["command"] == "logs"
    assert answer["ok"] is True
    assert answer["count"] == 1
    (found,) = cast("list[dict[str, Any]]", answer["records"])
    assert found["msg"] == "broke"
    assert found["logger"] == "jarvis.agent"


def test_jarvis_logs_without_files_stays_interactive_for_an_agent(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, out = _logs_main("--agent", capsys=capsys)

    assert code == 2
    assert "interactive" in json.loads(out)["errors"][0]


def test_jarvis_logs_refuses_a_bad_since(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["logs", "--files", "--since", "soon"])

    assert exit_info.value.code == 2
    assert "--since takes a number and a unit" in capsys.readouterr().err


@pytest.mark.parametrize(
    "option", [["--level", "error"], ["--since", "9999d"], ["--program", "run"], ["--limit", "0"]]
)
def test_a_filter_alone_reads_the_files(
    option: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    _sample(paths.logs_dir())

    code, out = _logs_main(*option, capsys=capsys)

    assert code == 0
    assert "broke" in out


def _fill(root: Path, day: str, *names: str, size: int = 1000) -> None:
    (root / day).mkdir(parents=True, exist_ok=True)
    for name in names:
        (root / day / name).write_bytes(b"x" * size)


def test_shrink_deletes_the_oldest_files_and_never_todays(root: Path) -> None:
    _fill(root, "2026-06-29", "a.jsonl", "b.jsonl")
    _fill(root, "2026-06-30", "c.jsonl", "strata.log")
    _fill(root, "2026-07-01", "d.jsonl", "e.jsonl")

    left = logfiles.shrink(root, 3500, date(2026, 7, 1))

    assert left == 3000
    assert [str(p.relative_to(root)) for p in sorted(root.rglob("*.*"))] == [
        "2026-06-30/strata.log",
        "2026-07-01/d.jsonl",
        "2026-07-01/e.jsonl",
    ]
    assert not (root / "2026-06-29").exists()
    assert logfiles.shrink(root, 100, date(2026, 7, 1)) == 2000


def test_a_day_past_the_cap_takes_only_warnings_and_then_nothing(root: Path) -> None:
    today = datetime.now().astimezone().date().isoformat()
    _fill(root, today, "00-00-00-run.jsonl", size=1000)
    kept: list[str] = []
    for cap in (900, 400):
        handler = logfiles.LogFiles(root, f"web{cap}", max_bytes=10_000, keep_days=7, max_total=cap)
        handler.handle(record("routine"))
        handler.handle(record("trouble", logging.ERROR))
        handler.close()
        kept += [e["msg"] for p in root.rglob(f"*web{cap}*") for e in lines(p)]

    full = "Today's log files passed the size limit, so less is written"
    assert kept == [full, "trouble", full]


def test_one_account_cannot_push_the_others_out_of_a_day(root: Path) -> None:
    handler = logfiles.LogFiles(root, "web", max_bytes=1 << 20, keep_days=7, max_total=40_000)

    def say(account: str, count: int, level: int = logging.INFO) -> None:
        with logfiles.request_labels(channel="web", source="http", account=account):
            for _ in range(count):
                handler.handle(record("a request", level))

    for account in ("loud", ""):  # signed in, and not
        say(account, 30)
        say(account, 30, logging.WARNING)
    say("quiet", 1)
    with logfiles.request_labels(channel="voice", source="mic"):
        handler.handle(record("spoken"))
    handler.handle(record("of no request"))
    handler.close()

    entries = lines(written(root)[0])
    share = 40_000 // logfiles.SHARE
    for account in ("loud", None):
        theirs = [e for e in entries if e.get("account") == account and "request" in e]
        theirs = [e for e in theirs if e["channel"] == "web"]
        size = sum(len(json.dumps(e)) + 1 for e in theirs)
        assert share < size <= 2 * share
        assert {e["level"] for e in theirs} == {"INFO", "WARNING"}
    assert sum(e.get("event") == "logs.full" for e in entries) == 2
    assert [e["msg"] for e in entries if e.get("account") == "quiet"] == ["a request"]
    assert [e["msg"] for e in entries[-2:]] == ["spoken", "of no request"]


def test_a_line_of_yesterday_gives_an_account_no_new_share(root: Path) -> None:
    _fill(root, "2026-06-28", "00-00-00-run.jsonl", size=30_000)
    handler = logfiles.LogFiles(root, "web", max_bytes=1000, keep_days=7, max_total=60_000)
    with logfiles.request_labels(channel="web", source="http", account="loud"):
        for number in range(400):  # it fills a file, and the next one begins with a line of before
            day, hour = (1, 0) if number % 3 else (30, 23)
            month = 7 if number % 3 else 6
            stamp = datetime(2026, month, day, hour, 40).astimezone().timestamp()
            handler.handle(record("a request", created=stamp))
    handler.close()

    size = sum(path.stat().st_size for path in root.glob("*/*-web.jsonl"))
    assert size < 2 * 60_000 // logfiles.SHARE
    assert (root / "2026-06-28").exists()


def test_following_shows_what_is_there_and_then_each_new_record(root: Path) -> None:
    handler = handler_for(root, "web")
    handler.handle(record("before"))
    steps = iter(["one", "two"])
    seen: list[str] = []

    def wait(_seconds: float) -> None:
        if (text := next(steps, None)) is None:
            raise KeyboardInterrupt
        handler.handle(record(text))
        handler.handle(record("noise", logging.DEBUG))

    follow = logread.follow(root, logread.LogQuery(level=logging.INFO), wait=wait)
    with contextlib.suppress(KeyboardInterrupt):
        seen.extend(entry["msg"] for entry in follow)
    handler.close()

    assert seen == ["before", "one", "two"]


def test_a_record_written_while_the_first_are_read_is_shown_once(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    handler = handler_for(root, "web")
    handler.handle(record("before"))
    read = logread.read

    def slowly(
        root: Path, query: logread.LogQuery, *, until: dict[Path, int]
    ) -> list[dict[str, Any]]:
        handler.handle(record("meanwhile"))
        handler_for(root, "run").handle(record("in a new file"))
        return read(root, query, until=until)

    def stop(_seconds: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(logread, "read", slowly)
    seen: list[str] = []
    with contextlib.suppress(KeyboardInterrupt):
        seen.extend(entry["msg"] for entry in logread.follow(root, wait=stop))
    handler.close()

    assert sorted(seen) == ["before", "in a new file", "meanwhile"]


def test_a_record_half_written_when_following_begins_is_shown_once_whole(root: Path) -> None:
    handler = handler_for(root, "web")
    handler.handle(record("before"))
    handler.close()
    (path,) = written(root)
    line = path.read_bytes().replace(b"before", b"half written")
    with path.open("ab") as file:
        file.write(line[:40])

    def rest(_seconds: float) -> None:
        if path.read_bytes().endswith(line):
            raise KeyboardInterrupt
        with path.open("ab") as file:
            file.write(line[40:])

    seen: list[str] = []
    with contextlib.suppress(KeyboardInterrupt):
        seen.extend(entry["msg"] for entry in logread.follow(root, wait=rest))

    assert seen == ["before", "half written"]


def test_a_request_is_found_by_the_start_of_its_id_and_by_account_and_program(root: Path) -> None:
    handler = handler_for(root, "web")
    made = "0123456789abcdef0123456789abcdef"
    with logfiles.request_labels(channel="web", source="typed", request=made, account="local"):
        handler.handle(record("theirs"))
    handler.handle(record("nobody's"))
    handler.close()

    def found(**filters: str) -> list[str]:
        query = dataclasses.replace(logread.LogQuery(), **filters)  # type: ignore[arg-type]
        return [e["msg"] for e in logread.read(root, query)]

    assert (
        found(request=string.octdigits)
        == found(request=made)
        == found(account="local")
        == ["theirs"]
    )
    assert found(request="89abcdef") == found(account="other") == found(process="run") == []
    assert found(process="web") == ["theirs", "nobody's"]


def test_a_request_inside_another_keeps_its_id_in_other_threads_too() -> None:
    seen: list[dict[str, str]] = []
    with logfiles.request_labels(
        channel="web", source="typed", request="ABC", account="a"
    ) as labels:
        assert len(labels["request"]) == 8  # what is no id is replaced
        with logfiles.request_labels(channel="ask", source="typed"):
            assert logfiles.current()["request"] == labels["request"]
            assert logfiles.current()["account"] == "a"
        worker = threading.Thread(target=logfiles.carrying(lambda: seen.append(logfiles.current())))
        worker.start()
        worker.join()
    assert seen == [labels]


pytestmark = pytest.mark.usefixtures("host_namespace")
