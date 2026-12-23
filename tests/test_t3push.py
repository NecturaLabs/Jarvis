"""Pushing announcements into T3 Code threads: the tag, the thread lookup and the commands run."""

import errno
import fcntl
import json
import os
import subprocess
import threading
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from jarvis import paths
from jarvis_host import announce, t3push
from jarvis_host.announce import Announcement
from jarvis_host.t3push import Ran, T3Push

if TYPE_CHECKING:
    from collections.abc import Callable


def item(
    words: str = "Reminder: tea", number: int = 1, at: float = 1000.4, kind: str = announce.WATCH
) -> Announcement:
    return Announcement(number, at, kind, words)


class Runner:
    """A stand-in for `t3`: answers `thread list` from a list and records every run."""

    def __init__(self, threads: list[dict[str, object]], *, send_code: int = 0) -> None:
        super().__init__()
        self.threads = threads
        self.send_code = send_code
        self.runs: list[tuple[list[str], str]] = []

    def __call__(self, args: list[str], words: str) -> Ran:
        self.runs.append((args, words))
        if args[1:3] == ["thread", "list"]:
            return Ran(0, json.dumps(self.threads))
        return Ran(self.send_code, "Sent.")

    def sent(self) -> list[tuple[list[str], str]]:
        return [run for run in self.runs if run[0][1:3] == ["thread", "send"]]


def thread(ident: str, provider: str = "jarvis", *, settled: bool = False) -> dict[str, object]:
    return {"threadId": ident, "providerInstanceId": provider, "settled": settled, "status": "idle"}


def which_t3(_name: str) -> str:
    return "/usr/bin/t3"


def which_nothing(_name: str) -> None:
    return None


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - every test has t3 installed unless it says not
def t3_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(t3push.shutil, "which", which_t3)


def pusher(runner: Runner, provider: str = "jarvis") -> T3Push:
    return T3Push("t3", provider, runner, providers=lambda: frozenset({"jarvis"}))


# The tag


def test_a_pushed_message_comes_back_verified_with_its_words() -> None:
    sent = t3push.message(item("Your tea is ready"))

    assert sent.startswith("⟲ Jarvis: Your tea is ready\n[announcement 1-1000-")
    assert t3push.verified(sent) == "Your tea is ready"


def test_a_pushed_reminder_does_not_say_reminder_after_the_mark() -> None:
    sent = t3push.message(item("Reminder: take the bread out", kind=announce.REMINDER))

    assert sent.startswith("⟲ Jarvis: take the bread out\n[announcement 1-1000-")
    assert t3push.verified(sent) == "take the bread out"
    delivery = t3push.verified_delivery(sent)
    assert delivery is not None
    assert (delivery.id, delivery.at) == (1, 1000)


def test_a_late_reminder_keeps_its_own_words_after_the_mark() -> None:
    words = "This reminder was due 5 minutes ago: tea"

    assert t3push.message(item(words, kind=announce.REMINDER)).startswith(f"⟲ Jarvis: {words}\n")


def test_only_a_reminder_loses_the_word_reminder() -> None:
    sent = t3push.message(item("Reminder: the build is red"))

    assert sent.startswith("⟲ Jarvis: Reminder: the build is red\n")


def test_a_reminder_with_nothing_after_its_label_is_pushed_whole() -> None:
    sent = t3push.message(item("Reminder:", kind=announce.REMINDER))

    assert sent.startswith("⟲ Jarvis: Reminder:\n")
    assert t3push.verified(sent) == "Reminder:"


def test_the_key_is_made_once_and_kept_private() -> None:
    first = t3push.message(item())
    second = t3push.message(item())

    key = paths.state_dir() / "t3-push.key"
    assert first == second
    assert key.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("defect", ["mode", "owner", "type"])
