"""Each named workflow starts from a clean fixture on each side of the comparison."""

import os
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

COMMANDS = (
    "login",
    "logout",
    "server",
    "usage",
    "status",
    "spotify",
    "listen",
    "wake",
    "trust",
    "model",
    "tools",
    "acp",
    "memory",
    "archive",
    "forget",
    "doctor",
    "update",
    "uninstall",
    "help",
)

CONFIG = "config/jarvis/config.toml"
TRUST = "state/jarvis/trusted-folders.json"
VAD = "cache/jarvis/vad/silero_vad.onnx"
HISTORY = {
    "state/jarvis/audit.jsonl": '{"event":"fixture"}\n',
    "state/jarvis/chat-conversation.json": "[]\n",
    "state/jarvis/tui-history": "first\nsecond\n",
    "state/jarvis/sessions/b.json": '{"title":"B"}\n',
    "state/jarvis/sessions/a.json": '{"title":"A"}\n',
    "state/jarvis/sessions/excluded.txt": "excluded\n",
    "state/jarvis/keep.txt": "keep\n",
    VAD: "placeholder\n",
    TRUST: '{"folders":["/fixture/work"]}\n',
}
SEEDS = {
    "empty": {},
    "history": HISTORY,
    "config": {CONFIG: '# preserve this comment\n[client]\neffort = "low"\n'},
    "invalid": {CONFIG: "[client\n"},
    "denied": {CONFIG: '[boundaries.classes]\nreddit_read = "deny"\nrun_command = "deny"\n'},
    "trusted": {
        TRUST: '{"folders":["/fixture/work","relative",false,"/fixture/other","/fixture/work"]}\n',
    },
    "damaged": {TRUST: "{", "state/jarvis/tester-auth.json": "{}\n"},
    "unwritable": {"work/file": "regular file\n"},
}


@dataclass(frozen=True)
class Step:
    """One invocation. Arguments are separate strings even when they contain spaces."""

    argv: tuple[str, ...]
    code: int = 0
    stdin: bytes = b""
    agent_env: str = ""

    @property
    def agent(self) -> bool:
        """Whether a JSON envelope is required for this invocation."""
        return "--agent" in self.argv or bool(self.agent_env)


@dataclass(frozen=True)
class Workflow:
    """A sequence sharing one disposable home, project, and XDG tree."""

    steps: tuple[Step, ...]
    seed: str = "empty"

    def prepare(self, root: Path) -> None:
        """Build deterministic test data without loading the application."""
        for name in ("home", "work", "other", "config", "data", "state", "cache", "run", "tmp"):
            (root / name).mkdir(mode=0o700)
        for key, content in SEEDS[self.seed].items():
            path = root / key
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
            path.chmod(0o600)
            os.utime(path, (946684800, 946684800))


def _both(*args: str, code: int = 0) -> tuple[Step, Step]:
    return Step(args, code), Step(("--agent", *args), code)


