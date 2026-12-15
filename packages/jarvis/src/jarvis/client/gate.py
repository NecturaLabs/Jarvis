"""Safety gates and local tools for tester CLI mode (ADR 0061, amending ADR 0041 for testers).

Before Jarvis touches a folder on a tester's computer, the tester must trust it (stored in
`trusted-folders.json`). Before every shell command runs, the tester is prompted (`y` once, `a`
for the rest of the session, `n` refuse) unless `--yolo` was passed (which prints a visible
warning and records every command in the local audit log). Every local file write prints its
path and byte size. Commands stop after 180 seconds by default unless `[coding.shell]` overrides.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import math
import os
import re
import runpy
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from dataclasses import dataclass, field, replace
from functools import partial
from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, Final, TextIO
from urllib.parse import urlsplit

# The preview worker runs without the Jarvis package.
if __name__ != "__main__":
    from PIL import Image, ImageGrab

    from jarvis import __version__, installation, paths
    from jarvis.client import build_info, checks, project, trust
    from jarvis.client.creds import lease
    from jarvis.client.instructions import reserved
    from jarvis.client.recovery import Journal
    from jarvis.files import write_atomic_bytes
    from jarvis.launch import Installation, smoke_command, valid_receipt
    from jarvis.operations import (
        CITATION_CHARS,
        FileReference,
        Operation,
        Result,
        current_request,
        cut_inert,
        inert,
        inert_chars,
    )
    from jarvis.pictures import MAX_PIXELS
    from jarvis.policy import Origin

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from threading import Event

    from jarvis.audit import AuditLog
    from jarvis.client.client import CliUpdate

DEFAULT_TIMEOUT_S: Final = 180
MAX_OUTPUT_CHARS: Final = 32_000
MAX_READ_BYTES: Final = 256 * 1024
MAX_SCAN_BYTES: Final = 16 * 1024 * 1024
MAX_SEARCH_HITS: Final = 100
_ONE_KB: Final = 1_000
_ONE_MB: Final = 1_000_000
_SKIP_DIRS: Final = frozenset({".git", ".venv", "node_modules", "__pycache__"})
YOLO_WARNING: Final = (
    "WARNING: --yolo is active. Folder trust and shell command confirmations are skipped; "
    "every command is recorded in your local audit log."
)


def terminal_text(value: str) -> str:
    """Keep control characters visible in approval prompts and file names."""
    return value if value.isprintable() else repr(value)


def format_size(size: int) -> str:
    """Format a byte count concisely for written-file notices."""
    if size >= _ONE_MB:
        return f"{size / _ONE_MB:.2f} MB"
    if size >= _ONE_KB:
        return f"{size / _ONE_KB:.1f} KB"
    return f"{size} bytes"


def report_written_file(path: Path | str, size: int, *, stream: TextIO | None = None) -> None:
    """Print the path and size of every file written by tester mode."""
    out = sys.stderr if stream is None else stream
    print(f"[wrote] {terminal_text(str(path))} ({format_size(size)})", file=out)


@dataclass(frozen=True, slots=True)
class TrustPrompt:
    """Interactive prompt settings for folder trust checks."""

    prompt: Callable[[str], str] = input
    stream: TextIO | None = None
    audit: AuditLog | None = None
    state_dir: Path | None = None
    yolofr: bool = False


def ensure_folder_trusted(
    folder: Path,
    *,
    yolo: bool = False,
    io: TrustPrompt | None = None,
) -> bool:
    """Verify `folder` is trusted (or prompt to trust it); return False when refused."""
    cfg = io or TrustPrompt()
    out = sys.stderr if cfg.stream is None else cfg.stream
    resolved = folder.expanduser().resolve()
    if yolo or cfg.yolofr:
        print(YOLO_WARNING.replace("--yolo", "--yolofr") if cfg.yolofr else YOLO_WARNING, file=out)
        if cfg.audit is not None:
            cfg.audit.record("tester_yolo_session", folder=trust.display_folder(str(resolved)))
        return True
    if trust.is_trusted(resolved, state_dir=cfg.state_dir):
        return True
    try:
        label = terminal_text(str(resolved))
        answer = cfg.prompt(f"Trust folder {label}? Jarvis may read and edit files here [y/N]: ")
    except EOFError, KeyboardInterrupt:
        return False
    if answer.strip().lower() not in {"y", "yes"}:
        print("Folder not trusted; exiting.", file=out)
        if cfg.audit is not None:
            cfg.audit.record("tester_folder_refused", folder=trust.display_folder(str(resolved)))
        return False
    trust.trust(resolved, state_dir=cfg.state_dir)
    if cfg.audit is not None:
        cfg.audit.record("tester_folder_trusted", folder=trust.display_folder(str(resolved)))
    return True


@dataclass(slots=True)
class CommandGate:
    """Interactive per-command approval (`y` / `a` / `n`) or `--yolo` auto-approve."""

    yolo: bool = False
    allow_all: bool = False
    pc_wide: bool = False
    auto_edit: bool = False
    yolofr: bool = False
    confirm_path: Callable[[str], str] | None = None
    directories: set[Path] = field(default_factory=set)
    allowed: Callable[[], bool] = field(default=lambda: True)
    review_edit: Callable[[str], bool] | None = None
    editor_edit: Callable[[dict[str, Any], str | None, str], bool] | None = None
    editor_action: Callable[[str, dict[str, Any], str], bool] | None = None
    journal: Journal = field(init=False)
    document_tools: tuple[str, ...] = ()
    budget: int = 20000
    confirm_command: Callable[[str], str] | None = None
    confirm_edit: Callable[[str], bool] | None = None
    prompt: Callable[[str], str] = input
    stream: TextIO | None = None
    audit: AuditLog | None = None
    on_output: Callable[[str], None] | None = None
    on_phase: Callable[[str], None] = lambda _: None

    def _record(self, event: str, command: str, **extra: object) -> None:
        if self.audit is not None:
            self.audit.record(event, command=command, **extra)

    def _choose(self, shown: str) -> str:
        if self.confirm_command:
            return self.confirm_command(shown)
        out = sys.stderr if self.stream is None else self.stream
        print(f"\nRun command: {shown}", file=out)
        return self.prompt("Allow? [y]es once / [a]ll this session / [n]o: ")

    def approve(self, command: str, *, private: bool = False) -> bool:
        """Ask the tester whether `command` may run (or auto-approve under `allow_all`/`yolo`)."""
        logged = "document change" if private else command
        if self.yolo:
            self._record("tester_yolo_command", logged)
            return True
        if self.allow_all:
            self._record("tester_command_allowed", logged, mode="session")
            return True
        shown = terminal_text(command)
        try:
            choice = self._choose(shown).strip().lower()
        except EOFError, KeyboardInterrupt:
            choice = "n"
        if choice in {"a", "all"}:
            self.allow_all = True
            self._record("tester_command_allowed", logged, mode="session")
            return True
        if choice in {"y", "yes"}:
            self._record("tester_command_allowed", logged, mode="once")
            return True
        self._record("tester_command_refused", logged)
        return False


def _protected(path: Path) -> bool:
    return any(path.is_relative_to(folder.resolve()) for folder in paths.protected_dirs())


def project_path(root: Path, rel: str) -> Path:
    """Resolve `rel` strictly inside `root`, refusing symlinks and parent traversal.

    Raises:
        ValueError: `rel` escapes `root`, is absolute, or traverses a symlink.
    """
    cleaned = rel.strip()
    if not cleaned or "\x00" in cleaned:
        msg = "Provide a relative file path inside the trusted folder."
        raise ValueError(msg)
    candidate = Path(cleaned)
    if reserved(candidate):
        raise ValueError("Agent configuration is outside the project tools.")
    if candidate.anchor or ".." in candidate.parts:
        raise ValueError("Paths must stay inside the trusted folder.")
    base = root.resolve()
    current = base
    for part in candidate.parts:
        current /= part
        if current.is_symlink() or current.is_junction():
            raise ValueError("Symlinks inside the trusted folder are not followed.")
    resolved = current.resolve()
    if _protected(resolved) or not resolved.is_relative_to(base):
        raise ValueError("Paths must stay inside the trusted folder.")
    return resolved


_GITHUB_HOST = "github.com"
_GITHUB_ORIGINS = (
    f"https://{_GITHUB_HOST}/",
    f"git@{_GITHUB_HOST}:",
    f"ssh://git@{_GITHUB_HOST}/",
)
_REPOSITORY = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}/[a-zA-Z0-9_.-]{1,100}")
_TEST_DECLARATIONS = (
    r"^[[:space:]]*((async )?def test_|(it|test)(\.[a-z]+)?[[:space:]]*\(|"
    r"func Test[A-Z_]|#\[(tokio::)?test\])"
)


def _status_output(folder: Path, stop: Event | None, program: str, *args: str) -> str | None:
    """Only fixed, noninteractive status probes. Never run a project-local executable."""
    if stop is not None and stop.is_set():
        return None
    binary = shutil.which(program)
    if (
        not binary
        or not Path(binary).is_absolute()
        or Path(binary).resolve().is_relative_to(folder)
    ):
        return None
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_TERMINAL_PROMPT="0",
        GIT_OPTIONAL_LOCKS="0",
        GIT_NO_LAZY_FETCH="1",
        GH_PROMPT_DISABLED="1",
        GH_NO_UPDATE_NOTIFIER="1",
        GH_HOST=_GITHUB_HOST,
    )
    try:
        with subprocess.Popen(
            [binary, *args],
            cwd=folder,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        ) as child:
            return _read_probe(child, stop)
    except OSError:
        return None


def _read_probe(child: subprocess.Popen[bytes], stop: Event | None) -> str | None:
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline and not (stop and stop.is_set()):
        try:
            data, _ = child.communicate(timeout=0.1)
        except subprocess.TimeoutExpired:
            continue
        return data.decode("utf-8", errors="replace").strip() if child.returncode == 0 else None
    child.kill()
    return None


def project_checks(
    folder: Path, state_dir: Path | None, stop: Event | None = None
) -> tuple[str, str | None] | None:
    """Get Actions run states for this trusted checkout's HEAD, never another branch's result."""
    if not (folder / ".git").exists() or not trust.is_trusted(folder, state_dir):
        return None
    origin = _status_output(
        folder, stop, "git", "config", "--local", "--no-includes", "--get", "remote.origin.url"
    )
    if not origin:
        return None
    prefix = next((p for p in _GITHUB_ORIGINS if origin.startswith(p)), None)
    if not prefix:
        return None
    repo = origin.removeprefix(prefix).removesuffix("/").removesuffix(".git")
    if not _REPOSITORY.fullmatch(repo) or repo.split("/")[1] in {".", ".."}:
        return None
    sha = _status_output(folder, stop, "git", "rev-parse", "--verify", "HEAD")
    if not sha or not re.fullmatch(r"[0-9a-f]{40}", sha):
        return None
    runs = _status_output(
        folder,
        stop,
        "gh",
        "run",
        "list",
        "--repo",
        f"{_GITHUB_HOST}/{repo}",
        "--commit",
        sha,
        "--limit",
        "100",
        "--json",
        "status,conclusion",
    )
    return sha, runs


def count_test_declarations(
    folder: Path, state_dir: Path | None, stop: Event | None = None
) -> int | None:
    """Estimate indexed test definitions without importing a project or running a test."""
    if not (folder / ".git").exists() or not trust.is_trusted(folder, state_dir):
        return None
    counts = _status_output(
        folder,
        stop,
        "git",
        "-c",
        "core.fsmonitor=false",
        "grep",
        "--cached",
        "--threads=1",
        "-h",
        "-c",
        "-I",
        "-E",
        _TEST_DECLARATIONS,
        "--",
        "*test*.py",
        "*.test.*",
        "*.spec.*",
        "*_test.go",
        "*.rs",
    )
    return sum(int(n) for n in counts.splitlines() if n.isdecimal()) if counts else None


MAX_STREAM = 16000


def _drain(stream: BinaryIO | None, output: bytearray, tail: bytearray, done: Event) -> None:
    if stream is None:
        return
    os.set_blocking(stream.fileno(), False)
    while not done.is_set():
        try:
            chunk = os.read(stream.fileno(), 8192)
        except BlockingIOError:
            done.wait(0.01)
            continue
        if not chunk:
            break
        output.extend(chunk[: max(0, MAX_STREAM + 1 - len(output))])
        tail.extend(chunk)
        del tail[:-4096]


def _collect_command(
    proc: subprocess.Popen[bytes],
    timeout: float,
    cancelled: Callable[[], bool],
    on_output: Callable[[str], None] | None,
) -> Result:
    """Drain both pipes in parallel. Never infer an exit from the text printed by the child."""
    start = time.monotonic()
    outputs = [bytearray(), bytearray()]
    tails = [bytearray(), bytearray()]
    done = threading.Event()
    readers = [
        threading.Thread(
            target=_drain, args=(stream, out, tail, done), daemon=True, name="jarvis-command-output"
        )
        for stream, out, tail in zip((proc.stdout, proc.stderr), outputs, tails, strict=True)
    ]
    for thread in readers:
        thread.start()
    while any(thread.is_alive() for thread in readers) or proc.poll() is None:
        stop = cancelled()
        if stop or time.monotonic() - start >= timeout:
            if os.name == "posix":
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
            elif proc.poll() is None:
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    subprocess.run(
                        checks.stop_tree_args(proc.pid), capture_output=True, timeout=3, check=False
                    )
                if proc.poll() is None:
                    proc.kill()
            done.set()
            for thread in readers:
                thread.join()
            return checks.interrupted(time.monotonic() - start, cancelled=stop)
        time.sleep(0.015)
    if on_output:
        on_output(b"\n".join(t for t in tails if t)[-4096:].decode("utf-8", "replace"))
    truncated = any(len(out) > MAX_STREAM for out in outputs)
    body = "\n".join(out[:MAX_STREAM].decode("utf-8", "replace") for out in outputs if out)
    return Result(
        f"exit {proc.returncode}\n{body}".rstrip(),
        ok=proc.returncode == 0,
        dispatched=True,
        origin=Origin.SHELL,
        truncated=truncated,
        exit_code=proc.returncode,
        elapsed=time.monotonic() - start,
        note="Output truncated." if truncated else "",
    )


def _run_command(  # ruff: ignore[too-many-parameters] - per-call execution and cancellation settings
    command: str,
    cwd: Path,
    *,
    timeout_s: float,
    on_output: Callable[[str], None] | None,
    cancelled: Callable[[], bool],
    check: bool = False,
    env: dict[str, str] | None = None,
) -> Result:
    """Execute on the local machine. The working directory does not sandbox the process."""
    if not command.strip() or cancelled():
        return Result("Empty or cancelled command.", ok=False, category="cancelled")
    try:
        argv, executable = checks.invocation(command, check=check)
        with subprocess.Popen(
            argv,
            executable=executable,
            env=env,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        ) as proc:
            result = _collect_command(proc, timeout_s, cancelled, on_output)
    except FileNotFoundError:
        return checks.launch_failed()
    except (OSError, ValueError) as exc:
        return Result(
            f"Could not run command: {exc}", ok=False, category="blocked", origin=Origin.SHELL
        )
    return result


def run_local_command(
    command: str,
    cwd: Path,
    *,
    timeout_s: int = DEFAULT_TIMEOUT_S,
    on_output: Callable[[str], None] | None = None,
    cancelled: Callable[[], bool] = lambda: False,
) -> Result:
    """Run one shell command in `cwd` across Linux, macOS, and Windows with a hard timeout."""
    return _run_command(command, cwd, timeout_s=timeout_s, on_output=on_output, cancelled=cancelled)


def shell_operation(
    root: Path,
    gate: CommandGate,
    *,
    timeout_s: int = DEFAULT_TIMEOUT_S,
) -> Operation:
    """Return the tester-mode `run_command` operation guarded by `gate`."""
    if not hasattr(gate, "journal"):
        gate.journal = Journal(root)

    def _run(args: dict[str, Any]) -> Result:
        run: Callable[..., Result] = _run_command
        if gate.editor_action:
            env = {
                key: value
                for key, value in os.environ.items()
                if not key.startswith("T3_ACP_MCP_") and key != "T3CODE_THREAD_ID"
            }
            run = partial(_run_command, env=env)
        return checks.execute(root, gate, timeout_s, args, run)

    return Operation(
        name="run_command",
        description=(
            "Run on the local machine, outside a sandbox. Use check for direct executables "
            "or an && sequence. Stop on failure. Shell pipelines do not verify individual exits."
        ),
        parameters={
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["shell", "check"]},
                "command": {"type": "string", "minLength": 1, "maxLength": 4000},
            },
            "required": ["command"],
            "additionalProperties": False,
        },
        run=_run,
        hashed=frozenset({"command"}),
        side_effect=True,
        audit_text=False,
        contained=False,
    )


_OFFSET = {"type": "integer", "minimum": 0, "maximum": MAX_SCAN_BYTES}
_REVISION = {"type": "string", "pattern": "[a-f0-9]{64}"}
_PAGE = {"offset": _OFFSET, "revision": _REVISION}
_RESERVE = 190


def _read_folder_file(root: Path, args: dict[str, Any], budget: int) -> Result:
    rel = Path(args["path"])
    target = root / rel
    with project.parent(root, rel) as fd:
        image = project.image(target, fd)
    if args.get("revision", image.revision) != image.revision:
        raise ValueError(project.STALE)
    text = image.data.decode()
    if "offset" in args and "from_line" in args:
        raise ValueError("Use offset or from_line, not both.")
    start = int(args.get("offset", 0))
    for _ in range(int(args.get("from_line", 1)) - 1):
        start = text.find("\n", start) + 1
        if start == 0:
            raise ValueError("No lines at this position.")
    if start > len(text) or (start and start == len(text)):
        raise ValueError("No text at this position.")
    page = cut_inert(text[start : start + budget], budget - _RESERVE - CITATION_CHARS)
    if "lines" in args:
        page = "".join(page.splitlines(keepends=True)[: int(args["lines"])])
    line = text.count("\n", 0, start) + 1
    end = start + len(page)
    more = end < len(text)
    note = f"Local revision {image.revision} for read_file only. " + (
        f"Truncated. Continue with offset={end} and this revision." if more else "Complete."
    )
    request = current_request()

    def delivered(body: str) -> None:
        if not request or not body.startswith(f'<data origin="file">{inert(page)}</data>'):
            return
        key = rel.as_posix()
        previous = request.inspections.get(key)
        if start and (not previous or previous[:2] != (image.revision, len(text[:start].encode()))):
            return
        request.inspections[key] = (image.revision, len(text[:end].encode()), request.message)

    # Only the exact bytes we created in this request can refer to their own path.
    # The same text stays external for every other file.
    return Result(
        page,
        origin=Origin.FILE,
        note=note,
        delivered=delivered,
        reference=f"{rel.as_posix()} · line {line} · revision {image.revision[:12]}",
        truncated=more,
        entries=_self_reference(rel, image),
    )


def _self_reference(rel: Path, image: project.Image) -> tuple[FileReference, ...]:
    request = current_request()
    key = rel.as_posix()
    if request and request.created_files.get(key) == hashlib.sha256(image.data).hexdigest():
        return (FileReference(key, image.revision, "read_file"),)
    return ()


type Row = tuple[str, FileReference, str]


def _rows(rows: Iterator[Row], args: dict[str, Any], budget: int, limit: int) -> Result:
    offset = int(args.get("offset", 0))
    selected: list[Row] = []
    digest = hashlib.sha256()
    used = 0
    more = False
    for index, row in enumerate(rows):
        digest.update(repr(row).encode())
        if index < offset:
            continue
        size = inert_chars(row[0]) + 1
        if len(selected) >= limit or used + size > budget - _RESERVE:
            more = True
            continue
        if not more:
            selected.append(row)
            used += size
    rev = digest.hexdigest()
    if args.get("revision", rev) != rev:
        raise ValueError("Results changed. Restart from offset zero.")
    if more and not selected:
        raise ValueError("Entry exceeds the available result budget.")
    note = f"Local revision {rev}. " + (
        f"Truncated. Continue with offset={offset + len(selected)} and this revision."
        if more
        else "Complete."
    )
    return Result(
        "\n".join(row[0] for row in selected) or "No entries.",
        origin=Origin.FILE,
        entries=tuple(row[1] for row in selected),
        prose="\n".join(row[2] for row in selected),
        note=note,
        truncated=more,
    )


def _list_folder(root: Path, args: dict[str, Any]) -> Iterator[Row]:
    target = root / args["path"]
    for entry in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower(), p.name)):
        rel = project.label(root, entry)
        if reserved(rel) or entry.is_symlink() or _protected(entry) or not str(rel).isprintable():
            continue
        info = entry.lstat()
        kind = "dir" if entry.is_dir() else "file"
        key = rel.as_posix()
        size = f" ({format_size(info.st_size)})" if kind == "file" else ""
        yield f"{kind:4} {key}{size}", FileReference(key, project.revision(info), "list_files"), ""


def _search_folder(root: Path, args: dict[str, Any]) -> Iterator[Row]:
    query = str(args["query"]).lower()
    scope = root / args["path"]
    rows = os.walk(scope) if scope.is_dir() else [(str(scope.parent), [], [scope.name])]
    for dirpath, dirnames, filenames in rows:
        directory = Path(dirpath)
        dirnames[:] = [
            d
            for d in sorted(dirnames)
            if d not in _SKIP_DIRS
            and not reserved(Path(d))
            and not (directory / d).is_symlink()
            and not (directory / d).is_junction()
            and not _protected(directory / d)
        ]
        for name in sorted(filenames):
            file = directory / name
            rel = project.label(root, file)
            if reserved(rel) or not str(rel).isprintable() or file.is_symlink() or _protected(file):
                continue
            try:
                with project.parent(root, rel) as fd:
                    image = project.image(file, fd, MAX_READ_BYTES)
            except ValueError, OSError:
                continue
            for lineno, line in enumerate(image.data.decode().splitlines(), 1):
                if query in line.lower():
                    excerpt = line.strip()[:160]
                    yield (
                        f"{rel.as_posix()}:{lineno}: {excerpt}",
                        FileReference(rel.as_posix(), image.revision, "search_files"),
                        excerpt,
                    )


def _line_page(raw: bytes, start: int, count: int) -> Result:
    more = len(raw) > MAX_READ_BYTES
    if more:
        end = raw.rfind(b"\n", 0, MAX_READ_BYTES)
        if end < 0:
            return Result("A line exceeds the project read limit.", ok=False)
        raw = raw[: end + 1]
    lines = raw.split(b"\n")
    if lines[-1] == b"":
        lines.pop()
    selected = b"\n".join(lines[:count])
    if len(lines) > count or raw.endswith(b"\n"):
        selected += b"\n"
    next_line = start + min(count, len(lines))
    note = f"Continue at line {next_line}." if more or len(lines) > count else ""
    return Result(selected.decode("utf-8", errors="replace"), origin=Origin.FILE, note=note)


_EXCERPT = 320


def edit_preview(label: str, args: dict[str, Any]) -> str:
    """Show literal excerpts, including the replacement target, before a write."""
    if "content" not in args:
        return label
    content = str(args["content"])
    rows = [f"{label} ({format_size(len(content.encode('utf-8')))})"]
    for key, prefix in (("find", "-"), ("content", "+")):
        if key in args:
            value = str(args[key])
            excerpt = terminal_text(value[:_EXCERPT])
            rows.append(f"{prefix} {excerpt}" + ("…" if len(value) > _EXCERPT else ""))
    return "\n".join(rows)


def _read_lines(root: Path, args: dict[str, Any]) -> Result:
    target = project_path(root, str(args["path"]))
    with project.parent(root, target.relative_to(root)) as fd:
        data = project.image(target, fd).data
    start = int(args.get("from_line", 1))
    raw = b"".join(data.splitlines(keepends=True)[start - 1 :])
    if start > 1 and not raw:
        raise ValueError("No lines at this position.")
    return _line_page(raw, start, int(args.get("lines", MAX_READ_BYTES)))


def _write_mode(args: dict[str, Any]) -> dict[str, Any]:
    if "append" not in args:
        return args
    clean = {key: value for key, value in args.items() if key != "append"}
    if args["append"] is False and args.get("mode") != "append":
        return clean
    if args["append"] is True and args.get("mode", "append") == "append":
        return {**clean, "mode": "append"}
    raise ValueError("Use mode=append alone to continue a file.")


def _document_hint(result: Result, access: CommandGate) -> Result:
    for tool in access.document_tools:
        if any(
            ref.path.lower().endswith("." + tool.removeprefix("redact_")) for ref in result.entries
        ):
            result = replace(
                result,
                note=result.note + f" For redaction call {tool} directly."
                " Verification is built in. Avoid shell and text dumps.",
            )
    return result


def file_operations(
    root: Path,
    *,
    on_written: Callable[[Path, int], None] | None = None,
    gate: CommandGate | None = None,
) -> list[Operation]:
    """Return local file operations for the current client and permission mode."""
    notify = on_written or report_written_file

    root = root.resolve()
    access = gate or CommandGate()
    if not hasattr(access, "journal"):
        access.journal = Journal(root)
    bound = project.identity(root)
    path_limit = 4096 if access.pc_wide else 200

    def perform(name: str, args: dict[str, Any]) -> Result:
        if root.is_symlink() or project.identity(root) != bound or not access.allowed():
            raise ValueError("Project access changed. Trust the folder before continuing.")
        path = project.local_target(root, str(args.get("path") or "."), access, project_path)
        args = {**args, "path": path.as_posix()}
        if name == "list_files":
            result = _rows(_list_folder(root, args), args, access.budget, 200)
            return _document_hint(result, access)
        if name == "search_files":
            return _rows(_search_folder(root, args), args, access.budget, MAX_SEARCH_HITS)
        if name == "read_file":
            if gate is None and not {"offset", "revision"}.intersection(args):
                return _read_lines(root, args)
            return _read_folder_file(root, args, access.budget)
        return project.write(root, path, _write_mode(args), access, notify)

    def dispatch(name: str, args: dict[str, Any]) -> Result:
        try:
            return perform(name, args)
        except (OSError, ValueError) as exc:
            return project.file_error(exc)

    return [
        Operation(
            name="list_files",
            description="List local files and folders.",
            parameters={
                "type": "object",
                "properties": {**_PAGE, "path": {"type": "string", "maxLength": path_limit}},
                "additionalProperties": False,
            },
            run=lambda args: dispatch("list_files", args),
            audit_text=False,
            side_effect=False,
            contained=False,
        ),
        Operation(
            name="read_file",
            description="Read local text from a one-based line, optionally limiting line count.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "minLength": 1, "maxLength": path_limit},
                    **_PAGE,
                    "from_line": {"type": "integer", "minimum": 1, "maximum": MAX_READ_BYTES},
                    "lines": {"type": "integer", "minimum": 1, "maximum": MAX_READ_BYTES},
                },
                "required": ["path"],
                "additionalProperties": False,
            },
            run=lambda args: dispatch("read_file", args),
            audit_text=False,
            side_effect=False,
            contained=False,
        ),
        Operation(
            name="search_files",
            description="Search for a substring. Optional path limits results to a file or folder.",
            parameters={
                "type": "object",
                "properties": {
                    **_PAGE,
                    "path": {"type": "string", "minLength": 1, "maxLength": path_limit},
                    "query": {"type": "string", "minLength": 1, "maxLength": 200},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            run=lambda args: dispatch("search_files", args),
            audit_text=False,
            side_effect=False,
            contained=False,
        ),
        project.WriteFile(
            name="write_file",
            description=f"Send one short section per response, under {project.CHUNK} characters. "
            'Use "mode":"create" once per new file. Continue with "mode":"append" on the '
            "same path and only the next section in content. "
            "Read pre-existing files before editing. "
            "Use literal angle brackets in code. For mode=edit set find to a unique exact "
            "fragment smaller than the file and content to its replacement. "
            "Write needs a reason and review. Restore with empty content.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "minLength": 1, "maxLength": path_limit},
                    "content": {"type": "string", "maxLength": project.LIMIT},
                    "append": {"type": "boolean"},
                    "mode": {
                        "type": "string",
                        "enum": ["create", "write", "edit", "append", "restore"],
                    },
                    "reason": {"type": "string", "minLength": 1, "maxLength": 300},
                    "find": {"type": "string", "minLength": 1, "maxLength": project.LIMIT},
                },
                "required": ["path", "content"],
                "additionalProperties": False,
            },
            run=lambda args: dispatch("write_file", args),
            audit_text=False,
            verbatim=frozenset({"content", "find"}),
            hashed=frozenset({"content", "find", "reason"}),
            targets=("path",),
            side_effect=True,
            contained=False,
        ),
    ]


CLIP_LIMIT = 64 * 1024 * 1024
VIDEO_FRAMES = 4
_CLIP_FORMATS = (
    "image/png",
    "image/jpeg",
    "image/webp",
    "image/gif",
    "image/bmp",
    "video/mp4",
    "video/webm",
    "video/quicktime",
    "video/x-matroska",
    "text/uri-list",
    "text/plain;charset=utf-8",
    "text/plain",
    "UTF8_STRING",
)


def _read_clipboard(command: list[str], limit: int) -> bytes:
    with subprocess.Popen(
        command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    ) as proc:
        if proc.stdout is None:
            raise ValueError("Clipboard unavailable.")
        timer = threading.Timer(2, proc.kill)
        timer.name = "jarvis-clipboard"
        timer.daemon = True
        timer.start()
        try:
            data = proc.stdout.read(limit + 1)
            if len(data) > limit:
                proc.kill()
                raise ValueError("Clipboard item too large.")
            if proc.wait() != 0:
                raise ValueError("Clipboard unavailable.")
            return data
        finally:
            timer.cancel()


def clipboard() -> tuple[str, bytes]:
    """Read a single supported clipboard type only on an explicit paste.

    Raises:
        ValueError: no usable clipboard item or the transfer exceeded its limits.
    """
    if sys.platform in {"darwin", "win32"}:
        return _native_clipboard()
    if os.environ.get("WAYLAND_DISPLAY"):
        query = ["wl-paste", "--list-types"]
        read = ["wl-paste", "--no-newline", "--type"]
    else:
        read = ["xclip", "-selection", "clipboard", "-out", "-target"]
        query = [*read, "TARGETS"]
    offered = _read_clipboard(query, 16384).decode(errors="replace").splitlines()
    for mime in _CLIP_FORMATS:
        if mime in offered:
            return mime, _read_clipboard([*read, mime], CLIP_LIMIT)
    raise ValueError("No supported media or text on the clipboard.")


def _native_clipboard() -> tuple[str, bytes]:
    try:
        item = ImageGrab.grabclipboard()
    except Image.DecompressionBombError as exc:
        raise ValueError("Clipboard image is too large.") from exc
    if isinstance(item, list) and len(item) == 1:
        return "text/uri-list", os.fsencode(item[0])
    if item is not None and not isinstance(item, list):
        if item.width * item.height > MAX_PIXELS:
            raise ValueError("Clipboard image is too large.")
        stream = io.BytesIO()
        item.save(stream, format="PNG")
        return "image/png", stream.getvalue()
    if sys.platform == "darwin":
        return "text/plain", _read_clipboard(["pbpaste"], CLIP_LIMIT)
    raise ValueError("Paste text with your terminal shortcut.")


def _check_duration(seconds: float) -> None:
    if not 0 < seconds < math.inf:
        raise ValueError("Video duration unavailable.")


def video_frames(data: bytes) -> list[bytes]:
    """Sample four silent frames from a bounded local file descriptor. No external inputs.

    Raises:
        ValueError: the clip is too large or cannot be decoded locally.
    """
    if not 0 < len(data) <= CLIP_LIMIT:
        raise ValueError("Video must be 1 byte to 64 MiB.")
    flags = [
        "-v",
        "error",
        "-protocol_whitelist",
        "fd",
        "-format_whitelist",
        "mov,matroska,webm",
        "-max_alloc",
        "134217728",
    ]
    with tempfile.TemporaryFile() as source:
        source.write(data)

        def read(command: list[str]) -> bytes:
            source.seek(0)
            return subprocess.run(
                command,
                stdin=source,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=True,
            ).stdout

        try:
            seconds = float(
                read(
                    [
                        "ffprobe",
                        *flags,
                        "-show_entries",
                        "format=duration",
                        "-of",
                        "csv=p=0",
                        "-i",
                        "fd:",
                    ]
                )
            )
            _check_duration(seconds)
            return [
                read(
                    [
                        "ffmpeg",
                        "-nostdin",
                        *flags,
                        "-threads",
                        "1",
                        "-ss",
                        str(i * seconds / VIDEO_FRAMES),
                        "-i",
                        "fd:",
                        "-map",
                        "0:V:0",
                        "-frames:v",
                        "1",
                        "-an",
                        "-sn",
                        "-dn",
                        "-vf",
                        "scale=1024:1024:force_original_aspect_ratio=decrease",
                        "-c:v",
                        "png",
                        "-threads",
                        "1",
                        "-f",
                        "image2pipe",
                        "pipe:1",
                    ]
                )
                for i in range(VIDEO_FRAMES)
            ]
        except FileNotFoundError as exc:
            raise ValueError("Install FFmpeg and FFprobe to paste video.") from exc
        except subprocess.SubprocessError, ValueError:
            raise ValueError("Could not sample this video. Try a shorter MP4 or WebM.") from None


def copy_selection(text: str) -> bool:
    """Copy only the user's selected terminal text with the platform clipboard."""
    if sys.platform == "darwin":
        command = ["pbcopy"]
    elif os.environ.get("WAYLAND_DISPLAY"):
        command = ["wl-copy", "--type", "text/plain;charset=utf-8"]
    else:
        command = ["xclip", "-selection", "clipboard"]
    try:
        done = subprocess.run(
            command,
            input=text.encode(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2,
            check=False,
        )
    except OSError, subprocess.TimeoutExpired:
        return False
    return done.returncode == 0


def open_web_link(url: str) -> bool:
    """Open only HTTP(S) destinations from an explicit terminal click."""
    try:
        page = urlsplit(url)
        if (
            page.scheme not in {"http", "https"}
            or not page.hostname
            or page.username is not None
            or page.port == 0
        ):
            return False
        if not url.isprintable() or any(c.isspace() for c in url) or "\\" in url:
            return False
        launcher = "open" if sys.platform == "darwin" else "xdg-open"
        process = subprocess.Popen(
            [launcher, url],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError, ValueError:
        return False
    threading.Thread(target=process.wait, daemon=True, name="jarvis-link").start()
    return True


def managed_cli() -> bool:
    """Only installed site wheels can update themselves."""
    return bool(build_info.TESTER_BUILD and build_info.UPDATE_SOURCE)


def install_cli_update(update: CliUpdate, folder: Path) -> bool:
    """Install the verified wheel in the same environment that launched the client."""
    if not managed_cli() or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", update.version):
        return False
    try:
        return _locked_install(update, folder)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        StopIteration,
        subprocess.TimeoutExpired,
        metadata.PackageNotFoundError,
        zipfile.BadZipFile,
    ):
        return False


def _locked_install(update: CliUpdate, folder: Path) -> bool:
    if installation is None:
        return False
    root = installation.root
    root.mkdir(mode=0o700, exist_ok=True)
    if root.is_symlink() or root.is_junction():
        return False
    with os.fdopen(lease(root / "update.lock"), "wb"):
        installed = Path(build_info.__file__).read_text(encoding="utf-8")
        if (
            installation.current() != installation.active
            or metadata.version("jarvis") != __version__
            or (
                f"BUILD_NUMBER: Final[int] = {build_info.BUILD_NUMBER}"
                not in installed.splitlines()
            )
        ):
            return False
        if not valid_receipt():
            return False
        with tempfile.TemporaryDirectory(dir=root) as directory:
            wheel = Path(directory) / f"jarvis-{update.version}-py3-none-any.whl"
            write_atomic_bytes(wheel, update.wheel, mode=0o600)
            return _install_wheel(wheel, folder, update, installation)


def _install_wheel(wheel: Path, folder: Path, update: CliUpdate, site: Installation) -> bool:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("UV_", "PIP_", "PYTHON"))}
    binary = shutil.which("uv")
    if binary and (
        not Path(binary).is_absolute()
        or (
            Path(binary).resolve().is_relative_to(folder)
            and Path(binary).parent != Path.home() / ".local/bin"
        )
    ):
        binary = None
    with zipfile.ZipFile(wheel) as archive:
        manifest = json.loads(archive.read("jarvis/_site.json"))
    if manifest["build"] != update.build:
        return False
    command = (
        [binary, "--no-config", "pip", "install", "--python", sys.executable, "--no-build"]
        if binary
        else [sys.executable, "-I", "-m", "pip", "--isolated", "install", "--only-binary=:all:"]
    )
    if tuple(manifest["requires"]) == site.requirements:
        command.append("--no-deps")
    for offline in (True, False):
        if not offline and os.environ.get("UV_OFFLINE"):
            break
        dest = site.root / ("r-" + secrets.token_hex(8))
        dest.mkdir(mode=0o700)
        args = [*command, "--target", str(dest), str(wheel)]
        if offline:
            args.append("--offline" if binary else "--no-index")
        if _run_install(args, wheel.parent, env):
            if not _run_install(
                smoke_command(dest, update, build_info.UPDATE_SOURCE), wheel.parent, env
            ):
                return False
            write_atomic_bytes(dest / "ready", b"1", 0o600)
            write_atomic_bytes(site.root / "current", dest.name.encode("ascii"), 0o600)
            return True
        shutil.rmtree(dest)
    return False


