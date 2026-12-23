"""Ask both gates about random calls and report each difference (`host-rs/gate`, `jarvis.callgate`).

    cargo build --release --example ask -p jarvis-gate   (in host-rs)
    uv run python tests/rust_gate.py <the program> [--calls 60000] [--seed 1] [--plant]

Each call has a random tool, request, settings and arguments, made of a few words, paths and
strange letters, so that values often meet the texts they are compared with. `--plant` changes one
rule on the Python side, to see that a difference is noticed.

    uv run python tests/rust_gate.py <host-rs target>/release/jarvis-tools --decides

makes each call with Python's gate and again with the program deciding (`[tools] gate = "rust"`):
what the model reads, the audit log and what the request notes of the call have to be the same.
"""

import argparse
import json
import logging
import random
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import IO, Any, cast

from test_gate_cases import (
    CALLS,
    allowed,
    checked,
    checked_words,
    instructed,
    operation,
    told_request,
)

from jarvis import callgate, gatewire, paths
from jarvis.audit import AuditLog
from jarvis.callgate import ApprovedCall, CallGate
from jarvis.operations import Result, handling
from jarvis.policy import Origin
from jarvis.ratelimit import ActionRate
from jarvis.redact import TYPING
from jarvis_host.rustgate import RustGate

type Json = dict[str, Any]
WS = "/home/user/Jarvis"
WORDS = (
    *("notes", "note", "noted", "plans", "garden", "gardens", "tea", "door", "doors", "the", "of"),
    *("shut", "down", "shut_down", "mute", "muted", "set", "a", "overwrite", "green", "20", "+10"),
    *("-10", "30%", "\u0663\u0660", "007", "3.5", "1234567890", "1,000", "\u00bd", "2\u00b2", "v2"),
    *("Stra\u00dfe", "STRASSE", "\u03c3\u03bf\u03c6\u03cc\u03c2", "\u0130stanbul", "\ufb01le"),
    *("\u13a0\u13a1\u13a2\u13a3", "\uab70\uab71\uab72\uab73", "n\u200bo\u00adtes", "note\u0301s"),
    *("\uff4e\uff4f\uff54\uff45\uff53", "\u05d2\u05d9\u05e0\u05d4", "\u4f60\u597d\u4e16\u754c"),
    *("\U0001d7d8\U0001d7d9", "\u24b6\u24b7\u24b8\u24b9", "\U0001f600", "it's", "'tea'", '"tea"'),
    *("\u201cgreen doors\u201d", "https://green.example/doors", "www.green.example", "xwww.a.b"),
    *(
        "notes.txt",
        "shop/notes.txt",
        "./notes.txt",
        "plans/tea.md",
        "~/plans/tea.md",
        "C:\\a\\n.txt",
    ),
)
GAPS = (
    *" " * 12,
    "\n",
    "\t",
    ", ",
    ". ",
    "\x1c",
    "\x1f",
    "\x85",
    "\u2028",
    "\u00a0",
    "/",
    "-",
    "_",
    "",
)
FILES = ("notes.txt", "plans/tea.md", "shop/notes.txt", "shop/a b.md", "tea.md", "shop/plans/x.py")
ORIGINS = [
    *(origin.value for origin in Origin),
    *("memory", "memory-own", "memory-private", "memory-process", "nowhere"),
]
TOLD = ("write_file", "write_file", "open_app", "schedule_add", "memory_save", "artifact_delete")
SERIOUS = (*[""] * 9, "it powers off, restarts or suspends the PC, or logs out")


