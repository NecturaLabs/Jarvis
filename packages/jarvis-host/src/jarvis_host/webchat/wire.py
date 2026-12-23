"""What a worker's meter, todo and checkpoint lines may carry, checked on the server's side.

The worker runs in the profile's sandbox, so every line it writes is untrusted: each is read as
plain data, with known keys only, bounded types and sizes. A line that does not pass is dropped.
"""

import json
import math
import re
from typing import Final

from jarvis import contract
from jarvis.agent.longrun import heard_again, heard_row
from jarvis.jsonutil import strings
from jarvis_host.modes import MODES
from jarvis_host.webchat.steps import shown

CHECKPOINT_VERSION = 2
ENGINE_CHECKPOINT = 3  # the Rust engine's
MAX_TODOS: Final[int] = contract.LIMITS["todo"]["items"]
MAX_TODO_TEXT: Final[int] = contract.LIMITS["todo"]["characters"]
MAX_CHECKPOINT: Final = 1_000_000  # one checkpoint, as JSON
MAX_ENGINE_CHECKPOINT: Final = 48 * 1024 * 1024  # the engine's own is at most 32 MiB
MAX_WORDS: Final = 40_000
MAX_SUMMARY: Final = 400_000
MAX_STEER_WORDS: Final[int] = contract.LIMITS["message"]["characters"]
MAX_STEERS: Final = 16
MAX_LEDGER: Final = 120
MAX_LEDGER_ENTRY: Final = 240
_STATUSES = frozenset(contract.CHOICES["todo_status"])
_NUMBER_LIMIT = 10**9
_DEPTH = 12


def _count(raw: object, *, low: int = 0) -> int | None:
    return raw if type(raw) is int and low <= raw <= _NUMBER_LIMIT else None


def clean_context(raw: object) -> dict[str, int | bool] | None:
    """Keep a context reading: tokens used, the window, and whether `used` is an estimate."""
    if not isinstance(raw, dict):
        return None
    used, window, estimated = (
        _count(raw.get("used")),
        _count(raw.get("window"), low=1),
        raw.get("estimated", False),
    )
    if used is None or window is None or not isinstance(estimated, bool):
        return None
    result = {"used": used, "window": window, "estimated": estimated}
    if (prompt := _count(raw.get("prompt_tokens"))) is not None and prompt <= used:
        result["prompt_tokens"] = prompt
    return result


def clean_compacted(raw: object) -> dict[str, int] | None:
    """Keep the size of a compaction: tokens before and after."""
    if not isinstance(raw, dict):
        return None
    before, after = _count(raw.get("before")), _count(raw.get("after"))
    if before is None or after is None:
        return None
    result = {"before": before, "after": after}
    for key in ("elapsed_ms", "summary_tokens", "fixed_tokens"):
        if (count := _count(raw.get(key))) is not None:
            result[key] = count
    for flag in ("estimated", "conversation", "trimmed", "failed"):
        if raw.get(flag) is True:
            result[flag] = True
    return result


def clean_todos(raw: object) -> list[dict[str, str]] | None:
    """Keep a todo list: rows of `content`, `status` and an optional `activeForm`, masked."""
    if not isinstance(raw, list) or len(raw) > MAX_TODOS:
        return None
    rows: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            return None
        content, status, active = item.get("content"), item.get("status"), item.get("activeForm")
        if not isinstance(content, str) or not content.strip() or status not in _STATUSES:
            return None
        row = {"content": shown(content.strip(), MAX_TODO_TEXT), "status": str(status)}
        if isinstance(active, str) and active.strip():
            row["activeForm"] = shown(active.strip(), MAX_TODO_TEXT)
        rows.append(row)
    return rows


def _plain(value: object, depth: int = 0) -> bool:
    """Whether `value` is bounded JSON data: no deep nesting, finite numbers, text keys."""
    if depth > _DEPTH:
        return False
    match value:
        case bool() | None | str():
            return True
        case int():
            ok = abs(value) <= 2**63
        case float():
            ok = math.isfinite(value)
        case list():
            ok = all(_plain(item, depth + 1) for item in value)
        case dict():
            ok = all(isinstance(k, str) and _plain(v, depth + 1) for k, v in value.items())
        case _:
            ok = False
    return ok


def _seconds(value: object) -> float | None:
    """Return `value` as seconds when it is a plausible number of them, else None."""
    if isinstance(value, bool) or not isinstance(value, int | float) or not 0 <= value <= 10**7:
        return None
    return float(value)


def _words_ok(raw: dict[str, object]) -> bool:
    """Whether a snapshot's request words, steers and summary are text within their bounds."""
    words, summary, steers = raw.get("words"), raw.get("summary", ""), raw.get("steers", [])
    return (
        isinstance(words, str)
        and len(words) <= MAX_WORDS
        and isinstance(summary, str)
        and len(summary) <= MAX_SUMMARY
        and isinstance(steers, list)
        and len(steers) <= MAX_STEERS
        and all(isinstance(w, str) and len(w) <= MAX_STEER_WORDS for w in steers)
    )