def _run_install(command: list[str], cwd: Path, env: dict[str, str]) -> bool:
    return (
        subprocess.run(
            command,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=120,
            check=False,
        ).returncode
        == 0
    )


_PDF_BINARIES = ("bwrap", "prlimit", "pdftotext", "pdftoppm", "pdfimages")
_FILTER_BYTES = 32 * 1024 * 1024


def pdf_available() -> bool:
    """The isolated PDF reader needs the local Linux Poppler tools."""
    return sys.platform == "linux" and all(
        os.access("/usr/bin/" + name, os.X_OK) for name in _PDF_BINARIES
    )


def pdf_filter(data: bytes, mode: str, page: int = 1) -> bytes:
    """Read a single PDF over stdin in a private, offline namespace.

    Raises:
        ValueError: the reader failed or exceeded its limits.
    """
    sandbox_temp = "/tmp"  # ruff: ignore[hardcoded-temp-file] - private tmpfs in the sandbox
    interval = ["-f", str(page), "-l", str(page)]
    args = {
        "images": ["pdfimages", "-list", "-"],
        "layout": ["pdftotext", "-cropbox", "-tsv", "-", "-"],
        "render": ["pdftoppm", "-cropbox", "-singlefile", *interval, "-r", "216", "-png", "-"],
        "text": ["pdftotext", "-", "-"],
    }[mode]
    namespace = ["/usr/bin/bwrap", "--unshare-all", "--die-with-parent", "--new-session"]
    namespace.extend(["--ro-bind", "/usr", "/usr", "--ro-bind", "/etc/fonts", "/etc/fonts"])
    for lib in ("/lib", "/lib64"):
        namespace.extend(["--symlink", "usr/lib", lib])
    namespace.extend(["--proc", "/proc", "--dev", "/dev"])
    limits = ["/usr/bin/prlimit", "--as=805306368", "--cpu=12", f"--fsize={_FILTER_BYTES}"]
    cmd = [
        *namespace,
        "--tmpfs",
        sandbox_temp,
        "--chdir",
        sandbox_temp,
        *limits,
        "--",
        "/usr/bin/" + args[0],
        *args[1:],
    ]
    with tempfile.TemporaryFile() as out:
        try:
            subprocess.run(
                cmd,
                input=data,
                stdout=out,
                stderr=subprocess.DEVNULL,
                env={"HOME": sandbox_temp, "LANG": "C", "PATH": "/usr/bin"},
                check=True,
                timeout=18,
            )
        except subprocess.SubprocessError as exc:
            raise ValueError(
                "PDF processing failed. Check the file and local Poppler support."
            ) from exc
        if out.tell() >= _FILTER_BYTES:
            raise ValueError("PDF reader output exceeded the limit.")
        out.seek(0)
        return out.read()


