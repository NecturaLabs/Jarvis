"""Content-free snapshot of the local Strata server's most recent completed request."""

import math

from jarvis.jsonutil import obj, objs

_PERCENT = 100
_MIB = 1024**2


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or not 0 <= value <= 2**63:
        return None
    return float(value)


def _ratio(part: object, total: object, scale: int) -> float | None:
    num, den = _number(part), _number(total)
    if num is None or not den or (scale == _PERCENT and num > den):
        return None
    rate = scale * num / den
    return round(rate, 2) if math.isfinite(rate) else None


def snapshot(metrics: dict[str, object]) -> dict[str, object]:
    """Select only measured values. Missing counters are different from measured zeroes."""
    engine = obj(metrics.get("engine"))
    hardware = obj(metrics.get("hardware"))
    requests = objs(metrics.get("requests"))
    last = requests[0] if requests else {}
    mode = engine.get("drafting")
    first = _number(last.get("first_engine_token_s"))
    return {
        "context": _number(engine.get("max_context")),
        "drafting": mode
        if isinstance(mode, str) and mode in {"mtp", "dflash2", "off", "auto"}
        else None,
        "ram_mib": _ratio(hardware.get("ram_used"), _MIB, 1),
        "vram_mib": _ratio(hardware.get("gpu_mem_used"), _MIB, 1),
        "first_token_ms": round(first * 1000, 2) if first is not None else None,
        "prompt_ms": _number(last.get("prompt_ms")),
        "prompt_tokens": _number(last.get("prompt_tokens")),
        "reused_tokens": _number(last.get("reused")),
        "reuse_percent": _ratio(last.get("reused"), last.get("prompt_tokens"), _PERCENT),
        "tokens_per_second": _ratio(last.get("output_tokens"), last.get("decode_ms"), 1000),
        "draft_acceptance_percent": _ratio(
            last.get("drafts_accepted"), last.get("drafts_offered"), _PERCENT
        ),
    }


def lines(data: dict[str, object]) -> list[str]:
    """Keep machine-wide memory separate from per-request figures."""

    def show(key: str, suffix: str = "") -> str:
        number = _number(data.get(key))
        return "unknown" if number is None else f"{number:,.2f}".rstrip("0").rstrip(".") + suffix

    return [
        f"Strata context {show('context')} tokens, drafting {data.get('drafting') or 'unknown'}",
        f"Machine RAM used {show('ram_mib', ' MiB')}, VRAM used {show('vram_mib', ' MiB')}",
        (
            f"Last request · first token {show('first_token_ms', ' ms')}, "
            f"prompt {show('prompt_ms', ' ms')}, reused {show('reuse_percent', '%')}, "
            f"decode {show('tokens_per_second', ' tok/s')}, "
            f"drafts accepted {show('draft_acceptance_percent', '%')}"
        ),
    ]
