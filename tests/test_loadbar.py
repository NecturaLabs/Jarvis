# SPDX-FileCopyrightText: 2026 Jarvis contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""The model's load shows a progress line, so a long wait never looks like a hang."""

from __future__ import annotations

import contextlib
import io
from typing import TYPE_CHECKING, override

from waiting import wait_until

from jarvis_host.loadbar import LoadBar, Stage, render, stage

if TYPE_CHECKING:
    from collections.abc import Generator, Iterator


def test_the_counted_step_gives_the_bar_its_progress() -> None:
    found = stage("FileExpertSource: copied cache complement through layer 16/48 (9.21 GiB, 2 s)")

    assert found == Stage("Copying experts, layer 16 of 48", 16 / 48)


def test_a_named_step_is_shown_in_plain_words() -> None:
    assert stage(
        "[strata] filling the GPU's expert cache (8293 experts, 11.13 GiB of VRAM) ..."
    ) == (Stage("Filling the graphics card's cache"))
    assert stage("[strata] almost ready ...") == Stage("Almost ready")


def test_a_line_that_names_no_step_changes_nothing() -> None:
    assert stage("strata generate: 7 expert-pool workers + the host thread") is None


def test_the_line_says_the_step_the_time_and_the_last_load() -> None:
    line = render(Stage("Copying experts, layer 24 of 48", 0.5), 22.4, 53.0, 0)

    assert "[██████████░░░░░░░░░░]" in line
    assert "Copying experts, layer 24 of 48 · 22 s of about 53 s" in line


def test_without_a_counted_step_the_bar_moves_by_time_and_never_fills() -> None:
    assert "[██████████░░░░░░░░░░]" in render(None, 26.5, 53.0, 0)
    assert "[███████████████████░]" in render(None, 500.0, 53.0, 0)


def test_before_any_load_was_measured_it_shows_the_time_alone() -> None:
    line = render(None, 12.0, None, 0)

    assert "[" not in line
    assert "Loading the model · 12 s" in line


def test_nothing_is_drawn_when_the_output_is_not_a_terminal() -> None:
    out = io.StringIO()

    opened: list[bool] = []

    @contextlib.contextmanager
    def journal() -> Generator[Iterator[str]]:
        opened.append(True)
        yield iter(())

    with LoadBar(53.0, journal, out=out):
        pass

    assert not out.getvalue()
    assert opened == []  # no reader started either


class _Tty(io.StringIO):
    @override
    def isatty(self) -> bool:
        return True


def test_on_a_terminal_it_reads_the_journal_and_clears_its_line_at_the_end() -> None:
    out = _Tty()
    closed: list[bool] = []

    @contextlib.contextmanager
    def journal() -> Generator[Iterator[str]]:
        try:
            yield iter(["[strata] almost ready ..."])
        finally:
            closed.append(True)

    with LoadBar(53.0, journal, out=out):
        pass

    assert closed == [True]
    assert out.getvalue().endswith("\r\x1b[2K")


def test_a_named_step_from_the_journal_is_drawn() -> None:
    out = _Tty()

    def drawn() -> bool:
        return "Filling the graphics card's cache" in out.getvalue()

    @contextlib.contextmanager
    def journal() -> Generator[Iterator[str]]:
        def lines() -> Iterator[str]:
            yield "[strata] filling the GPU's expert cache (8293 experts) ..."
            wait_until(drawn)  # the journal stays open until the bar has drawn it

        yield lines()

    with LoadBar(53.0, journal, out=out):
        wait_until(drawn)

    assert drawn()