def site_runtime(root: Path) -> str | None:
    """Only offer installed Bun outside the project."""
    executable = shutil.which("bun")
    if not executable:
        return None
    path = Path(executable)
    if not path.is_absolute() or path.resolve().is_relative_to(root.resolve()):
        return None
    return str(path.resolve())


# Only the private snapshot is visible to the HTTP handler. Load every asset
# before reporting readiness so later edits cannot change the response.
_MAX_PORT = 65535
_STATIC_SERVER = """
import {renameSync} from "node:fs";
const files = new Map();
for (const name of new Bun.Glob("**/*").scanSync({cwd:"build",onlyFiles:true})) {
  const file = Bun.file("build/" + name);
  const data = new Blob([await file.arrayBuffer()], {type:file.type});
  files.set("/" + name.replaceAll("\\\\", "/"), data);
}
const server = Bun.serve({
  hostname:"127.0.0.1", port:Number(process.env.PORT),
  fetch(req) {
    const host = req.headers.get("host");
    if (!["127.0.0.1:" + server.port, "localhost:" + server.port].includes(host))
      return new Response(null, {status:400});
    if (!["GET","HEAD"].includes(req.method)) return new Response(null, {status:405});
    let path;
    try { path = decodeURIComponent(new URL(req.url).pathname); }
    catch { return new Response(null, {status:400}); }
    const file = files.get(path.endsWith("/") ? path + "index.html" : path);
    if (!file) return new Response("Not found", {status:404});
    const headers = {"Cache-Control":"no-store", "X-Content-Type-Options":"nosniff"};
    return new Response(file, {headers});
  }
});
process.stdin.on("end", () => process.exit(0));
process.stdin.resume();
const response = await fetch("http://127.0.0.1:" + server.port + "/");
const expected = Buffer.from(await files.get("/index.html").arrayBuffer());
if (!response.ok || !expected.equals(Buffer.from(await response.arrayBuffer()))) process.exit(1);
await Bun.write("ready.tmp", String(server.port));
renameSync("ready.tmp", "ready");
"""