class Maker:
    """Makes random calls, the same for the same seed."""

    def __init__(self, seed: int) -> None:
        super().__init__()
        self.space = WS  # Jarvis's own folder, as this call knows it
        self.random = random.Random(seed)  # ruff: ignore[suspicious-non-cryptographic-random-usage]

    def few(self, most: int) -> str:
        pick = self.random.choice
        return "".join(pick(WORDS) + pick(GAPS) for _ in range(self.random.randint(0, most)))

    def often(self, chance: float) -> bool:
        return self.random.random() < chance

    def path(self) -> str:
        pick = self.random.choice
        before = ("", "", "", "./", "~/", f"{WS}/", "/home/user/Documents/", "../", "/", "//", " ")
        if self.often(0.5):
            return pick(FILES)
        return pick(before) + pick((*FILES, *FILES, "", "/", "..", self.few(2)))

    def value(self, key: str) -> object:
        pick = self.random.choice
        if key == "path" and self.often(0.95):
            return self.path()
        others = (20, -10, 0, 30, 7, True, False, None, 1.0, 2.5, ["tea", 1.0], {"a": "it's"}, "")
        return self.few(5) if self.often(0.7) else pick(others)

    def args(self, tool: Json) -> Json:
        names = [*tool.get("targets", ()), *tool.get("hashed", ())]
        more = ("action", "percent", "mute", "id", "text", "page")
        args: Json = {name: self.value(name) for name in names if self.often(0.93)}
        for name in self.random.sample(more, self.random.randint(0, 2)):
            args.setdefault(name, self.value(name))
        if self.often(0.3):
            args["action"] = self.random.choice(("do", "do", "remind", "shut_down", "type"))
        return args

    def listing(self) -> Json:
        pick, tool = (
            self.random.choice,
            self.random.choice(("list_dir", "search_files", "artifact_list")),
        )
        shapes = {
            "list_dir": ("- {}", "- {}/", "- {}  6 bytes", "- {} (link)", "({} more)", "{}"),
            "search_files": (
                "{}:12: {w}",
                "{}-3- {w}",
                "{}: 4",
                "{}",
                "--",
                "\u2026 {}",
                "{}:1:{w}",
            ),
            "artifact_list": ("- artifacts/a/{} (html, 1,2 bytes)", "- {} (code, 3 bytes)", "{}"),
        }
        rows = [
            pick(shapes[tool]).replace("{}", self.path()).replace("{w}", self.few(4))
            for _ in range(self.random.randint(0, 4))
        ]
        return {"listed": tool, "text": "\n".join(["Heading:", *rows])}

    def file(self) -> Json:
        name, inside = self.random.choice(FILES), self.often(0.6)
        folder = self.space if inside else "/home/user/Documents"
        spelled = self.random.choice((name, f"./{name}", f"{folder}/{name}"))
        return {
            "file": spelled,
            "at": f"{folder}/{name}",
            "space": self.space if inside and self.often(0.85) else "",
            "heading": f"File {name}:",
            "text": self.few(8),
        }

    def names(self) -> Json:
        def one() -> list[str]:
            name, inside = self.random.choice(FILES), self.often(0.8)
            if self.often(0.15):
                return ["", "", "or\ufffdder.md"]
            folder = self.space if inside else "/home/user/Documents"
            return [f"{folder}/{name}", folder if inside else "", name]

        entries = [one() for _ in range(self.random.randint(0, 3))]
        return {
            "names": entries,
            "text": "\n".join(e[2] for e in entries) or "x",
            "prose": self.few(6),
        }

    def happened(self, tool: str, args: Json) -> Json:
        pick = self.random.choice
        match self.random.randint(0, 9):
            case 0 | 1 | 2:
                return {"read": pick(ORIGINS), "text": self.few(12)}
            case 3 | 4:
                return self.listing()
            case 5 | 6:
                return self.file()
            case 7:
                return self.names()
            case 8:
                return {"ran": tool, "args": args if self.often(0.5) else self.args({})}
            case _:
                return {"said": self.few(5)}

    def request(self, tool: str, args: Json) -> Json:
        flags = ("foreign", "delegated", "scheduled", "overlap", "private")
        made: Json = {name: True for name in flags if self.often(0.05)}
        made["words"] = self.few(8)
        if self.often(0.1):
            made["noted"] = self.random.choice(("answer", "timed_out", "closed"))
        if self.often(0.15):
            made["keeps"] = self.random.choice((5, 40, 120))
        made["then"] = [self.happened(tool, args) for _ in range(self.random.randint(0, 5))]
        return made

    def differs(self, args: Json) -> Json:
        """Return what this call has besides what the tool always has."""
        but: Json = {}
        if serious := self.random.choice(SERIOUS):
            but["serious"] = serious
        flags = ("contained", "unsteered", "sends_out", "side_effect")
        but |= {flag: True for flag in flags if self.often(0.1)}
        if args and self.often(0.1):
            but["withheld"] = [self.random.choice(list(args))]
        if self.often(0.15):
            allow = ("allow_delegated", "allow_scheduled", "allow_overlap")
            only: Json = {key: self.often(0.5) for key in allow} | {"action": "stop {it}"}
            if self.often(0.7):
                only["allowed_outside"] = self.random.sample(ORIGINS, 4)
            but["owner_only"] = only
        return but

    def settings(self) -> Json:
        pick, settings = self.random.choice, dict[str, Any]()
        if self.often(0.06):
            settings["class"] = "deny"
        if self.often(0.2):
            settings["profile"] = paths.SANDBOX
        if self.often(0.25):
            settings["web_root"] = self.space
        if self.often(0.1):
            settings["actions"] = [
                pick((1, 3, 30)),
                pick((1.0, 45.0, 59.6, 60.0, 90.0, 150.0, 600)),
            ]
            settings["full"] = self.often(0.7)
        return settings

    def case(self) -> Json:
        self.space = self.random.choice((WS, "/workspace"))
        name = self.random.choice(TOLD if self.often(0.6) else list(CALLS["tools"]))
        args = self.args(CALLS["tools"][name])
        request = self.request(name, args)
        rest = {"but": self.differs(args), "settings": self.settings()}
        return {"tool": name, "args": args, "request": request, **rest}


