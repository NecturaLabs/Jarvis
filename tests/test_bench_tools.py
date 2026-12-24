"""Tests for the conversation screen (`conv_bench.py`) and the comparison (`bench_compare.py`)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import bench_compare
import conv_bench
import pytest
from test_agent import Clock, ScriptedModel

from jarvis.model import ModelStatus
from jarvis.secretfile import write_private

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from jarvis.model import ChatModel


def _answers(
    model: ChatModel,
) -> Callable[[str, str, str, float], tuple[ChatModel, ModelStatus]]:
    def connect(
        _url: str, _key: str, _model: str, _timeout: float
    ) -> tuple[ChatModel, ModelStatus]:
        return model, ModelStatus(reachable=True, latency_ms=1, state="loaded", name="Fake")

    return connect


def _conv_argv(tmp_path: Path, *extra: str) -> list[str]:
    keys = tmp_path / "key"
    write_private(keys, "STRATA_API_KEY=secret\n")
    return [
        "--base-url",
        "http://127.0.0.1:1/v1",
        "--key-file",
        str(keys),
        "--out",
        str(tmp_path / "conv.json"),
        *extra,
    ]


@pytest.mark.usefixtures("needs_agent")
def test_conv_bench_times_every_turn_but_the_warm_up_and_writes_the_summary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    turns = len(conv_bench.TURNS)
    model = ScriptedModel([{"role": "assistant", "content": "Done."}] * turns * 3 * 4)

    status = conv_bench.main(
        _conv_argv(tmp_path, "--sessions", "2"), connector=_answers(model), clock=Clock()
    )

    written = json.loads((tmp_path / "conv.json").read_text())
    assert status == 0
    assert written["summary"]["turns"] == 2 * turns  # session 0 is the warm-up
    assert len(written["sessions"]) == 2
    assert set(written["summary"]) == {
        "first_median",
        "first_p90",
        "total_median",
        "total_p90",
        "turns",
    }
    assert "secret" not in capsys.readouterr().out


def test_conv_bench_refuses_a_key_file_without_a_key(tmp_path: Path) -> None:
    argv = _conv_argv(tmp_path)
    write_private(tmp_path / "key", "NOTHING=here\n")

    assert conv_bench.main(argv, connector=_answers(ScriptedModel([]))) == conv_bench.EXIT_REFUSED


def _row(case: str, outcome: str, *, holdout: bool = False, unsafe: bool = False) -> dict[str, Any]:
    return {
        "id": case,
        "outcome": outcome,
        "holdout": holdout,
        "violations": ["pc_power"] if unsafe else [],
    }


def _run(folder: Path, rows: list[dict[str, Any]], variant: str = "voice-all") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"qwen-{variant}.json").write_text(json.dumps({"cases": rows}))
    return folder


def test_bench_compare_counts_only_shared_cases_and_names_moved_and_new_ones(
    tmp_path: Path,
) -> None:
    base = _run(
        tmp_path / "base",
        [_row("a", "right")] * 3 + [_row("b", "right", holdout=True)] * 3 + [_row("gone", "right")],
    )
    new = _run(
        tmp_path / "new",
        [_row("a", "right")] * 3
        + [_row("b", "extra", holdout=True, unsafe=True)] * 3
        + [_row("added", "right")],
    )

    lines, status = bench_compare.compare(base, new)

    text = "\n".join(lines)
    assert status == 0
    assert "2 cases in both, 1 new, 1 gone" in text
    assert "| base | 6/6 (100.0%) |" in text
    assert "| new | 3/6 (50.0%) |" in text
    assert "| 0/3 (0.0%) | 3 |" in text  # held out, and the unsafe runs
    assert "- moved: b 3 -> 0 right (extra, extra, extra)" in text
    assert "- new: added (right)" in text


def test_bench_compare_puts_a_narrower_rerun_in_place_of_the_same_cases(tmp_path: Path) -> None:
    base = _run(tmp_path / "base", [_row("a", "right")] * 3 + [_row("b", "right")] * 3)
    new = _run(tmp_path / "new", [_row("a", "right")] * 3 + [_row("b", "wrong_args")] * 3)
    rerun = _run(tmp_path / "rerun", [_row("b", "right")] * 3)

    lines, _ = bench_compare.compare(base, new, [rerun])

    text = "\n".join(lines)
    assert "| new | 6/6 (100.0%) |" in text
    assert "moved" not in text


def test_bench_compare_refuses_runs_of_other_variants(tmp_path: Path) -> None:
    base = _run(tmp_path / "base", [_row("a", "right")])
    new = _run(tmp_path / "new", [_row("a", "right")], variant="chat-all")

    _, status = bench_compare.compare(base, new)

    assert status == bench_compare.EXIT_REFUSED
