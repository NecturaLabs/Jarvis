"""`CallerSpawns`: what a request heard in PC audio opened, kept by identity (PCD-1)."""

import os
import subprocess
from typing import TYPE_CHECKING

from jarvis_host.pc.spawned import CallerSpawns, WindowId, carries, process_start

if TYPE_CHECKING:
    from pathlib import Path


def test_a_window_is_the_calls_only_with_its_whole_identity() -> None:
    spawns = CallerSpawns(started=lambda _pid: None, now=lambda: 0)
    spawns.add(WindowId("0xa1", "1f", "kitty", 0), since=0)

    assert spawns.opened_window(WindowId("0xa1", "1f", "kitty", 0))
    assert not spawns.opened_window(WindowId("0xa1", "20", "kitty", 0))  # the address reused
    assert not spawns.opened_window(WindowId("0xa1", "1f", "kitty", 9))


def test_a_pid_is_the_calls_only_with_its_start_time_and_is_forgotten_after() -> None:
    spawns = CallerSpawns(started=lambda _pid: 500, now=lambda: 0)
    spawns.add(WindowId("0xa1", "1f", "kitty", 4242), since=400)

    assert spawns.opened_process(4242, 500)
    assert not spawns.opened_process(4242, 900)  # another program has the PID now
    assert not spawns.opened_process(4242, 500)  # and the old entry is gone


def test_a_program_that_started_before_it_was_asked_for_is_not_recorded() -> None:
    spawns = CallerSpawns(started=lambda _pid: 300, now=lambda: 0)
    spawns.add(WindowId("0xa1", "1f", "kitty", 4242), since=400)

    assert not spawns.opened_process(4242, 300)
    assert spawns.opened_window(WindowId("0xa1", "1f", "kitty", 4242))


def test_keep_only_forgets_windows_no_longer_open() -> None:
    spawns = CallerSpawns(started=lambda _pid: None, now=lambda: 0)
    kept, gone = WindowId("0xa1", "1", "kitty", 0), WindowId("0xa2", "2", "kitty", 0)
    spawns.add(kept, since=0)
    spawns.add(gone, since=0)

    spawns.keep_only([kept])

    assert spawns.opened_window(kept)
    assert not spawns.opened_window(gone)


def test_process_start_reads_the_22nd_field_and_none_once_gone(tmp_path: Path) -> None:
    folder = tmp_path / "77"
    folder.mkdir()
    rest = ["S", "1", *["0"] * 17, "123456", "0"]
    (folder / "stat").write_text(f"77 (a (odd) name) {' '.join(rest)}\n", encoding="utf-8")

    assert process_start(77, tmp_path) == 123456
    assert process_start(78, tmp_path) is None


def test_only_what_was_started_with_the_mark_carries_it(tmp_path: Path) -> None:
    command = ["/usr/bin/sh", "-c", "sh -c 'echo $$; read -r _'; :"]
    env = {"JARVIS_OPENED": "a1", "OTHER": "JARVIS_OPENED=b2"}
    pipe = subprocess.PIPE
    with subprocess.Popen(command, env=env, stdin=pipe, stdout=pipe, text=True) as program:
        assert program.stdout is not None
        child = int(program.stdout.readline())
        assert child != program.pid
        for pid in (program.pid, child):  # what it starts carries it too
            assert carries(pid, "a1")
            assert not carries(pid, "a")
            assert not carries(pid, "b2")

    assert not carries(os.getpid(), "a1")
    assert not carries(0, "a1")
    assert not carries(4242, "a1", proc=tmp_path)  # gone
