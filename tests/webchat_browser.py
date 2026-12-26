#!/usr/bin/python3
"""A stand-in for `agent-browser` in a sandbox without Chrome: one page that always loads.

Of a preview it shows what is served, asked for through the proxy as Chrome would.
"""

import base64
import json
import os
import pathlib
import re
import socket
import sys
from urllib.parse import urlsplit

kept = pathlib.Path("page.json")  # it is started anew for each question
page = json.loads(kept.read_text(encoding="utf-8")) if kept.exists() else {"url": ""}


def served(address: str) -> str:
    """Return the text of a preview's page, or of why there is none."""
    proxy = urlsplit(os.environ["AGENT_BROWSER_PROXY"])
    signed = base64.b64encode(f"{proxy.username}:{proxy.password}".encode()).decode()
    head = f"Host: {urlsplit(address).netloc}\r\nProxy-Authorization: Basic {signed}\r\n"
    try:
        with socket.create_connection((proxy.hostname, proxy.port), timeout=5) as line:
            line.sendall(f"GET {address} HTTP/1.1\r\n{head}Connection: close\r\n\r\n".encode())
            said = line.makefile("rb").read().decode()
            return re.sub(r"<[^>]*>", " ", said.partition("\r\n\r\n")[2])
    except OSError as exc:
        return f"No page: {exc}"


def answer(command: list[str]) -> dict[str, object]:
    """Return what the browser says of one command."""
    if command[0] == "open":
        page["url"], page["text"] = command[1], "High at noon."
        if command[1].startswith("http://127.0.0.1:"):
            page["text"] = served(command[1])
    size = {"width": 1280, "height": 633, "x": 0, "y": 0}
    said: dict[str, dict[str, object]] = {
        "open": {"url": page["url"], "title": "Tides"},
        "get": {"url": page["url"], "title": "Tides", "text": page.get("text", "")},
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