def stop_site(child: subprocess.Popen[bytes]) -> None:
    """Reap only the Bun process started by this session."""
    if child.poll() is None:
        child.terminate()
    try:
        child.wait(timeout=2)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait(timeout=2)
    finally:
        if child.stdin:
            child.stdin.close()


def start_site(runtime: str, directory: Path, port: int) -> tuple[subprocess.Popen[bytes], int]:
    """Start Bun without project scripts, inherited secrets or startup files."""
    env = {"PORT": str(port), "HOME": str(directory), "TMPDIR": str(directory)}
    if os.name == "nt":
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    child = subprocess.Popen(
        [runtime, "--no-env-file", "--no-install", "-e", _STATIC_SERVER],
        cwd=directory,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        return child, _wait_site(child, directory / "ready", port)
    except BaseException:
        stop_site(child)
        raise


def _wait_site(child: subprocess.Popen[bytes], ready: Path, port: int) -> int:
    request = current_request()
    until = time.monotonic() + 8
    while child.poll() is None and time.monotonic() < until:
        if request and request.cancelled():
            break
        if ready.exists() and (text := ready.read_text(encoding="ascii")).isdigit():
            actual = int(text)
            if 0 < actual <= _MAX_PORT and port in {0, actual}:
                return actual
        time.sleep(0.025)
    raise ValueError("Bun did not confirm the page. Check the folder and requested port.")


def preview_browser(root: Path) -> str | None:
    """Find installed isolated preview support without starting or installing it."""
    browser = shutil.which("agent-browser")
    if (
        sys.platform != "linux"
        or not browser
        or not Path(browser).is_absolute()
        or Path(browser).resolve().is_relative_to(root)
        or not all(
            os.access(path, os.X_OK)
            for path in ("/usr/bin/bwrap", "/usr/bin/python3", "/usr/lib/chromium/chromium")
        )
    ):
        return None
    return browser


def launch_preview(root: Path, folder: Path, build: str) -> subprocess.Popen[bytes]:
    """Start only the shipped worker in a fresh network namespace.

    Raises:
        ValueError: this platform cannot isolate the browser.
    """
    browser = preview_browser(root)
    if not browser:
        raise ValueError("Isolated browser unavailable. Rendered checks are blocked.")
    argv = [
        "/usr/bin/bwrap",
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--ro-bind",
        "/usr",
        "/usr",
        "--symlink",
        "usr/lib",
        "/lib",
        "--symlink",
        "usr/lib",
        "/lib64",
        "--symlink",
        "usr/bin",
        "/bin",
        "--ro-bind",
        "/etc/fonts",
        "/etc/fonts",
        "--ro-bind",
        browser,
        "/agent-browser",
        "--ro-bind",
        str(folder),
        "/build",
        "--ro-bind",
        str(Path(__file__).with_name("preview_worker.py")),
        "/worker.py",
        "--ro-bind",
        str(Path(__file__)),
        "/gate.py",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/profile",
        "--chdir",
        "/profile",
        "/usr/bin/python3",
        "-I",
        "-S",
        "/gate.py",
        build,
    ]
    env = {
        "HOME": "/profile",
        "TMPDIR": "/profile",
        "PATH": "/usr/bin",
        "AGENT_BROWSER_NO_VERSION_CHECK": "1",
        "AGENT_BROWSER_SOCKET_DIR": "/profile/socket",
        "PIPEWIRE_REMOTE": "/nonexistent",
        "PULSE_SERVER": "unix:/nonexistent",
    }
    return subprocess.Popen(
        argv, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    )


def browser_batch(commands: list[list[str]]) -> list[dict[str, Any]]:
    """Run one preview interaction and its observations in the same browser session.

    Raises:
        ValueError: the browser omitted a result or reported a failed interaction.
    """
    argv = [
        "/agent-browser",
        "--session",
        "preview",
        "--json",
        "--headed",
        "false",
        "--executable-path",
        "/usr/lib/chromium/chromium",
        "--no-webmcp",
        "--engine",
        "chrome",
        "--proxy-bypass",
        "<-loopback>",
        "--args",
        (
            "--mute-audio\n--disable-quic\n--disable-background-networking\n"
            "--force-webrtc-ip-handling-policy=disable_non_proxied_udp\n--deny-permission-prompts\n"
            "--disable-extensions\n--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1"
        ),
        "batch",
        "--bail",
    ]
    with tempfile.TemporaryFile() as output:
        try:
            subprocess.run(
                argv,
                input=json.dumps(commands).encode(),
                stdout=output,
                stderr=subprocess.DEVNULL,
                timeout=16,
                check=True,
            )
        except subprocess.SubprocessError as exc:
            raise ValueError("Browser action failed.") from exc
        output.seek(0)
        rows = json.loads(output.read(2_000_000))
    if len(rows) != len(commands) or not all(row.get("success") for row in rows):
        raise ValueError("Browser action failed.")
    return [row["result"] for row in rows]


if __name__ == "__main__" and __file__ == "/gate.py":
    runpy.run_path("/worker.py")["serve"](browser_batch)