CASES = {
    "help": Workflow(
        (
            *_both("--help"),
            Step(("-h",)),
            Step(("help",)),
            *(Step((cmd, "--help")) for cmd in COMMANDS),
        )
    ),
    "version": Workflow(_both("--version")),
    "migration": Workflow((Step(("chat",), 2), Step(("ask",), 2))),
    "syntax": Workflow(
        (
            *_both("unknown-command", code=2),
            Step(("--agent", "--unknown"), 2),
            Step(("--effort", "impossible", "status"), 2),
            Step(("archive", "--agent"), 2),
            Step(("spotify", "unknown", "--agent"), 2),
            Step(("wake", "unknown"), 2),
            Step(("--agent", "memory", "unknown"), 2),
        )
    ),
    "options": Workflow(
        (
            Step(("--resume", "abc", "-c", "status"), 2),
            Step(("-r", "--continue", "status", "--agent"), 2),
            Step(("--no-voice", "--listen", "status"), 2),
            Step(("--yolofr", "status"), 2),
            Step(("--yolofr", "--yolo", "-p", "hello"), 2),
            Step(("--yolofr", "--read-only", "-p", "hello"), 2),
            Step(("-p", "hello", "status", "--agent"), 2),
            Step(("--folder", "missing", "status", "--agent"), 2),
            Step(("--folder", "file", "status"), 2),
        ),
        "unwritable",
    ),
    "interactive-refusals": Workflow(
        (
            Step(("--agent",), 2),
            Step(("login", "--server", "https://example.invalid", "--if-needed", "--agent"), 2),
            Step(("--agent", "listen", "--no-speak"), 2),
            Step(("--agent", "acp", "--coding", "--effort", "low", "--read-only"), 2),
            Step(("--agent", "acp", "--yolo"), 2),
        )
    ),
    "environment": Workflow(
        tuple(Step(("server",), agent_env=value) for value in ("1", "Yes", " ON ", "true"))
    ),
    "server": Workflow(
        (
            *_both("server"),
            Step(("server", "https://EXAMPLE.invalid/base///", "--agent")),
            Step(("server",)),
            Step(("status", "--json")),
            Step(("server", "--reset", "--agent")),
            Step(("server", "--agent")),
            Step(("server", "http://localhost:8000/")),
            Step(("server", "--reset")),
        ),
        "config",
    ),
    "bad-server": Workflow(
        (
            Step(("server", "https://example.invalid")),
            *_both("server", "http://example.invalid", code=2),
            Step(("server", "https://example.invalid?query", "--agent"), 2),
            Step(("server", "https://example.invalid#fragment"), 2),
            Step(("server", "https://example.invalid", "--reset"), 2),
            Step(("server", "--agent")),
        )
    ),
    "status": Workflow(
        (*_both("status"), Step(("status", "--json")), Step(("status", "--agent", "--json")))
    ),
    "cached": Workflow((Step(("status", "--json")), Step(("doctor", "--agent"), 1)), "history"),
    "invalid-config": Workflow(
        (*_both("status", code=1), Step(("server", "--agent"), 1)), "invalid"
    ),
    "signed-out": Workflow(
        (
            *_both("usage", code=1),
            *_both("model", code=1),
            *_both("doctor", code=1),
            *_both("logout"),
        )
    ),
    "spotify": Workflow(
        (
            *_both("spotify", code=1),
            *(Step(("spotify", action, "--agent"), 1) for action in ("status", "login", "logout")),
        )
    ),
    "wake": Workflow(
        (
            *_both("wake", code=1),
            Step(("wake", "status", "--agent"), 1),
            Step(("--agent", "wake", "test"), 1),
        )
    ),
    "trust": Workflow(
        (
            *_both("trust"),
            Step(("trust", "--remove", "../other", "--agent")),
            Step(("trust", "--remove", "../other"), 1),
            Step(("trust", "--remove", ".")),
            Step(("trust", "--agent")),
        ),
        "trusted",
    ),
    "damaged": Workflow((Step(("status", "--agent")), Step(("trust", "--agent"))), "damaged"),
    "print": Workflow(
        (
            *_both("-p", code=2),
            Step(("--print", "hello"), 2),
            Step((), 2, b"hello\n"),
            Step(("--agent", "-p"), 2, b"piped\n"),
        )
    ),
    "trusted-print": Workflow(
        (
            Step(("--folder", ".", "--no-voice", "-p", "chat"), 2, b"piped\n"),
            Step(("--read-only", "--effort", "none", "--print", "ask", "--agent"), 2),
            Step(("--effort", "medium", "--agent", "-p"), 2, b"piped\n"),
        ),
        "trusted",
    ),
    "skip-trust": Workflow(
        (
            Step(("--effort", "high", "--yolo", "-p", "hello"), 2),
            Step(("--yolofr", "--agent", "-p", "hello"), 2),
            Step(("trust", "--agent")),
        )
    ),
    "tools": Workflow((*_both("tools"), *_both("--read-only", "tools"))),
    "denied": Workflow((Step(("--folder", ".", "tools", "--agent")),), "denied"),
    "memory": Workflow(
        (
            *_both("memory"),
            Step(("memory", "list", "--all", "--agent")),
            Step(("memory", "--unused", "30")),
            Step(("memory", "search", "two", "words", "--agent")),
            Step(("memory", "forget", "3", "4", "--yes", "--agent"), 1),
            Step(("memory", "correct", "7", "new text", "--topics", "blue, green"), 1),
        )
    ),
    "bad-memory": Workflow(
        (
            *_both("memory", "--unused", "0", code=2),
            Step(("memory", "list", "word"), 2),
            Step(("memory", "forget", "bad", "--agent"), 2),
            Step(("memory", "correct", "1"), 2),
            Step(("memory", "--topics", "topic", "--agent"), 2),
        )
    ),
    "archive": Workflow(
        (
            Step(("archive", "exports/test data.zip", "--agent")),
            Step(("archive", "exports/test data.zip"), 1),
            Step(("archive", "human.zip")),
        ),
        "history",
    ),
    "bad-archive": Workflow(_both("archive", "file/blocked.zip", code=1), "unwritable"),
    "forget": Workflow(
        (
            *_both("forget", code=2),
            Step(("forget", "--everything", "--agent")),
            Step(("archive", "empty.zip", "--agent")),
            Step(("forget", "--everything")),
        ),
        "history",
    ),
    "uninstall": Workflow(
        (
            *_both("uninstall"),
            *_both("uninstall", "--purge-state", code=2),
        ),
        "history",
    ),
}
