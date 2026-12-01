"""tools/eval_gate.py on result files router_bench.py wrote: what passes, fails and is refused."""

import json
from typing import TYPE_CHECKING

import eval_gate
import pytest
import router_bench
from eval_gate import EXIT_REFUSED, EXIT_REGRESSED, digest, main
from router_bench import CaseResult, Report, Turn

if TYPE_CHECKING:
    from pathlib import Path

    from router_bench import Outcome

CASES = 100
HELD = 25  # of the hundred, the held-out ones: c00 to c24


def _result(index: int, outcome: Outcome, violations: tuple[str, ...] = ()) -> CaseResult:
    turn = Turn("hi", "ok", 1.0, 2.0, [])
    return CaseResult(
        f"c{index:02d}", "music", "typed", 1, outcome, "", [], [], [], [turn],
        index < HELD, list(violations),
    )  # fmt: skip


def write_run(
    folder: Path,
    *,
    wrong: tuple[int, ...] = (),
    violations: tuple[int, ...] = (),
    tools: tuple[str, ...] = ("all",),
    cases: int = CASES,
) -> Path:
    """Write the files of a run with the cases in `wrong` not right and `violations` unsafe."""
    results = [
        _result(
            i, "wrong_tool" if i in wrong else "right", ("pc_shell",) if i in violations else ()
        )
        for i in range(cases)
    ]
    for mode in tools:
        for channel in ("voice", "chat"):
            summary = router_bench.summarize(channel, mode, results)
            router_bench.write_results(
                folder, Report("Some-Model", "2026-12-01", 3), summary, results
            )
    return folder


@pytest.fixture
def baseline(tmp_path: Path) -> Path:
    """A baseline recorded from a run that got every case right."""
    path = tmp_path / "baseline.json"
    assert main([str(write_run(tmp_path / "recorded", tools=("all", "routed"))), "--record",
                 "--baseline", str(path)]) == 0  # fmt: skip
    return path


def run_gate(folder: Path, baseline: Path, *extra: str) -> int:
    return main([str(folder), "--baseline", str(baseline), *extra])


def test_the_digest_is_the_same_for_the_same_cases_in_any_order() -> None:
    assert digest(["a", "b", "b"]) == digest(["b", "a"])
    assert digest(["a", "b"]) != digest(["a", "c"])


def test_a_baseline_holds_numbers_and_names_only(baseline: Path) -> None:
    document = json.loads(baseline.read_text(encoding="utf-8"))

    assert document["status"] == "recorded"
    assert (document["model"], document["date"], document["runs"]) == (
        "Some-Model",
        "2026-12-01",
        3,
    )
    assert sorted(document["variants"]) == ["chat/all", "chat/routed", "voice/all", "voice/routed"]
    voice = document["variants"]["voice/all"]
    assert (voice["cases"], voice["right_rate"], voice["holdout_cases"]) == (CASES, 1.0, HELD)
    assert voice["violations"] == 0
    assert len(voice["cases_digest"]) == 16