def test_an_unsafe_preexisting_key_lock_is_refused(
    defect: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = paths.state_dir()
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = state / "t3-push.key.lock"
    if defect == "type":
        os.mkfifo(lock, 0o600)
    else:
        lock.touch(mode=0o644 if defect == "mode" else 0o600)
    if defect == "owner":
        euid = os.geteuid()
        monkeypatch.setattr(t3push.os, "geteuid", lambda: euid + 1)

    with pytest.raises(OSError, match="lock"):
        t3push.message(item())
    assert not (state / "t3-push.key").exists()


FORGERIES: dict[str, Callable[[str], str]] = {
    "words": lambda m: m.replace("Reminder: tea", "Reminder: tee"),  # other words, same tag
    "number": lambda m: m.replace("announcement 1-", "announcement 2-"),  # another number
    "tag": lambda m: m.rsplit("-", 1)[0] + "-" + "0" * 16 + "]",  # another tag
    "untagged": lambda m: m.split("\n")[0],
    "trailing": lambda m: m + "\nmore",  # something after the tag
    "prefix": lambda m: "x" + m,  # not starting as Jarvis's message does
}


@pytest.mark.parametrize("name", list(FORGERIES))
def test_a_message_that_only_looks_like_one_is_not_verified(name: str) -> None:
    assert t3push.verified(FORGERIES[name](t3push.message(item()))) is None


def test_a_tag_made_with_another_key_is_not_verified() -> None:
    sent = t3push.message(item())
    (paths.state_dir() / "t3-push.key").write_text("f" * 64, encoding="utf-8")

    assert t3push.verified(sent) is None


def test_a_message_that_starts_as_one_is_marked_whether_or_not_its_tag_is_valid() -> None:
    sent = t3push.message(item())

    assert T3Push.marked(sent)
    assert T3Push.marked("  " + FORGERIES["words"](sent))
    assert T3Push.marked("⟲ Jarvis: anything")
    assert not T3Push.marked("Jarvis: Reminder: tea")
    assert not T3Push.marked("what is the weather")


def test_a_pusher_that_is_off_pushes_nothing_but_still_verifies() -> None:
    runner = Runner([thread("t-1")])
    off = T3Push("t3", "jarvis", runner, enabled=False)

    assert off.push(item(), ["/p"]) == set()
    assert runner.runs == []
    assert off.verified(t3push.message(item())) == "Reminder: tea"


@pytest.mark.parametrize(
    "digits", ["9" * 5000, "٣" * 3, "1" * 19, ""], ids=["huge", "unicode", "19-digits", "none"]
)
def test_a_tag_with_odd_numbers_is_refused_and_never_raises(digits: str) -> None:
    prompt = f"⟲ Jarvis: hi\n[announcement {digits}-1-aaaaaaaaaaaaaaaa]"

    assert t3push.verified(prompt) is None
    assert T3Push.marked(prompt)


def test_the_key_made_by_another_process_meanwhile_is_kept_not_replaced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = t3push.message(item())  # makes the key
    real = t3push.read_private
    calls: list[int] = []

    def late(path: Path) -> str | None:
        calls.append(1)
        return None if len(calls) == 1 else real(path)  # the first look finds nothing

    monkeypatch.setattr(t3push, "read_private", late)

    assert t3push.message(item()) == first  # the key already there was not overwritten
    assert t3push.verified(first) == "Reminder: tea"


def test_a_broken_key_is_replaced_only_by_the_process_that_holds_the_lock() -> None:
    state = paths.state_dir()
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    (state / "t3-push.key").write_text("short", encoding="utf-8")
    (state / "t3-push.key").chmod(0o600)
    lock = state / "t3-push.key.lock"
    done: list[str] = []
    held = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(held, fcntl.LOCK_EX)  # another process is making the key
    try:
        worker = threading.Thread(target=lambda: done.append(t3push.message(item())), daemon=True)
        worker.start()
        worker.join(0.3)

        assert worker.is_alive()  # it waits; it does not replace the key meanwhile
        assert (state / "t3-push.key").read_text(encoding="utf-8") == "short"
    finally:
        os.close(held)  # the lock goes with the descriptor
    worker.join(10)

    assert done
    assert t3push.verified(done[0]) == "Reminder: tea"
    assert t3push.message(item()) == done[0]  # one key, kept


def test_the_key_is_made_whole_and_private_where_a_hard_link_is_not_allowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_link(_source: object, _target: object) -> None:
        raise PermissionError(errno.EPERM, "no hard links here")

    monkeypatch.setattr(t3push.os, "link", no_link)

    first = t3push.message(item())

    assert t3push.verified(first) == "Reminder: tea"
    key = paths.state_dir() / "t3-push.key"
    assert key.stat().st_mode & 0o777 == 0o600
    assert t3push.message(item()) == first
    assert not list(paths.state_dir().glob("t3-push.key.*.*"))  # no temporary file is left


def test_ordinary_words_are_not_an_announcement() -> None:
    assert t3push.verified("what is the weather") is None
    assert t3push.verified("") is None
    assert t3push.verified("⟲ Jarvis: hello\n[announcement 1-2-abc]") is None


def test_the_words_are_one_plain_line_within_the_limit() -> None:
    text = "line one\nline two\x00\x1b[31m  " + "x" * 2000

    sent = t3push.message(item(text))
    words = sent.split("\n")[0].removeprefix(t3push.MARK)

    assert "\n" not in words
    assert "\x00" not in words
    assert "\x1b" not in words
    assert len(words) <= t3push.MAX_WORDS
    assert t3push.verified(sent) == words


def test_words_cut_at_a_space_are_still_known_as_jarvis_own() -> None:
    sent = t3push.message(item("x" * (t3push.MAX_WORDS - 1) + " and more"))

    assert t3push.verified(sent) == "x" * (t3push.MAX_WORDS - 1)


# Which providers


def test_the_jarvis_providers_are_found_in_t3_codes_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "t3"
    (home / "userdata").mkdir(parents=True)
    settings = {
        "providerInstances": {
            "jarvis": {"config": {"commandPath": "/usr/bin/jarvis", "commandArgs": ["acp"]}},
            "mine": {"config": {"commandPath": "/opt/bin/jarvis-x", "commandArgs": ["acp"]}},
            "other": {"config": {"commandPath": "/usr/bin/other", "commandArgs": ["acp"]}},
            "chat": {"config": {"commandPath": "/usr/bin/jarvis", "commandArgs": ["chat"]}},
            "coder": {
                "config": {"commandPath": "/usr/bin/jarvis", "commandArgs": ["acp", "--coding"]}
            },
            "loose": {
                "config": {"commandPath": "/usr/bin/jarvis", "commandArgs": ["acp", "--other"]}
            },
            "odd": 3,
        }
    }
    (home / "userdata" / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
    monkeypatch.setenv("T3CODE_HOME", str(home))

    assert t3push.jarvis_providers() == {"jarvis", "mine", "coder"}


@pytest.mark.parametrize("content", [None, "not json", "[]", '{"providerInstances": 3}'])
def test_no_providers_when_t3_codes_settings_are_missing_or_odd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str | None
) -> None:
    home = tmp_path / "t3"
    (home / "userdata").mkdir(parents=True)
    if content is not None:
        (home / "userdata" / "settings.json").write_text(content, encoding="utf-8")
    monkeypatch.setenv("T3CODE_HOME", str(home))

    assert t3push.jarvis_providers() == frozenset()


# Pushing


def test_the_newest_open_jarvis_thread_of_the_project_gets_the_message() -> None:
    runner = Runner(
        [
            thread("t-other", "opencode"),
            thread("t-settled", settled=True),
            thread("t-new"),
            thread("t-old"),
        ]
    )

    sent = pusher(runner).push(item(), ["/work/proj"])

    assert sent == {"/work/proj"}
    assert runner.runs[0][0] == ["t3", "thread", "list", "--project", "/work/proj", "--json"]
    (args, words), *rest = runner.sent()
    assert not rest
    assert args == ["t3", "thread", "send", "t-new", "-"]  # an argument list, the words on input
    assert t3push.verified(words) == "Reminder: tea"


@pytest.mark.parametrize(
    "ident",
    ["t 1", "-x", "a;b", "٣", "x" * 129, "", "../x", "t-1\nsend"],
    ids=lambda i: repr(i)[:12],
)
def test_a_thread_id_that_is_not_plain_is_skipped_never_sent_to(ident: str) -> None:
    runner = Runner([thread(ident), thread("t-ok")])

    assert pusher(runner).push(item(), ["/p"]) == {"/p"}
    assert [args[3] for args, _ in runner.sent()] == ["t-ok"]


def test_the_newest_open_thread_of_either_jarvis_provider_gets_the_message() -> None:
    runner = Runner([thread("t-new", "coder"), thread("t-old", "jarvis")])
    both = T3Push("t3", "", runner, providers=lambda: frozenset({"jarvis", "coder"}))

    assert both.push(item(), ["/p"]) == {"/p"}
    assert [args[3] for args, _ in runner.sent()] == ["t-new"]


def test_a_set_provider_must_be_one_that_runs_jarvis_or_nothing_is_pushed() -> None:
    runner = Runner([thread("t-1", "someone-else")])
    other = T3Push("t3", "someone-else", runner, providers=lambda: frozenset({"jarvis"}))
    right = T3Push("t3", "jarvis", Runner([thread("t-2")]), providers=lambda: frozenset({"jarvis"}))

    assert other.push(item(), ["/p"]) == set()
    assert runner.runs == []  # not even listed
    assert right.push(item(), ["/p"]) == {"/p"}
    assert other.provider_problem() is not None
    assert right.provider_problem() is None
    assert T3Push("t3", "", runner, providers=frozenset).provider_problem() is None


def test_each_project_a_session_is_open_in_is_pushed_to_once() -> None:
    runner = Runner([thread("t-1")])

    sent = pusher(runner).push(item(), ["/a", "/b", "/a"])

    assert sent == {"/a", "/b"}
    assert len(runner.sent()) == 2


def test_nothing_is_sent_when_the_project_has_no_jarvis_thread() -> None:
    runner = Runner([thread("t-1", "opencode"), thread("t-2", settled=True)])

    assert pusher(runner).push(item(), ["/work/proj"]) == set()
    assert runner.sent() == []


def test_nothing_is_run_when_t3_is_not_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(t3push.shutil, "which", which_nothing)
    runner = Runner([thread("t-1")])

    assert pusher(runner).push(item(), ["/work/proj"]) == set()
    assert runner.runs == []


def test_a_missing_t3_is_a_problem_only_when_pushing_is_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(t3push.shutil, "which", which_nothing)
    runner = Runner([thread("t-1")])
    on = T3Push("t3", "", runner, providers=frozenset)
    custom = T3Push("/opt/t3code/t3", "", runner, providers=frozenset)
    off = T3Push("t3", "", runner, providers=frozenset, enabled=False)

    problem = on.missing_problem()
    assert problem is not None
    assert "`t3`" in problem
    assert "install T3 Code" in problem
    assert "push_to_t3" in problem
    assert "/opt/t3code/t3" in (custom.missing_problem() or "")
    assert off.missing_problem() is None
    assert runner.runs == []  # looking costs no program


def test_there_is_no_missing_t3_problem_where_t3_is_installed() -> None:
    assert T3Push("t3", "", Runner([]), providers=frozenset).missing_problem() is None


def test_a_missing_t3_stays_a_cheap_no_op_however_many_announcements_come(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(t3push.shutil, "which", which_nothing)
    runner = Runner([thread("t-1")])
    absent = pusher(runner)

    assert [absent.push(item(str(n)), ["/p"]) for n in range(5)] == [set()] * 5
    assert runner.runs == []


def test_t3_code_is_installed_when_its_program_or_its_data_folder_is_there(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path / "none"))
    assert t3push.installed("t3")  # the program is on the path (the fixture)

    monkeypatch.setattr(t3push.shutil, "which", which_nothing)
    assert not t3push.installed("t3")

    (tmp_path / "none").mkdir()
    assert t3push.installed("t3")  # only its data folder


def test_the_provider_is_looked_up_in_t3_settings_when_the_config_names_none() -> None:
    runner = Runner([thread("t-1", "found")])
    looked_up = T3Push("t3", "", runner, providers=lambda: frozenset({"found"}))
    nothing = T3Push("t3", "", runner, providers=frozenset)

    assert nothing.push(item("never"), ["/p"]) == set()
    assert runner.runs == []
    assert looked_up.push(item(), ["/p"]) == {"/p"}


def test_a_failed_list_or_send_pushes_nothing_and_lets_another_try() -> None:
    broken = Runner([thread("t-1")], send_code=1)
    assert pusher(broken).push(item(), ["/p"]) == set()

    working = Runner([thread("t-1")])
    assert pusher(working).push(item(), ["/p"]) == {"/p"}  # the failed claim was let go


def test_a_list_that_is_not_json_pushes_nothing() -> None:
    def runner(args: list[str], words: str) -> Ran:
        del args, words
        return Ran(0, "no threads here")

    assert T3Push("t3", "jarvis", runner).push(item(), ["/p"]) == set()


def test_one_announcement_is_sent_once_however_many_jarvis_processes_push_it() -> None:
    first, second = Runner([thread("t-1")]), Runner([thread("t-1")])

    assert pusher(first).push(item(), ["/p"]) == {"/p"}
    assert pusher(second).push(item(), ["/p"]) == {"/p"}  # known to be sent
    assert len(first.sent()) == 1
    assert second.sent() == []
    assert pusher(second).push(item("another", number=2), ["/p"]) == {"/p"}
    assert len(second.sent()) == 1


def test_the_run_of_the_real_program_never_raises_and_uses_no_shell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, object]] = []

    def fake_run(args: list[str], **kwargs: object) -> object:
        calls.append({"args": args, **kwargs})
        raise OSError

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert t3push.run_t3(["t3", "thread", "send", "t-1", "-"], "words") == Ran(-1, "")
    assert calls[0]["args"] == ["t3", "thread", "send", "t-1", "-"]
    assert "shell" not in calls[0]
    assert calls[0]["input"] == "words"
    assert calls[0]["timeout"] == t3push.TIMEOUT_S
    assert calls[0]["capture_output"] is True
    assert calls[0]["text"] is True
    assert calls[0]["check"] is False


