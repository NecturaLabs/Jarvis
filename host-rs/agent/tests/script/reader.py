#!/usr/bin/python3 -IS
"""Stands in for `jarvis-reader`: a browser whose every page has the same few elements.

A page repeats what was typed into it, and one at `/deaf` ends the talk when something is clicked.
A page that is sent to it is all text without its marks. One at `/still` never opens, and one at
`/numb` never answers a click. One at `/check` is a verification screen, and one at `/sent` sends
on to such a screen the first time. A preview is scrolled by the wheel alone, and one of `blind`
cannot be looked at any more after that. One of `idle` has closed by itself when it is first looked
at, and one of `half` misses a part of its page.
"""

import json
import os
import re
import socket
import threading
from pathlib import Path
from typing import IO, Any
from urllib.parse import quote

SENT_ON = set[str]()  # the pages that sent on to a verification screen
# What is never answered, and where.
UNANSWERED = {("open", "still"), ("click", "numb")}
SIZES = {"x": 0, "inner": -1, "width": 390, "height": 844, "pageWidth": 390, "pageHeight": 2000}
PICTURE = Path(__file__).parent.parent / "dot.png"
# The previews that closed by themselves.
closed: list[str] = []


def say_whole(lines: IO[bytes], words: dict[str, Any], picture: bytes = b"") -> None:
    """Send words that may be longer than a line, and a picture."""
    data = json.dumps(words).encode()
    lines.write(json.dumps({"sizes": [len(data), len(picture)]}).encode() + b"\n")
    for part in filter(None, (data, picture)):
        lines.write(json.dumps({"bytes": len(part)}).encode() + b"\n" + part)
    lines.flush()


def hear_parts(lines: IO[bytes]) -> tuple[bytes, bytes]:
    """Return the words and the bytes that the other side sent so."""
    words, more = json.loads(lines.readline())["sizes"]
    came = b""
    while len(came) < words + more:
        came += lines.read(json.loads(lines.readline())["bytes"])
    return came[:words], came[words:]


def hear_whole(lines: IO[bytes]) -> dict[str, Any]:
    """Return the words that the other side sent."""
    return json.loads(hear_parts(lines)[0])


def read(asked: dict[str, Any], ours: socket.socket) -> None:
    """Make text of a page."""
    lines = ours.makefile("rwb")
    _, page = hear_parts(lines)
    text = re.sub(r"<[^>]*>", " ", page.decode()).strip()
    told = {"url": asked["url"], "title": "Tides", "text": text, "image": "", "images": []}
    say_whole(lines, {"page": told})


def view(url: str, typed: str) -> dict[str, Any]:
    """Return what the page shows after `typed` was typed into it."""
    fields = ["textbox", "Name"], ["textbox", "Secret"], ["textbox", "File"]
    elements = [["link", "Next"], *fields, ["button", f"Send {typed}"]]
    if url.endswith("/sent") and url not in SENT_ON:
        SENT_ON.add(url)
        url = url.removesuffix("sent") + "bay/check/"
    if url.endswith(("/check", "bay/check/")):
        text = "Verifying you are human."
        return {
            "url": url,
            "title": "Just a moment...",
            "text": text,
            "elements": [],
            "withheld": False,
        }
    return {
        "url": url,
        "title": "Tides",
        "text": f"You wrote {typed}\nand {quote(quote(typed, safe=''), safe='')}",
        "elements": [[f"e{number}", *one] for number, one in enumerate(elements, 1)],
        "withheld": False,
    }


def aside(
    said: dict[str, Any], url: str | None, path: str, scrolled: int, typed: str
) -> tuple[Any, ...]:
    """Return what is told of one thing that shows no page, with its picture."""
    match said["do"]:
        case "observe" if "blind" not in path or not scrolled:
            state = {**SIZES, "y": scrolled, "status": 200, "controls": "a", "errors": []}
            state["focus"] = f"INPUT {typed}"
            state |= {"failed": ["style.css"]} if "half" in path else {}
            return ({"state": state, "build": "ab" * 32},)
        case "screenshot":
            return {"title": "Tides", "urls": [url]}, PICTURE.read_bytes()
        case "link" | "href":
            return ({"address": "https://next.example/r?token=" + "a1b2c3d4" * 6},)
        case "input_type":
            kinds = {"e3": "password", "e4": "file"}
            return ({"type": kinds.get(said["ref"], "text")},)
    return ()


def is_lost(said: dict[str, Any], url: str | None) -> bool:
    """Return whether the program is wrong about the page or its field, or gets no answer."""
    is_moved = said["do"] in {"act", "fill"} and said["page"] != url
    return (
        is_moved
        or said["do"] == "observe"
        or (said["do"] == "fill" and said["password"] != (said["expect"][0] == "e3"))
    )


def wheeled(commands: list[list[str]]) -> int:
    """Return how far these scroll."""
    return sum(int(command[2]) for command in commands if command[1] == "wheel")


def talk(asked: dict[str, Any], ours: socket.socket) -> None:
    """Do in one browser what is said, until the talk ends."""
    lines = ours.makefile("rwb")
    path = asked["preview"]["path"] if asked["preview"] else ""
    if "shut" in path:
        why = {"failed": "it is shut", "kind": "refused", "origin": "file", "note": "Go on."}
        say_whole(lines, why)
        return
    url, typed, scrolled = None, "", 0
    say_whole(lines, {"address": "http://127.0.0.1:9/index.html" if path else ""})
    while True:
        said = hear_whole(lines)
        place = said.get("url") or url or ""
        if (said["do"], place.rpartition("/")[2]) in UNANSWERED:
            continue
        if told := aside(said, url, path, scrolled, typed):
            say_whole(lines, *told)
            continue
        if is_lost(said, url):
            return
        match said["do"]:
            case "view" if "idle" in path and path not in closed:
                closed.append(path)
                url = None
            case "act":
                scrolled += wheeled(said["commands"])
            case "open" | "fill":
                url, typed = place, said.get("text", "")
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
    asked, ours = json.loads(words), socket.socket(fileno=sockets[0])
    does = read if asked["what"] == "page" else talk
    threading.Thread(target=does, args=(asked, ours), daemon=True).start()