def _decided(gate: CallGate, call: tuple[Any, Json], who: Any) -> Result | ApprovedCall:  # ruff: ignore[any-type] - a stand-in
    serious = gate.weighed(*call, who)
    if isinstance(serious, Result):
        return serious
    asked = ("", serious)
    return gate.decided(call, asked, who, bound=lambda *_: None, unbound=lambda _: None)


NAMES = (
    "shop",
    "old shop",
    "config.json",
    "shop/src",
    "sho",
    "a+b",
    "caf\u00e9",
    "blog",
    "notes.md",
)
SPELLED = (
    "{}",
    "./{}",
    "/workspace/{}",
    "{}/",
    "/{}",
    "../{}",
    "`{}`",
    "{}.",
    "{}/index.html",
    "x{}",
)
SAID = (
    *("Fix", "Only change", "Do not touch", "Build it in", "No commands.", "publish", "in", "and"),
    *(
        "Publish it",
        "'Publish it'",
        '"in shop"',
        "\u201cshop\u201d",
        "it's",
        ".",
        "./",
        "/workspace",
    ),
)
NOTES = (
    *("answer in Hebrew", "Answer in  hebrew.", "use STRASSE", "use stra\u00dfe", "delete note 3"),
    *(
        "replace note 2 with be brief",
        "Please forget instruction #12, please.",
        "remember that x: y",
    ),
    *("\u05de\u05d7\u05e7 \u05d4\u05d5\u05e8\u05d0\u05d4 3", "Remember be brief", "be brief", ""),
    "\u05d4\u05d7\u05dc\u05e3 \u05d0\u05ea \u05d4\u05e2\u05d3\u05e4\u05d4 \u0663: be brief",
)
FLAGS = ("also_artifact", "preference", "continuation", "only_project", "no_commands", "no_changes")