def _ledger_ok(raw: object) -> list[str] | None:
    """Return a bounded ledger list, or None when malformed."""
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_LEDGER:
        return None
    if not all(isinstance(entry, str) and len(entry) <= MAX_LEDGER_ENTRY for entry in raw):
        return None
    return list(raw)


def _binding(raw: dict[str, object]) -> bool:
    proof, budget = raw.get("proof"), raw.get("budget")
    return (
        isinstance(proof, dict)
        and set(proof) == {"run", "digest", "step", "effects"}
        and isinstance(proof["run"], str)
        and re.fullmatch(r"[a-f0-9]{32}", proof["run"]) is not None
        and isinstance(proof["digest"], str)
        and re.fullmatch(r"[a-f0-9]{64}", proof["digest"]) is not None
        and _count(proof["step"]) is not None
        and _count(proof["effects"]) is not None
        and isinstance(budget, dict)
        and set(budget) == {"calls", "model_calls", "lookups", "steps"}
        and all(_count(v) is not None for v in budget.values())
    )


def _heard(raw: object) -> list[dict[str, object]]:
    """Return the outside text a request read, each piece with its origin."""
    pieces = [piece for piece in raw if isinstance(piece, dict)] if isinstance(raw, list) else []
    return [heard_row(heard_again(piece)) for piece in pieces]


def clean_engine_checkpoint(raw: dict[str, object]) -> dict[str, object] | None:
    """Keep a snapshot of a request the Rust engine works on (`engine_turn`).

    `state` is the engine's own and goes back only to it, which checks it again. `finished` holds
    the results this server gave after it. A `state` of None is a request that had not begun.
    `work` is what the server itself noted of the work so far, and `beside` what it put beside the
    user's words.
    """
    state, finished, provenance = raw.get("state"), raw.get("finished"), raw.get("provenance")
    steers = raw.get("steers")
    if not (
        isinstance(state, dict | None)
        and isinstance(finished, dict)
        and all(isinstance(result, dict) for result in finished.values())
        and isinstance(provenance, dict)
    ):
        return None
    words = {"words": "", "steers": steers}
    work = raw.get("work", {})
    plain = isinstance(work, dict) and _plain([provenance, raw.get("run"), work])
    if not (isinstance(steers, list) and _words_ok(words) and plain):
        return None
    clean: dict[str, object] = {
        "version": ENGINE_CHECKPOINT,
        "run": raw["run"],
        "state": state,
        "finished": finished,
        "steers": list(steers),
        "provenance": provenance,
        "work": work,
        "heard": _heard(raw.get("heard")),
        "beside": strings(raw.get("beside")),
    }
    return clean if len(json.dumps(clean, ensure_ascii=False)) <= MAX_ENGINE_CHECKPOINT else None


def clean_checkpoint(raw: object) -> dict[str, object] | None:
    """Keep a snapshot of a running request, to resume it after a restart.

    Only the keys the agent writes are kept (`version` 1, `words`, `steers`, `summary`, `ledger`,
    `todos`, `mode`, `provenance`, `elapsed_s`, `thorough`), each bounded. The snapshot stays on
    the server and goes back only to this profile's own worker.
    """
    if isinstance(raw, dict) and raw.get("version") == ENGINE_CHECKPOINT:
        return clean_engine_checkpoint(raw)
    if (
        not isinstance(raw, dict)
        or type(raw.get("version")) is not int
        or raw["version"] not in {1, 2}
        or not _words_ok(raw)
    ):
        return None
    todos, provenance, elapsed, ledger, thorough = (
        clean_todos(raw.get("todos", [])),
        raw.get("provenance", {}),
        _seconds(raw.get("elapsed_s", 0)),
        _ledger_ok(raw.get("ledger")),
        raw.get("thorough", False),
    )
    if (
        raw.get("mode", "normal") not in MODES
        or todos is None
        or elapsed is None
        or ledger is None
        or not isinstance(thorough, bool)
    ):
        return None
    if not isinstance(provenance, dict) or not _plain(provenance):
        return None
    clean: dict[str, object] = {
        "version": 1,
        "words": raw["words"],
        "steers": list(raw.get("steers", [])),
        "summary": raw.get("summary", ""),
        "ledger": ledger,
        "todos": todos,
        "mode": raw.get("mode", "normal"),
        "provenance": provenance,
        "elapsed_s": elapsed,
        "thorough": thorough,
    }
    if raw["version"] == CHECKPOINT_VERSION:
        if not _binding(raw):
            return None
        clean.update(version=2, proof=raw["proof"], budget=raw["budget"])
    return clean if len(json.dumps(clean, ensure_ascii=False)) <= MAX_CHECKPOINT else None


def read_todos(value: str) -> list[dict[str, str]]:
    """Read a saved todo list; a snapshot that is damaged or too long reads as none."""
    if len(value) > MAX_TODOS * (MAX_TODO_TEXT * 2 + 64):
        return []
    try:
        rows = clean_todos(json.loads(value))
    except ValueError, RecursionError:
        return []
    return rows or []
