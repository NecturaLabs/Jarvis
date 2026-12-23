#!/usr/bin/python3 -IS
"""Stands in for `jarvis-reader`: a browser whose every page has the same few elements.

A page repeats what was typed into it, and one at `/deaf` ends the talk when something is clicked.
One at `/still` never opens, and one at `/numb` never answers a click.
"""

import json
import os
import socket
import threading
from typing import IO, Any
from urllib.parse import quote

# What is never answered, and where.
UNANSWERED = {("open", "still"), ("click", "numb")}


def say_whole(lines: IO[bytes], words: dict[str, Any]) -> None:
    """Send words that may be longer than a line."""
    data = json.dumps(words).encode()
    lines.write(json.dumps({"sizes": [len(data), 0]}).encode() + b"\n")
    lines.write(json.dumps({"bytes": len(data)}).encode() + b"\n" + data)
    lines.flush()


def hear_whole(lines: IO[bytes]) -> dict[str, Any]:
    """Return what the other side sent so."""
    left, came = sum(json.loads(lines.readline())["sizes"]), b""
    while len(came) < left:
        came += lines.read(json.loads(lines.readline())["bytes"])
    return json.loads(came)


def view(url: str, typed: str) -> dict[str, Any]:
    """Return what the page shows after `typed` was typed into it."""
    fields = ["textbox", "Name"], ["textbox", "Secret"], ["textbox", "File"]
    elements = [["link", "Next"], *fields, ["button", f"Send {typed}"]]
    return {
        "url": url,
        "title": "Tides",
        "text": f"You wrote {typed}\nand {quote(quote(typed, safe=''), safe='')}",
        "elements": [[f"e{number}", *one] for number, one in enumerate(elements, 1)],
        "withheld": False,
    }


def talk(asked: dict[str, Any], ours: socket.socket) -> None:
    """Do in one browser what is said, until the talk ends."""
    lines = ours.makefile("rwb")
    path = (asked["preview"] or {}).get("path", "")
    if "shut" in path:
        why = {"failed": "it is shut", "kind": "refused", "origin": "file", "note": "Go on."}
        say_whole(lines, why)
        return
    url, typed = None, ""
    say_whole(lines, {"address": "http://127.0.0.1:9/index.html" if path else ""})
    while True:
        said = hear_whole(lines)
        place = said.get("url") or url or ""
        if (said["do"], place.rpartition("/")[2]) in UNANSWERED:
            continue
        match said["do"]:
            case "open":
                url, typed = place, ""
            case "link" | "href":
                say_whole(lines, {"address": "https://next.example/r?token=" + "a1b2c3d4" * 6})
                continue
            case "input_type":
                kinds = {"e3": "password", "e4": "file"}
                say_whole(lines, {"type": kinds.get(said["ref"], "text")})
                continue
            case "fill":
                is_bound = said["page"] == url
                if not is_bound or said["password"] != (said["expect"][0] == "e3"):
                    return
                typed = said["text"]
            case "click" if place.endswith("/deaf"):
                ours.shutdown(socket.SHUT_RDWR)
                return
        say_whole(lines, {"view": url and view(url, typed)})


server = socket.socket(fileno=os.dup(0))
server.recv(1 << 20)
while True:
    words, sockets, _, _ = socket.recv_fds(server, 1 << 20, 1)
    if not words:
        break
    ours = socket.socket(fileno=sockets[0])
    threading.Thread(target=talk, args=(json.loads(words), ours), daemon=True).start()