class Chats(Maker):
    """Makes random cases of a web chat, in the form of `contracts/cases/gate_web.json`."""

    def name(self) -> str:
        return self.random.choice(SPELLED).format(self.random.choice(NAMES))

    def words(self, most: int) -> str:
        gaps = (" ", " ", " ", "\n", ", ", "\x1c")
        parts = (self.name() if self.often(0.5) else self.random.choice(SAID) for _ in range(most))
        return "".join(part + self.random.choice(gaps) for part in parts)

    def files(self) -> Json:
        kinds = ("file", "folder", "-> notes.md")
        return {name: self.random.choice(kinds) for name in ("shop", "config.json", "notes.md")}

    def task(self, words: str) -> Json:
        task: Json = {flag: self.random.choice(("yes", "no")) for flag in FLAGS if self.often(0.3)}
        task["words"] = words
        if self.often(0.8):
            task["project"] = self.random.choice(NAMES) if self.often(0.7) else self.name()
            if self.often(0.5):
                task["words"] = f"{words} in {task['project']}"
        for key in ("constraints", "referenced_project"):
            if self.often(0.2):
                task[key] = self.name() if key == "constraints" else task.get("project", "shop")
        if self.often(0.2):
            task["site_only"] = "yes"
        return task

    def left(self) -> Json:
        return {"project": self.random.choice(("", "shop", "blog")), "file": self.often(0.5)}

    def change(self) -> Json:
        pick, words = self.random.choice, self.words(3)
        tools = ("write_file", "run_command", "artifact_create", "create_document", "fly_away")
        labels = ("READ", "CHANGE", "COMMAND", "FILES", "SHELL", "PREFERENCE", "UNFINISHED")
        tool, target = pick((*tools, "workspace_download")), pick(("path", "output"))
        path = pick(
            ("artifacts/note/a.html", "artifacts/a.md", "index.html", self.name(), " shop/a ")
        )
        task = self.task(words)
        case = {"words": task["words"], "scope": pick(labels), "task": task, "tool": tool}
        case["args"] = {target: path} if self.often(0.9) else {"command": "make"}
        extra: Json = {"files": self.files(), "left": self.left()}
        return case | extra | ({"reviews": ["a"]} if self.often(0.2) else {})

    def answer(self) -> Json:
        fields: Json = {"label": self.random.choice(("READ", "CHANGE", "FILES", "SHELL", "OTHER"))}
        fields |= {flag: self.often(0.5) for flag in FLAGS if self.often(0.3)}
        if self.often(0.7):
            fields["project"] = self.name()
        if self.often(0.3):
            fields["site"] = self.random.choice(("none", "public", "build"))
            fields["public_request"] = self.random.choice(("Publish it", "'Publish it'", "", "in"))
            if self.often(0.5):
                fields["site_meant"] = self.random.choice(("unnamed", "named", "new", "it"))
            if self.often(0.5):
                fields["site_words"] = self.random.choice(("", " the shop page ", "it"))
        if self.often(0.05):
            fields[self.random.choice(("more", "project", "no_changes"))] = 3
        args = json.dumps(fields)
        if self.often(0.05):
            args = args[:-1] + self.random.choice(
                (', "label": "READ"}', "", ', "project": "\\ud83d"}')
            )
        call = {"type": "function", "function": {"name": "workspace_intent", "arguments": args}}
        finish = self.random.choice((*["tool_calls"] * 8, "stop", "length"))
        said = {"finish_reason": finish, "content": None, "tool_calls": [call]}
        if self.often(0.05):
            return {self.random.choice(("fails", "cancelled")): True}
        return {"says": said, **({"meanwhile": self.words(1)} if self.often(0.1) else {})}

    def check(self) -> Json:
        history = []
        for _ in range(self.random.randint(0, 3)):
            reply = self.random.choice(("Done.", "Which one?", "Which?\n1. Red\n- Blue", "Hm?*"))
            message: Json = {"role": "assistant", "content": reply}
            if self.often(0.2):
                message[self.random.choice(("stopped", "x"))] = True
            history += [{"role": "user", "content": self.words(2)}, message]
        case = {"words": self.words(3), "history": history, "files": self.files()}
        if history and self.often(0.5):
            last = history[-2]["content"]
            case["left"] = {**self.left(), "words": last, "goal": history[0]["content"]}
        then = ["ask", {"added": self.words(1)}, "ask"] if self.often(0.2) else ["ask"]
        return case | {"then": then, "model": [self.answer() for _ in range(14)]}

    def instruction(self) -> Json:
        pick = self.random.choice
        args: Json = {"note": pick(NOTES)} if self.often(0.8) else {}
        if self.often(0.4):
            args["remove"] = pick((0, 2, 3, 12))
        if self.often(0.2):
            args["drops"] = ["a"] * self.random.randint(0, 2)
        said = str(args.get("note") or "") if self.often(0.4) else pick(NOTES)
        words = pick(("", "", "Please ", "note: ")) + said + pick(("", "", ".", "!"))
        case = {"words": words, "args": args, "scope": pick(("PREFERENCE", "PREFERENCE", "READ"))}
        if self.often(0.2):
            case["request"] = {"then": [{"read": pick(ORIGINS), "text": "hello"}]}
        return case


