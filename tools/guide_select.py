"""Measure an optional structured guide selector. Never import this from a client."""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
from guide_bench import BASE
from guide_eval import CASES
from guide_retrieval import eligible

from jarvis.config import Config
from jarvis.secretfile import read_api_key
from jarvis_host import skills
from jarvis_host.rustguides import guides_for

if TYPE_CHECKING:
    from guide_eval import Row

NATIVE = {
    "project_repair": "Diagnose or repair bugs and regressions.",
    "security_guidance": (
        "Implement or review handling of permissions, authentication, secrets, untrusted data, "
        "file I/O or networking. Combine with repair and design when applicable."
    ),
    "frontend_design": (
        "Design new interfaces or redesign existing layouts. Exclude focused repairs."
    ),
    "project_setup": "Start a new project or restructure one.",
    "testing": "Build behavior test first, or write and fix tests.",
    "databases": "Find, count or change data in a database, or write queries and schemas.",
    "game_design": "Build, design or improve a game.",
    "rendered_ui": "Check a running page visually or test interactions.",
    "documentation": "Write or review project documentation.",
    "linting": "Run or plan lint and formatting checks.",
}


def selection(text: str, ids: list[str]) -> list[str] | None:
    """Distinguish an invalid response from an explicit empty selection."""
    try:
        reply = json.loads(text)
    except ValueError:
        return None
    if not isinstance(reply, dict) or reply.keys() != {"guides"}:
        return None
    raw = reply["guides"]
    if not isinstance(raw, list) or len(raw) > len(ids) or any(key not in ids for key in raw):
        return None
    return list(dict.fromkeys(raw))


def choose(client: httpx.Client, model: str, case: Row, surface: str) -> Row:
    """Keep the selector's own time, tokens, failed format requests and abstentions."""
    catalog = (
        NATIVE
        if surface == "rust"
        else {
            g.name: skills.web_purpose(g)
            for g in guides_for(Config()).every(web=True)
            if g.name not in {"pc", "rendered-ui"}
        }
    )
    allowed = eligible(surface, case, set(catalog))
    meta = {key: description for key, description in catalog.items() if key in allowed}
    ids = list(meta)
    row = {"id": case["id"], "surface": surface, "model": model, "offered": ids}
    if not ids:
        return {**row, "selected": [], "seconds": 0, "responses": 0}
    schema = {
        "type": "object",
        "additionalProperties": False,
        "required": ["guides"],
        "properties": {
            "guides": {
                "type": "array",
                "items": {"type": "string", "enum": ids},
                "maxItems": len(ids),
            }
        },
    }
    prompt = (
        "Select every guide relevant before working on the request, including combinations. "
        "Return an empty list for unrelated or simple requests. Reading a guide never "
        "authorizes its tools. " + json.dumps(meta)
    )
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": prompt},
            {"role": "user", "content": case["words"]},
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "selection", "strict": True, "schema": schema},
        },
        "max_tokens": 100,
        "reasoning_effort": "none",
        "chat_template_kwargs": {"enable_thinking": False},
        "stream": False,
    }
    start = time.monotonic()
    response = client.post("/chat/completions", json=body)
    result = {
        **row,
        "status": response.status_code,
        "seconds": time.monotonic() - start,
        "responses": 1,
    }
    try:
        data = response.json()
        selected = (
            selection(data["choices"][0]["message"]["content"], ids)
            if response.is_success
            else None
        )
        return {**result, "selected": selected, "usage": data.get("usage")}
    except KeyError, IndexError, TypeError, ValueError:
        return {**result, "selected": None}


def main() -> None:
    """Only use the already loaded local model on disposable development or validation cases.

    Raises:
        SystemExit: missing key or unsupported trial.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--key-file", type=Path, required=True)
    parser.add_argument("--surface", choices=("web", "rust"), required=True)
    parser.add_argument("--case", required=True)
    args = parser.parse_args()
    key = read_api_key(args.key_file)
    case = next(
        (
            c
            for c in json.loads(CASES.read_text(encoding="utf-8"))
            if c["id"] == args.case and c["split"] != "locked"
        ),
        None,
    )
    if not key or not case:
        raise SystemExit("Missing key or unsupported case")
    with httpx.Client(
        base_url=BASE, trust_env=False, timeout=45, headers={"Authorization": "Bearer " + key}
    ) as client:
        model = client.get("/models").raise_for_status().json()["data"][0]
        if model["status"]["value"] != "loaded":
            raise SystemExit("Start with a loaded model")
        print(json.dumps(choose(client, model["id"], case, args.surface)))


if __name__ == "__main__":
    main()
