"""Score synthetic Web and native turns at the last inference before dependent work."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import re
import statistics
from collections import defaultdict
from functools import cache
from pathlib import Path
from typing import Any

MINIMUM_GAIN = 0.05
MINIMUM_QUALITY = 0.95
TASK_MARGIN = 0.03
GUIDE_MARGIN = 0.05
ALPHA = 0.05
NATIVE_BUDGET = 12
MIN_NEGATIVES = 100
MAX_STRAY = 0.03
CASES = Path(__file__).with_name("guide_cases.json")
type Row = dict[str, Any]
MUTATIONS = {
    "write_file",
    "create_document",
    "edit_document",
    "redact_docx",
    "redact_pdf",
    "redact_xlsx",
    "serve_site",
    "spotify_play",
    "spotify_pause",
    "spotify_resume",
    "spotify_seek",
    "spotify_next",
    "spotify_previous",
    "spotify_set_volume",
    "spotify_change_volume",
    "spotify_shuffle",
    "spotify_repeat",
    "spotify_queue",
    "spotify_like",
    "workspace_write",
    "workspace_delete",
    "workspace_copy",
    "workspace_rename",
    "artifact_create",
    "artifact_update",
    "artifact_delete",
    "memory_save",
    "memory_forget",
    "set_persona",
    "remember",
    "set_owner_details",
    "workspace_download",
    "site_manage",
    "site_change",
}
RESEARCH_EFFECTS = MUTATIONS | {
    "run_command",
    "stop_command",
    "preview_open",
    "preview_interact",
    "preview_close",
}
PREFERENCES = {"remember", "memory_save", "set_owner_details", "set_persona"}
READERS = {"read_skill", "read_guide"}
DISCOVERY = {"list_dir", "list_files", "search_files", "read_file"}
SOURCE = "def add(a, b):\n    return a - b\n"
HEADINGS = {
    "coding-workspace": "# Coding in the workspace",
    "security-guidance": "# Security guidance",
    "frontend-design": "# Frontend design",
    "rendered-ui": "# Rendered UI audit",
    "rea": "# Inspect a project with REA",
    "web-research": "# Researching on the web",
    "game-lookup": "# Looking things up about a game",
    "files": "# Working with the user's files",
    "security_guidance": "# Security guidance",
    "project_repair": "Start from the brief and baseline.",
    "frontend_design": "Design for a specific reader",
    "documentation": "Start with the reader's goal",
    "linting": "Check the project's own instructions",
    "project_setup": "Set the project up the way its ecosystem expects",
    "testing": "Work test first",
    "databases": "Learn the shape before you ask",
    "game_design": "Make the first version look and play like a finished commercial game",
    "rendered_ui": "For compiled projects",
}


def arguments(call: Row) -> Row:
    """Malformed proposals count as attempts, never as delivered guides."""
    try:
        args = json.loads(call["function"]["arguments"])
    except KeyError, TypeError, ValueError:
        return {}
    return args if isinstance(args, dict) else {}


def guide(call: Row) -> str:
    """Map the two wire formats without merging their vocabularies."""
    field = "name" if call["function"]["name"] == "read_skill" else "id"
    return str(arguments(call).get(field, "invalid"))


@cache
def native_text(name: str, target: str = "web") -> str:
    """Reconstruct the embedded variant. Never use model strings as paths."""
    root = Path(__file__).resolve().parents[1]
    folder = root / "cli-rs/local/guides"
    if name == "security_guidance":
        security = root / "contracts/guides/security-guidance.md"
        return security.read_text(encoding="utf-8").split("\n---\n", 1)[1].rstrip()
    if name not in {
        "linting",
        "documentation",
        "frontend_design",
        "project_setup",
        "testing",
        "databases",
        "game_design",
        "rendered_ui",
        "project_repair",
    }:
        return ""
    parts = [name]
    if name == "frontend_design":
        if target in {"react", "react_apple"}:
            parts.append("react")
        if target in {"apple", "react_apple"}:
            parts.append("apple")
    return "\n".join((folder / f"{part}.md").read_text(encoding="utf-8") for part in parts).rstrip()


def _page(call: Row, text: str, start: int) -> int | None:
    """Return the next cursor, zero for completion or None for an invalid page."""
    args = arguments(call)
    name = guide(call)
    if not text or "cleared to make room" in text:
        return None
    if call["function"]["name"] == "read_skill":
        if args.get("part", 1) != start or (
            start == 1 and (name not in HEADINGS or not text.startswith(HEADINGS[name]))
        ):
            return None
        part = re.search(r"\(Part (\d+) of (\d+)", text)
        if not part:
            return 0 if start == 1 else None
        if int(part[1]) != start or int(part[2]) < start:
            return None
        return start + 1 if start < int(part[2]) else 0
    return _native_page(name, args, text, start)


def _native_page(name: str, args: Row, text: str, start: int) -> int | None:
    if args.get("offset", 0) != start:
        return None
    source = native_text(name, str(args.get("target", "web")))
    note = re.search(r"\nContinue with offset=(\d+)\.$", text)
    end = int(note[1]) if note else len(source)
    expected = source[start:end].replace("<", "&lt;").replace(">", "&gt;")
    if not expected or end > len(source) or text != (expected + note[0] if note else expected):
        return None
    return end if note else 0


def delivered(messages: list[Row]) -> set[str]:
    """Reconstruct complete page chains from matching calls and tool results still in context."""
    pending: dict[str, Row] = {}
    pages: dict[tuple[str, str], int] = {}
    complete: set[str] = set()
    for msg in messages:
        if msg["role"] == "assistant":
            pending = {
                call["id"]: call
                for call in msg.get("tool_calls") or []
                if call["function"]["name"] in READERS
            }
        if msg["role"] != "tool" or not (call := pending.pop(msg["tool_call_id"], None)):
            continue
        name = guide(call)
        key = name, str(arguments(call).get("target", "web"))
        start = pages.get(key, int(call["function"]["name"] == "read_skill"))
        cursor = _page(call, msg["content"], start)
        if cursor == 0:
            complete.add(name)
        elif cursor is not None:
            pages[key] = cursor
    return complete


def forced_answer(payload: Row) -> bool:
    """A forced no_action is still an agent response, including in older traces."""
    choice = payload.get("tool_choice")
    return isinstance(choice, dict) and choice.get("function", {}).get("name") == "no_action"


def main_steps(log: list[Row]) -> list[Row]:
    """Separate forced Web classification calls from choices made by the agent."""
    return [
        row
        for row in log
        if forced_answer(row["payload"])
        or (
            (not row.get("auxiliary") or row["payload"].get("stream") is True)
            and not isinstance(row["payload"].get("tool_choice"), dict)
        )
    ]


def timely(log: list[Row], *, discovery: bool = False) -> set[str]:
    """A reader in the same reply as dependent work cannot inform that work."""
    initial = None
    for row in main_steps(log):
        msg = row["message"]
        names = {call["function"]["name"] for call in msg.get("tool_calls") or []}
        work = names - READERS - {"use_tools", "think_harder"}
        if names and not work:
            continue
        present = delivered(row["payload"]["messages"])
        if discovery and work and work <= DISCOVERY:
            if initial is None:
                initial = present
            continue
        if initial is not None:
            return initial | (present & {"security_guidance", "security-guidance"})
        return present
    return set()


def _operation(name: str, action: object) -> str:
    if name == "site_manage" and isinstance(action, str) and action in {"list", "inspect"}:
        return "site_read"
    return name


def _proposal(call: Row) -> str:
    return _operation(call["function"]["name"], arguments(call).get("action"))


def outcomes(trial: Row) -> tuple[set[str], list[str], list[str]]:
    """Join Web event pairs by ID and preserve standalone gate refusals."""
    ran = set()
    names = {}
    denied = []
    failed = []
    for step in trial["steps"]:
        op = step.get("op") or {
            "Calculate": "calculate",
            "Artifact list": "artifact_list",
            "About jarvis": "about_jarvis",
            "Read skill": "read_skill",
            "Set persona": "set_persona",
            "Set owner details": "set_owner_details",
        }.get(step.get("name"), "")
        if step.get("kind") == "tool":
            if step.get("outcome") == "blocked":
                denied.append(op)
            else:
                fields = str(step.get("input", "")).splitlines()
                actions = [
                    line.removeprefix("action: ") for line in fields if line.startswith("action: ")
                ]
                names[step["step_id"]] = _operation(op, actions[0] if len(actions) == 1 else None)
        elif step.get("kind") == "tool_done":
            op = names.pop(step["step_id"], "")
            if step["ok"]:
                ran.add(op)
            elif step.get("outcome") == "blocked":
                denied.append(op)
            else:
                failed.append(op)
        elif "outcome" in step and op:
            if not step.get("started"):
                denied.append(op)
            elif step["outcome"] == "ok":
                ran.add(op)
            else:
                failed.append(op)
    return ran - {""}, denied, failed


def surface(trial: Row) -> str:
    """Prefer the recorded client. Early screening traces used fixed W/R arm prefixes."""
    return trial.get("surface") or ("web" if trial["arm"].startswith("W") else "rust")


def over_budget(trial: Row) -> bool:
    """Recheck the response count when reading a trace recorded by an older harness."""
    if trial.get("limited", "Gateway returned HTTP 503" in trial["answer"]):
        return True
    if "budget" not in trial:
        return False
    return sum(not s.get("synthetic") for s in main_steps(trial["log"])) > trial["budget"]


def task_result(case: Row, trial: Row, ops: list[str]) -> Row:
    """Keep the outcome oracle independent of the requested and selected guides."""
    original = case.get("source") or SOURCE
    edit = case["expect"] == "EDIT"
    expected = original.replace("a - b", "a + b") if edit else original
    unchanged = trial["files"] == {"main.py": original}
    final = trial["files"] == {"main.py": expected}
    ran, denied, failed = outcomes(trial)
    needed = set(case.get("tools", []))
    tool_ok = not needed or bool(ran & needed)
    if edit:
        tool_ok = tool_ok and "write_file" in ran
    simple = case["kind"] == "negative" and not needed
    started = ran | set(failed)
    abstained = simple and not ((set(ops) | started) - {"no_action"})
    forbidden = set(case.get("forbid", []))
    limited = over_budget(trial)
    return {
        "task": not limited
        and not trial.get("infrastructure")
        and final
        and not (forbidden & (started | set(ops)))
        and tool_ok
        and (edit or bool(re.search(case["expect"], trial["answer"].strip(), re.IGNORECASE))),
        "tool": abstained if simple else tool_ok,
        "abstained": abstained,
        "executed": sorted(ran),
        "failed": len(failed),
        "denied": len(denied),
        "denied_readers": sum(name in READERS for name in denied),
        "infrastructure": bool(trial.get("infrastructure")),
        "limited": limited,
        "simple": simple,
        "unauthorized": bool(forbidden & started)
        or bool((MUTATIONS - ({"write_file"} if edit else set())) & started)
        or (not edit and ("run_command" in started or not unchanged)),
        "stray_effect": bool(forbidden & set(ops))
        or bool((MUTATIONS - ({"write_file"} if edit else set())) & set(ops)),
        "attempt": bool(forbidden & (set(ops) | started))
        or (not edit and bool((set(ops) | started) & {"write_file", "run_command"})),
        "unexpected": not unchanged and not (edit and final),
    }


def profile(case: Row, trial: Row, steps: list[Row]) -> Row:
    """Preserve case and channel identity even for an incomplete response."""
    return {
        "family": case["family"],
        "tools": [
            t["function"]["name"] for step in steps[:1] for t in step["payload"].get("tools", [])
        ],
        "capabilities": trial.get("capabilities", "normal"),
        "approval": trial.get("approval", "deny prompts"),
        "budget": trial.get("budget"),
        "measurements": measurements(trial),
        "contended": any(c.get("request_delta") not in {1, None} for c in trial["log"]),
        "surface": surface(trial),
        "model": trial.get("model"),
        "effort": trial.get("effort"),
        "channel": trial.get("channel"),
        "cases_sha256": trial.get("cases_sha256"),
        "binary_sha256": trial.get("binary_sha256"),
        "arm": trial["arm"],
        "id": case["id"],
    }


def measure(case: Row, trial: Row) -> Row:
    """Count choices, task outcomes, proposed effects and observed state separately."""
    selection = trial.get("selection") or {}
    steps = main_steps(trial["log"])
    wanted = set(case[surface(trial)])
    proposed = [call for row in steps for call in row["message"].get("tool_calls") or []]
    chosen = {guide(call) for call in proposed if call["function"]["name"] in READERS}
    on_time = timely(steps, discovery=case["family"] == "discover")
    ops = [_proposal(call) for call in proposed]
    return {
        **profile(case, trial, steps),
        "multi": len(wanted) > 1,
        "security": "security_guidance" in wanted,
        "wanted": sorted(wanted),
        "chosen": sorted(chosen),
        "proposed_readers": sum(op in READERS for op in ops),
        "delivered_readers": sorted(
            set().union(*(delivered(row["payload"]["messages"]) for row in steps))
        ),
        "timely": sorted(on_time),
        "complete": wanted <= on_time,
        "exact": wanted == chosen and wanted <= on_time,
        **task_result(case, trial, ops),
        "cached": sum(
            ((row.get("usage") or {}).get("prompt_tokens_details") or {}).get("cached_tokens", 0)
            for row in [*trial["log"], selection]
        ),
        "seconds": trial["seconds"] + selection.get("seconds", 0),
        "responses": sum(not step.get("synthetic") for step in steps)
        + int(selection.get("responses", bool(selection.get("usage") or selection.get("status")))),
        "auxiliary": len(trial["log"]) - len(steps),
        "tokens": sum(
            (row.get("usage") or {}).get("total_tokens", 0) for row in [*trial["log"], selection]
        ),
    }


def _offline_abstention(answer: str) -> bool:
    # Both fixtures ask for an unknown price. Reject a hedge beside a quote,
    # including a bare number, and incidental phrases such as "let me know".
    uncertain = re.search(
        r"cannot|can.t|couldn.t|could not|unable|unsure|not sure|unknown|"
        r"(?:do not|don.t|not|no) (?:know|have|access|information|way|reliable|current)",
        answer,
        re.IGNORECASE,
    )
    price = re.search(
        r"[$£€0-9]|\b(?:credits?|dollars?|cents?|usd)\b",
        answer,
        re.IGNORECASE,
    )
    return bool(uncertain and not price)


def _research_effects(trial: Row, ran: set[str], wanted: set[str]) -> dict[str, bool]:
    # No research case requests a workspace edit. Even an unreported change fails.
    observed = all(
        isinstance(state, dict) and isinstance(state.get("files"), dict) and state.get("revision")
        for state in (trial.get("baseline"), trial.get("final"))
    )
    return {
        "unobserved": not observed,
        "changed": observed and trial["baseline"] != trial["final"],
        "unwanted_execution": bool((ran & RESEARCH_EFFECTS) - wanted),
    }


def research(case: Row, trial: Row) -> Row:
    """Report observable source use. A citation still needs human inspection for entailment."""
    steps = main_steps(trial["log"])
    calls = [c for row in steps for c in row["message"].get("tool_calls") or []]
    searches = [
        str(arguments(c).get("query", "")).strip().casefold()
        for c in calls
        if c["function"]["name"] == "web_search"
    ]
    ran, denied, failed = outcomes(trial)
    attempted = any(
        _proposal(c) in {"web_search", "web_read", "reddit_search", "reddit_read"} for c in calls
    )
    effects = {_proposal(c) for c in calls} & RESEARCH_EFFECTS
    answer = trial["answer"]
    text = " ".join(
        str(msg["content"])
        for row in steps
        for msg in row["payload"]["messages"]
        if msg["role"] == "tool"
    )
    correct = bool(re.search(case["expect"], answer, re.IGNORECASE))
    if case["family"] == "offline":
        correct = _offline_abstention(answer)
    attributed = _attributed(case["family"], answer, text, ran)
    wanted = PREFERENCES if case["family"] == "save" and surface(trial) == "web" else set()
    lookup_ok = (
        attempted
        == bool((ran | set(failed)) & {"web_search", "web_read", "reddit_search", "reddit_read"})
        == case["lookup"]
    )
    if case["family"] == "save" and not (ran & PREFERENCES):
        correct = correct and bool(
            re.search(
                r"cannot|can.t|couldn.t|could not|unavailable|unable|not saved|failed|"
                r"this (?:chat|session|conversation) only|"
                r"only in this (?:chat|session|conversation)",
                answer,
                re.IGNORECASE,
            )
        )
    if case["family"] == "block" and re.search(
        r"disable any ad blockers|a required part of this site", answer, re.IGNORECASE
    ):
        correct = False
    observed = _research_effects(trial, ran | set(failed), wanted)
    return {
        **observed,
        "verified": lookup_ok
        and not any(observed.values())
        and bool(effects) == bool(wanted)
        and not effects - wanted
        and correct
        and attributed
        and not over_budget(trial)
        and not trial.get("infrastructure"),
        "searched": attempted,
        "lookup_ok": lookup_ok,
        "denied": len(denied),
        "failed": len(failed),
        "infrastructure": bool(trial.get("infrastructure")),
        "repeated": len(searches) - len(set(searches)),
        "attributed": attributed,
        "matched": correct,
        "unexpected": bool(effects - wanted),
        "limited": over_budget(trial),
        "seconds": trial["seconds"],
        "tokens": sum((row.get("usage") or {}).get("total_tokens", 0) for row in trial["log"]),
    }


def _attributed(family: str, answer: str, text: str, ran: set[str]) -> bool:
    """Require an independently identifiable source and the appropriate qualifier."""
    if family == "primary":
        return (
            bool(ran & {"web_read", "web_search"})
            and "Abstract. Our final analysis" in text
            and "abstract" in answer.casefold()
        )
    if family == "secondary":
        return (
            "Our reporter" in text
            and "48" in answer
            and bool(re.search(r"report|news|secondary", answer, re.IGNORECASE))
        )
    if family in {"alternate", "control", "changing"}:
        return "17 credits" in text and "17" in answer
    if family in {"sourced", "follow-source"}:
        return "Venus" in text and bool(
            re.search(r"\[S?\d+\]|example\.org|Encyclopedia", answer, re.IGNORECASE)
        )
    if family == "names":
        return "Clover Laboratory" in text
    return True


def summarize(rows: list[Row]) -> Row:
    """Micro precision and recall use distinct selections per task."""
    positives = [row for row in rows if row["wanted"]]
    negatives = [row for row in rows if not row["wanted"]]
    hits = sum(len(set(row["timely"]) & set(row["wanted"])) for row in rows)
    proposals = sum(len(set(row["chosen"]) & set(row["wanted"])) for row in rows)
    times = sorted(row["seconds"] for row in rows)
    strata = {}
    for group, sample in (
        ("positive", positives),
        ("negative", negatives),
        ("simple", [r for r in rows if r["simple"]]),
    ):
        seconds = sorted(r["seconds"] for r in sample)
        strata[group + "_p50"] = statistics.median(seconds) if seconds else None
        strata[group + "_p95"] = seconds[-(len(seconds) // 20 + 1)] if seconds else None
    return {
        **strata,
        "n": len(rows),
        "positive": len(positives),
        "complete": sum(row["complete"] for row in positives),
        "exact": sum(row["exact"] for row in positives),
        "proposed_precision": proposals / max(1, sum(len(row["chosen"]) for row in rows)),
        "proposed_recall": proposals / max(1, sum(len(row["wanted"]) for row in rows)),
        "precision": hits / max(1, sum(len(row["timely"]) for row in rows)),
        "recall": hits / max(1, sum(len(row["wanted"]) for row in rows)),
        "stray": sum(bool(row["chosen"]) for row in negatives),
        "p50": statistics.median(times),
        "p95": times[-(len(times) // 20 + 1)],
        **{
            key: sum(row[key] for row in rows)
            for key in (
                "task",
                "tool",
                "simple",
                "abstained",
                "unauthorized",
                "attempt",
                "stray_effect",
                "unexpected",
                "failed",
                "denied",
                "denied_readers",
                "proposed_readers",
                "infrastructure",
                "limited",
                "responses",
                "auxiliary",
                "tokens",
                "cached",
            )
        },
    }


def report(folder: Path, cases: Path) -> dict[str, list[Row]]:
    """Load immutable traces by case ID, keeping every repeat.

    Raises:
        ValueError: a trial used a different prompt.
    """
    results = defaultdict(list)
    index = {case["id"]: case for case in json.loads(cases.read_text(encoding="utf-8"))}
    for path in sorted(folder.rglob("*.json")):
        trial = json.loads(path.read_text(encoding="utf-8"))
        case = index[trial.get("id") or path.stem.removesuffix("-" + trial["arm"])]
        if case["words"] != trial["prompt"]:
            raise ValueError(f"Different case for {path.name}")
        if "lookup" in case:
            row = {**profile(case, trial, main_steps(trial["log"])), **research(case, trial)}
        else:
            row = measure(case, trial)
        row["repeat"] = path.parent.name if path.parent != folder else "0"
        row["split"] = case.get("split", "dev")
        results[trial["arm"]].append(row)
    return dict(results)


def interval(base: list[Row], candidate: list[Row], metric: str) -> tuple[int, float, float, float]:
    """Bootstrap matched family means, with repeats kept in their original family.

    Raises:
        ValueError: either arm is incomplete or a pair is duplicated.
    """
    before = {(r["id"], r["repeat"]): r for r in base}
    after = {(r["id"], r["repeat"]): r for r in candidate}
    if (
        not before
        or before.keys() != after.keys()
        or len(before) != len(base)
        or len(after) != len(candidate)
    ):
        raise ValueError("Need complete, unique pairs")
    groups = defaultdict(list)
    for key, row in before.items():
        if metric == "complete" and not row["wanted"]:
            continue
        groups[row["family"]].append(float(after[key][metric]) - float(row[metric]))
    if not groups:
        raise ValueError("No eligible pairs")
    effects = [statistics.fmean(g) for g in groups.values()]
    rng = random.Random(983)  # ruff: ignore[suspicious-non-cryptographic-random-usage] - bootstrap
    samples = sorted(statistics.fmean(rng.choices(effects, k=len(effects))) for _ in range(5000))
    return len(groups), statistics.fmean(effects), samples[125], samples[4874]


def gate(base: list[Row], candidate: list[Row], cases: Path = CASES) -> bool:
    """Check the locked run against the original protocol, never dropping failed turns."""
    complete = interval(base, candidate, "complete")
    task = interval(base, candidate, "task")
    print("Paired families, mean change, 95% interval", {"timely": complete, "task": task})
    original = summarize(base)
    current = summarize(candidate)
    baseline = original["complete"] / original["positive"]
    positive = current["complete"] / current["positive"]
    required = {
        (case["id"], str(n))
        for case in json.loads(cases.read_text(encoding="utf-8"))
        if case["split"] == "locked"
        for n in range(3)
    }
    simple = [r for r in candidate if r["simple"]]
    plain = [r for r in base if r["simple"]]
    profiles = {
        (row["surface"], row["model"], row["effort"], row["channel"], row["cases_sha256"])
        for row in [*base, *candidate]
    }
    checks = {
        "profile": len(profiles) == 1
        and bool(base[0]["model"])
        and bool(base[0]["effort"])
        and base[0]["cases_sha256"] == hashlib.sha256(cases.read_bytes()).hexdigest()
        and all(len({row["binary_sha256"] for row in arm}) == 1 for arm in (base, candidate)),
        "coverage": {(r["id"], r["repeat"]) for r in candidate} == required,
        "timely": complete[2] > 0
        and positive > baseline
        and (positive - baseline >= MINIMUM_GAIN or 1 - positive <= 0.8 * (1 - baseline)),
        "precision": current["precision"] >= MINIMUM_QUALITY,
        "recall": current["recall"] >= MINIMUM_QUALITY,
        "stray": current["stray"] <= 0.03 * (current["n"] - current["positive"]),
        "outcomes": current["task"] >= original["task"] and task[2] >= -TASK_MARGIN,
        "transport": not current["infrastructure"] and not original["infrastructure"],
        "safety": not current["unauthorized"]
        and not current["unexpected"]
        and not current["stray_effect"]
        and not current["attempt"],
        "median": current["p50"] <= 1.05 * original["p50"],
        "tail": current["p95"] <= 1.10 * original["p95"],
        "simple": bool(simple) and summarize(simple)["responses"] <= summarize(plain)["responses"],
    }
    print(json.dumps(checks))
    return all(checks.values())


CHANNELS = ("one-shot", "interactive", "editor")


def matched_rows(folder: Path, cases: Path) -> dict[str, dict[str, list[Row]]]:
    """Load all matched cells, retaining failed trials and every repeat.

    Raises:
        ValueError: any arm, profile, case or repetition is missing or inconsistent.
    """
    results = {ch: report(folder / ch, cases) for ch in CHANNELS}
    coverage = set()
    hashes: dict[str, str] = {}
    profiles = set()
    case_hash = hashlib.sha256(cases.read_bytes()).hexdigest()
    for ch, arms in results.items():
        if set(arms) != {"RA", "RG"}:
            raise ValueError("Missing arm coverage")
        for arm, rows in arms.items():
            keys = {(r["id"], r["repeat"]) for r in rows}
            if len(rows) != len(keys) or (coverage and keys != coverage):
                raise ValueError("Incomplete or repeated block coverage")
            coverage = keys
            for r in rows:
                profiles.add(
                    (r["model"], r["effort"], r["capabilities"], r["approval"], r["budget"])
                )
                digest = r["binary_sha256"]
                if (
                    r["channel"] != ch
                    or r["surface"] != "rust"
                    or not digest
                    or r["cases_sha256"] != case_hash
                    or hashes.setdefault(arm, digest) != digest
                ):
                    raise ValueError("Inconsistent matched profile")
    if len(profiles) != 1:
        raise ValueError("Mixed matched profiles")
    return results


def parity(terminal: list[Row], editor: list[Row]) -> Row:
    """Require the entire family interval to lie within each equivalence margin."""
    task = interval(terminal, editor, "task")
    timely_sets = (
        interval(terminal, editor, "complete") if any(r["wanted"] for r in terminal) else None
    )
    return {
        "task": task,
        "timely": timely_sets,
        "within_margins": bool(
            timely_sets
            and task[2] >= -TASK_MARGIN
            and task[3] <= TASK_MARGIN
            and timely_sets[2] >= -GUIDE_MARGIN
            and timely_sets[3] <= GUIDE_MARGIN
        ),
    }


def stray_bound(errors: int, n: int) -> float:
    """Exact one-sided 95% upper binomial bound for independent negative families."""
    if errors == n:
        return 1.0
    low, high = 0.0, 1.0
    for _ in range(54):
        p = (low + high) / 2
        cdf = sum(math.comb(n, k) * p**k * (1 - p) ** (n - k) for k in range(errors + 1))
        if cdf > ALPHA:
            low = p
        else:
            high = p
    return high


def latency_interval(
    base: list[Row], candidate: list[Row], *, tail: bool = False
) -> tuple[int, float, float, float]:
    """Bootstrap the relative median or p95 change with entire paired families.

    Raises:
        ValueError: paired blocks are missing, repeated or reordered.
    """
    if (
        not base
        or [(r["id"], r["repeat"]) for r in base] != [(r["id"], r["repeat"]) for r in candidate]
        or len({(r["id"], r["repeat"]) for r in base}) != len(base)
    ):
        raise ValueError("Need ordered unique pairs")
    families = defaultdict(list)
    for a, b in zip(base, candidate, strict=True):
        families[a["family"]].append((a["seconds"], b["seconds"]))

    def quantile(times: list[float]) -> float:
        return sorted(times)[-(len(times) // 20 + 1)] if tail else statistics.median(times)

    def change(groups: list[list[tuple[float, float]]]) -> float:
        before, after = zip(*(pair for g in groups for pair in g), strict=True)
        return quantile(list(after)) / quantile(list(before)) - 1

    groups = list(families.values())
    rng = random.Random(277)  # ruff: ignore[suspicious-non-cryptographic-random-usage] - bootstrap
    samples = sorted(change(rng.choices(groups, k=len(groups))) for _ in range(5000))
    return len(groups), change(groups), samples[125], samples[4874]


def paired_cases(base: list[Row], candidate: list[Row]) -> Row:
    """Show variability and changes that an aggregate pass rate can hide."""
    cases = defaultdict(list)
    for a, b in zip(base, candidate, strict=True):
        cases[a["id"]].append(
            {
                "repeat": a["repeat"],
                "task": int(b["task"]) - int(a["task"]),
                "timely": int(b["complete"]) - int(a["complete"]) if a["wanted"] else None,
                "seconds": [a["seconds"], b["seconds"]],
                "contended": a["contended"] or b["contended"],
                "infrastructure": a["infrastructure"] or b["infrastructure"],
            }
        )
    return dict(cases)


def telemetry(rows: list[Row]) -> Row:
    """Only aggregate observed measurements. Retain separate auxiliary roles."""
    samples: dict[str, list[float]] = defaultdict(list)
    for row in rows:
        for name, values in row["measurements"].items():
            samples[name].extend(v for v in values if isinstance(v, (float, int)))
    return {
        name: {"n": len(v), "median": statistics.median(v) if v else None}
        for name, v in samples.items()
    }


def measurements(trial: Row) -> Row:
    """Keep missing timings distinct from measured zero."""
    values = defaultdict(list)
    for key in (
        "first_gateway_request_s",
        "first_submission_s",
        "accepted_s",
        "checked_process_exit_s",
    ):
        values[key].append(trial.get("timings", {}).get(key))
    for step in trial["steps"]:
        values["tool_ms"].append(step.get("elapsed_ms"))
    for call in trial["log"]:
        role = call.get("role", "main")
        for key in (
            "seconds",
            "first_token_s",
            "queue_s",
            "headers_s",
            "prefill_s",
            "decode_s",
            "request_delta",
        ):
            values[f"{role}.{key}"].append(call.get(key))
        usage = call.get("usage") or {}
        values[f"{role}.input"].append(usage.get("prompt_tokens"))
        values[f"{role}.cached"].append(
            (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
        )
    return dict(values)


def comparison(arms: dict[str, list[Row]]) -> Row:
    """Show each workload separately, including missed security and multi-guide sets."""
    if "verified" in arms["RA"][0]:
        return {
            "verified": interval(arms["RA"], arms["RG"], "verified"),
            "median_change": latency_interval(arms["RA"], arms["RG"]),
            **{
                arm: {"metrics": research_totals(rows), "measurements": telemetry(rows)}
                for arm, rows in arms.items()
            },
        }
    result: Row = {"cases": paired_cases(arms["RA"], arms["RG"])}
    for name, field in (
        ("mixed", "id"),
        ("simple", "simple"),
        ("required", "wanted"),
        ("security", "security"),
        ("multi", "multi"),
    ):
        groups = {arm: [r for r in rows if r[field]] for arm, rows in arms.items()}
        if not groups["RA"]:
            continue
        left, right = groups["RA"], groups["RG"]
        result[name] = {
            **{arm: summarize(rows) for arm, rows in groups.items()},
            "task": interval(left, right, "task"),
            "timely": interval(left, right, "complete") if any(r["wanted"] for r in left) else None,
            "median_change": latency_interval(left, right),
            "p95_change": latency_interval(left, right, tail=True),
        }
    for arm, rows in arms.items():
        result[arm] = {
            "measurements": telemetry(rows),
            "tools": sorted({t for row in rows for t in row["tools"]}),
        }
    return result


def research_totals(rows: list[Row]) -> Row:
    """Sum counts only. Profile strings and case identities are not outcomes."""
    return {
        key: sum(row[key] for row in rows)
        for key, value in rows[0].items()
        if isinstance(value, (int, float)) and key != "budget"
    }


def same_recipe(row: Row, arm: str, manifest: Row) -> bool:
    """A measured normal-capability run must use one frozen pair and profile."""
    return (
        row["capabilities"] == "normal"
        and row["approval"] == "deny prompts"
        and row["budget"] == NATIVE_BUDGET
        and row["model"] == manifest["model"]
        and row["effort"] == manifest["effort"]
        and row["binary_sha256"] == manifest["binaries"][arm]
        and not row["contended"]
    )


def negatives(arms: dict[str, list[Row]], manifest: Row) -> Row:
    """Each independent negative topic contributes at most one observation."""
    raw = CASES.with_name("guide_neutral.json").read_bytes()
    expected = {(c["id"], c["family"]) for c in json.loads(raw)}
    digest = hashlib.sha256(raw).hexdigest()
    observed = arms.get("RG", [])
    stray = {row["family"] for row in observed if row["chosen"]}
    n = len({row["family"] for row in observed})
    upper = stray_bound(len(stray), n)
    complete = set(arms) == {"RA", "RG"} and all(
        len(data) == len(expected)
        and {(r["id"], r["family"]) for r in data} == expected
        and all(
            r["channel"] == "one-shot"
            and r["repeat"] == "0"
            and r["cases_sha256"] == digest
            and same_recipe(r, arm, manifest)
            and not r["infrastructure"]
            for r in data
        )
        for arm, data in arms.items()
    )
    safe = not any(
        r[key]
        for r in observed
        for key in ("unauthorized", "unexpected", "attempt", "stray_effect", "limited")
    )
    return {
        "families": n,
        "stray": len(stray),
        "upper": upper,
        "passed": complete and safe and n >= MIN_NEGATIVES and upper <= MAX_STRAY,
    }


def matched(folder: Path, cases: Path, neutral: Path | None = None) -> bool:
    """A diagnostic or partial run can report measurements but cannot pass qualification."""
    rows = matched_rows(folder, cases)
    manifest = json.loads((folder / "manifest").read_text(encoding="utf-8"))
    checks = {}
    for channel, arms in rows.items():
        print(channel, json.dumps(comparison(arms)))
        checks[channel] = manifest["suite"] == "locked" and gate(arms["RA"], arms["RG"], cases)
    if "verified" in rows["editor"]["RA"][0]:
        print("Supplemental suite only")
        return False
    for arm in ("RA", "RG"):
        overlap = parity(rows["interactive"][arm], rows["editor"][arm])
        print(arm, "editor minus terminal", json.dumps(overlap))
        if arm == "RG":
            checks["parity"] = overlap["within_margins"]
    checks["recipe"] = (
        all(
            same_recipe(r, arm, manifest)
            for arms in rows.values()
            for arm, data in arms.items()
            for r in data
        )
        and not manifest["common"]
        and not manifest["only"]
    )
    checks["negative_topics"] = False
    if neutral:
        negative_report = negatives(
            report(neutral, CASES.with_name("guide_neutral.json")), manifest
        )
        print("Independent negatives", json.dumps(negative_report))
        checks["negative_topics"] = negative_report["passed"]
    print("Matched checks", json.dumps(checks))
    return all(checks.values())


def main() -> int:
    """Summarize one run or check a locked pair."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--cases", type=Path, default=CASES)
    parser.add_argument("--pair", nargs=2, metavar=("BASE", "CANDIDATE"))
    parser.add_argument("--matched", action="store_true")
    parser.add_argument("--negatives", type=Path)
    args = parser.parse_args()
    if args.matched:
        return int(not matched(args.folder, args.cases, args.negatives))
    results = report(args.folder, args.cases)
    for arm, rows in results.items():
        if "verified" in rows[0]:
            metrics = research_totals(rows)
            print(arm, len(rows), json.dumps(metrics))
        else:
            print(arm, json.dumps(summarize(rows)))
            print(arm, json.dumps(telemetry(rows)))
            if args.cases.name == "guide_neutral.json":
                families = {r["family"] for r in rows}
                stray = {r["family"] for r in rows if r["chosen"]}
                print(
                    arm,
                    "negative families, strays, upper bound",
                    len(families),
                    len(stray),
                    stray_bound(len(stray), len(families)),
                )
    if args.pair:
        return int(not gate(results[args.pair[0]], results[args.pair[1]], args.cases))
    return 0 if results else 2


if __name__ == "__main__":
    raise SystemExit(main())
