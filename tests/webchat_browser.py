#!/usr/bin/python3
"""A stand-in for `agent-browser` in a sandbox without Chrome: one page that always loads."""

import json
import pathlib
import sys

kept = pathlib.Path("page.json")  # it is started anew for each question
page = json.loads(kept.read_text(encoding="utf-8")) if kept.exists() else {"url": ""}


def answer(command: list[str]) -> dict[str, object]:
    """Return what the browser says of one command."""
    if command[0] == "open":
        page["url"] = command[1]
    size = {"width": 1280, "height": 633, "x": 0, "y": 0}
    said: dict[str, dict[str, object]] = {
        "open": {"url": page["url"], "title": "Tides"},
        "get": {"url": page["url"], "title": "Tides", "text": "High at noon."},
        "snapshot": {"refs": {}, "snapshot": '- heading "Tides"'},
        "eval": {"origin": page["url"], "result": {"status": 200, **size}},
        "console": {"messages": []},
        "errors": {"errors": []},
    }
    return said.get(command[0], {})


if sys.argv[-1] == "close":
    print(json.dumps({"success": True, "data": {"closed": True}}))
else:
    asked = json.loads(sys.stdin.read() or "[]")
    rows = [
        {"command": one, "success": True, "error": None, "result": answer(one)} for one in asked
    ]
    kept.write_text(json.dumps(page), encoding="utf-8")
    print(json.dumps(rows))