def test_the_environment_names_t3_codes_home_before_the_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("T3CODE_HOME", raising=False)
    assert t3push.t3_home() == Path.home() / ".t3"
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path))
    assert t3push.t3_home() == tmp_path


def test_the_announcement_kinds_include_the_scheduled_reply() -> None:
    assert announce.SCHEDULE in announce.KINDS


def test_a_send_that_timed_out_is_kept_as_sent_so_it_is_not_shown_twice() -> None:
    # `t3 thread send` can deliver and still answer too late: sending it again would show it twice.
    slow = Runner([thread("t-1")], send_code=t3push.TIMED_OUT)
    assert pusher(slow).push(item(), ["/p"]) == {"/p"}

    again = Runner([thread("t-1")])
    assert pusher(again).push(item(), ["/p"]) == {"/p"}
    assert again.sent() == []  # the claim was kept


def test_a_run_of_the_real_program_that_times_out_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(args: list[str], **_kwargs: object) -> object:
        raise subprocess.TimeoutExpired(args, t3push.TIMEOUT_S)

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert t3push.run_t3(["t3", "thread", "send", "t-1", "-"], "words") == Ran(t3push.TIMED_OUT, "")


@pytest.mark.parametrize(
    "held", ["5", "{cut", "\xff", "[" * 100_000], ids=["a number", "cut", "bytes", "too deep"]
)
def test_a_damaged_list_of_pushed_tags_starts_again_and_the_push_goes_out(held: str) -> None:
    tags = paths.t3_pushed_file()
    tags.parent.mkdir(parents=True, exist_ok=True)
    tags.write_bytes(held.encode("latin-1"))
    runner = Runner([thread("t-1")])

    assert pusher(runner).push(item(), ["/p"]) == {"/p"}

    assert json.loads(tags.read_text(encoding="utf-8")) == ["1-1000@/p"]