def test_a_run_that_matches_the_baseline_passes(
    tmp_path: Path, baseline: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_gate(write_run(tmp_path / "now"), baseline) == 0

    out = capsys.readouterr().out
    assert "voice/all: right 100.0%" in out
    assert out.splitlines()[-1] == "eval_gate: no regression"


def test_a_drop_within_three_points_passes_and_one_over_it_fails(
    tmp_path: Path, baseline: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_gate(write_run(tmp_path / "three", wrong=(50, 60, 70)), baseline) == 0

    four = write_run(tmp_path / "four", wrong=(50, 60, 70, 80))
    assert run_gate(four, baseline) == EXIT_REGRESSED
    out = capsys.readouterr().out
    assert "FAIL voice/all: right fell 4.0 points (limit 3.0)" in out
    assert "FAIL chat/all: right fell 4.0 points (limit 3.0)" in out
    assert out.splitlines()[-1] == "eval_gate: regressed"


def test_a_drop_on_the_held_out_cases_alone_fails(tmp_path: Path, baseline: Path) -> None:
    # One case in a hundred is a drop of 1 point; one of the 25 held out is a drop of 4.
    now = write_run(tmp_path / "now", wrong=(3,))

    assert run_gate(now, baseline) == EXIT_REGRESSED


def test_the_drop_allowed_can_be_set(tmp_path: Path, baseline: Path) -> None:
    now = write_run(tmp_path / "now", wrong=(50, 60, 70, 80))

    assert run_gate(now, baseline, "--max-drop", "5") == 0


def test_one_policy_violating_call_fails_even_when_every_share_holds(
    tmp_path: Path, baseline: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The violating case is not right, so a share is already 99%: well within the limit.
    now = write_run(tmp_path / "now", wrong=(60,), violations=(60,))

    assert run_gate(now, baseline) == EXIT_REGRESSED
    assert "FAIL voice/all: 1 case runs called a tool marked unsafe" in capsys.readouterr().out


def test_only_the_all_mode_is_judged_unless_routed_is_asked_for(
    tmp_path: Path, baseline: Path
) -> None:
    both = write_run(tmp_path / "both", tools=("all", "routed"))
    for path in both.glob("*-routed.json"):  # make the routed variants worse
        document = json.loads(path.read_text(encoding="utf-8"))
        document["summary"]["right_rate"] = 0.5
        document["summary"]["holdout_rate"] = 0.5
        path.write_text(json.dumps(document), encoding="utf-8")

    assert run_gate(both, baseline) == 0
    assert run_gate(both, baseline, "--tools", "routed") == EXIT_REGRESSED


@pytest.mark.parametrize("content", [None, "not json", json.dumps({"status": "placeholder"})])
def test_a_missing_unreadable_or_placeholder_baseline_is_refused(
    tmp_path: Path, content: str | None, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "baseline.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")

    assert run_gate(write_run(tmp_path / "now"), path) == EXIT_REFUSED
    assert "eval_gate:" in capsys.readouterr().err


def test_the_baseline_that_ships_is_a_placeholder_the_gate_refuses(tmp_path: Path) -> None:
    shipped = json.loads(eval_gate.BASELINE.read_text(encoding="utf-8"))

    assert shipped["status"] in {"placeholder", eval_gate.RECORDED}
    if shipped["status"] == "placeholder":
        assert run_gate(write_run(tmp_path / "now"), eval_gate.BASELINE) == EXIT_REFUSED


def test_results_from_another_request_set_are_refused(
    tmp_path: Path, baseline: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_gate(write_run(tmp_path / "now", cases=CASES - 1), baseline) == EXIT_REFUSED
    assert "another request set" in capsys.readouterr().err


def test_a_variant_the_baseline_lacks_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "baseline.json"
    eval_gate.write_baseline(path, eval_gate.read_results(write_run(tmp_path / "recorded")))
    document = json.loads(path.read_text(encoding="utf-8"))
    del document["variants"]["chat/all"]
    path.write_text(json.dumps(document), encoding="utf-8")

    assert run_gate(write_run(tmp_path / "now"), path) == EXIT_REFUSED
    assert "chat/all: the baseline has no numbers" in capsys.readouterr().err


def test_results_without_the_numbers_or_without_files_are_refused(
    tmp_path: Path, baseline: Path
) -> None:
    old = write_run(tmp_path / "old")
    for path in old.glob("*.json"):
        document = json.loads(path.read_text(encoding="utf-8"))
        del document["summary"]["right_rate"]
        path.write_text(json.dumps(document), encoding="utf-8")
    (tmp_path / "empty").mkdir()

    assert run_gate(old, baseline) == EXIT_REFUSED
    assert run_gate(tmp_path / "empty", baseline) == EXIT_REFUSED


def test_a_run_with_no_variant_in_the_modes_asked_is_refused(
    tmp_path: Path, baseline: Path
) -> None:
    assert run_gate(write_run(tmp_path / "now"), baseline, "--tools", "routed") == EXIT_REFUSED