def holds_to_names(case: Json, root: Path, theirs: Json) -> bool:
    """Whether Rust holds a limit that names no folder to what the user named, as only it does."""
    again = root / "again"
    again.mkdir()
    task = checked_words(case, again)
    limits = task.task.get("only_project") == "yes" and not task.project()
    return limits and (theirs.get("reason") == "target" or theirs.get("read_only") is True)


def chats(program: str, calls: int, seed: int) -> tuple[Counter[str], list[str]]:
    """Return how often each kind was answered so, and the cases the two answered otherwise."""
    maker, found, differ = Chats(seed), Counter[str](), list[str]()
    kinds = {
        "changes": (maker.change, allowed),
        "checks": (maker.check, checked),
        "instructions": (maker.instruction, instructed),
    }
    cases = [(kind, kinds[kind][0]()) for _ in range(calls // 3) for kind in kinds]
    text = "".join(json.dumps(case) + "\n" for case in cases)
    done = subprocess.run([program], input=text, capture_output=True, text=True, check=True)
    with tempfile.TemporaryDirectory() as folder:
        for number, ((kind, case), line) in enumerate(
            zip(cases, done.stdout.splitlines(), strict=True)
        ):
            root = Path(folder, str(number))
            root.mkdir()
            ours, theirs = kinds[kind][1](case, root), json.loads(line)
            stricter = kind == "changes" and ours != theirs and holds_to_names(case, root, theirs)
            shutil.rmtree(root)
            told = (
                ours.get("reason") or ours.get("runs") or ours.get("found", [{}])[-1].get("label")
            )
            found[f"{kind}: {told or ours.get('text', 'runs')}"[:60]] += 1
            if stricter:
                found["changes: held to what the user named"] += 1
            elif ours != theirs:
                differ.append(f"{kind} {json.dumps(case)}\n  Python {ours}\n  Rust   {theirs}")
    return found, differ


def _gate(case: Json, decides: RustGate | None = None) -> CallGate:
    settings = case["settings"]
    classes = {case["tool"]: settings["class"]} if "class" in settings else {}
    limit, window_s = settings.get("actions", (30, 60.0))
    rate = ActionRate(None, limit=limit, window_s=window_s)
    for _ in range(limit if settings.get("full") else 0):
        rate.take()
    root = settings.get("web_root", "")
    return CallGate(AuditLog(None), classes, rate, root, decides=decides)


def _refusal(found: Result | ApprovedCall) -> Json | None:
    if isinstance(found, ApprovedCall):
        return None
    said = {key: getattr(found, key) for key in ("spoken", "category", "source")}
    return {"text": found.text, **{key: value for key, value in said.items() if value}}


def python(case: Json) -> tuple[Json, Json]:
    """Return what Rust is asked about a case, and what Python decides."""
    tool = {**CALLS["tools"][case["tool"]], **case["but"]}
    op, gate, request = operation(case["tool"], tool), _gate(case), told_request(case["request"])
    private = case["request"].get("private", False)
    who = SimpleNamespace(foreign=request.foreign, private=private, request=request)
    only, serious = tool.get("owner_only"), tool.get("serious", "")
    only = None if only is None else {"allowed_outside": None, **only}
    paths.select_profile(case["settings"].get("profile", paths.LIVE))
    try:
        with handling(request):
            wire = gatewire.asked(gate, op, case["args"], who, serious=serious, owner_only=only)
            told = json.dumps(wire)  # before the call is noted in the request
            found = _decided(gate, (op, case["args"]), who)
    finally:
        paths.select_profile(paths.LIVE)
    lines = [{k: v for k, v in line.items() if k not in {"ts", "op"}} for line in gate.audit.events]
    return json.loads(told), {"refusal": _refusal(found), "lines": lines}


def _made(case: Json, decides: RustGate | None) -> Json:
    """Return all that comes of a call, with Python's gate or with the one that `decides`."""
    tool = {**CALLS["tools"][case["tool"]], **case["but"]}
    op, gate = operation(case["tool"], tool), _gate(case, decides)
    request = told_request(case["request"])
    private = case["request"].get("private", False)
    who = SimpleNamespace(foreign=request.foreign, private=private, request=request)
    paths.select_profile(case["settings"].get("profile", paths.LIVE))
    try:
        with handling(request):
            found = _decided(gate, (op, case["args"]), who)
    finally:
        paths.select_profile(paths.LIVE)
    lines = [json.dumps({**line, "ts": ""}) for line in gate.audit.events]
    ready = (found.args, found.digest) if isinstance(found, ApprovedCall) else found
    return {"found": ready, "lines": lines, "before": request.before}


def decides(program: str, calls: int, seed: int) -> tuple[Counter[str], list[str]]:
    """Return how often each reason came up, and the calls that went otherwise with Rust's gate."""
    maker, reasons, differ = Maker(seed), Counter[str](), list[str]()
    gate = RustGate(Path(program))
    try:
        for _ in range(calls):
            case = maker.case()
            ours, theirs = _made(case, None), _made(case, gate)
            last = json.loads(ours["lines"][-1])
            runs = isinstance(ours["found"], tuple)
            reasons["runs" if runs else last.get("reason", last["event"])] += 1
            if ours != theirs:
                differ.append(f"{json.dumps(case)}\n  Python {ours}\n  Rust   {theirs}")
    finally:
        gate.close()
    return reasons, differ


def same(case: Json, ours: Json, theirs: Json) -> bool:
    """Whether both decided, said and logged the same."""
    lines = theirs["lines"]
    if TYPING.get(case["tool"], "") in case["args"]:  # each process hides typed words its own way
        for line in (*lines, *ours["lines"]):
            line.pop("action", None)
    return ours["refusal"] == theirs["refusal"] and ours["lines"] == lines


def compare(program: str, calls: int, seed: int) -> tuple[Counter[str], list[str]]:
    """Return how often each reason came up, and the calls of which the two said otherwise."""
    maker, reasons, differ = Maker(seed), Counter[str](), list[str]()
    with subprocess.Popen(
        [program], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8"
    ) as rust:
        into, out = cast("IO[str]", rust.stdin), cast("IO[str]", rust.stdout)
        while calls > 0:
            batch = [maker.case() for _ in range(min(calls, 200))]
            calls -= len(batch)
            made = [python(case) for case in batch]
            with ThreadPoolExecutor(1) as writer:
                text = "".join(json.dumps(wire) + "\n" for wire, _ in made) + "\n"
                sent = writer.submit(lambda text=text: (into.write(text), into.flush()))
                answers = [json.loads(out.readline()) for _ in batch]
                sent.result()
            for case, (_, ours), theirs in zip(batch, made, answers, strict=True):
                last = ours["lines"][-1]
                reasons[
                    "runs" if ours["refusal"] is None else last.get("reason", last["event"])
                ] += 1
                if not same(case, ours, theirs):
                    differ.append(f"{json.dumps(case)}\n  Python {ours}\n  Rust   {theirs}")
    return reasons, differ


def main() -> int:
    """Compare, say what was met, and fail when anything differed."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("program")
    parser.add_argument("--calls", type=int, default=60_000)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--plant", action="store_true")
    parser.add_argument("--chats", action="store_true", help="what the words allow in a web chat")
    parser.add_argument("--decides", action="store_true", help="with Rust deciding in Python")
    given = parser.parse_args()
    if given.plant:
        setattr(callgate, "word_from", lambda *_: "")  # ruff: ignore[setattr-with-constant] - nothing of a request for later came from a page
    logging.disable()
    began = time.monotonic()
    ask = decides if given.decides else chats if given.chats else compare
    reasons, differ = ask(given.program, given.calls, given.seed)
    print(f"{given.calls} calls in {time.monotonic() - began:.0f} s; {len(differ)} differ")
    for reason, count in reasons.most_common():
        print(f"{count:7} {reason}")
    print("\n".join(differ[:5]))
    return bool(differ)


if __name__ == "__main__":
    sys.exit(main())
