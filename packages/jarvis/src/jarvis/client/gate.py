"""Safety gates and local tools for tester CLI mode (ADR 0061, amending ADR 0041 for testers).

Before Jarvis touches a folder on a tester's computer, the tester must trust it (stored in
`trusted-folders.json`). Before every shell command runs, the tester is prompted (`y` once, `a`
for the rest of the session, `n` refuse) unless `--yolo` was passed (which prints a visible
warning and records every command in the local audit log). Every local file write prints its
path and byte size. Commands stop after 180 seconds by default unless `[coding.shell]` overrides.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, TextIO

from jarvis import __version__, paths
from jarvis.client import build_info, trust
from jarvis.client.instructions import reserved
from jarvis.files import write_atomic_bytes
from jarvis.operations import Operation, Result, current_request
from jarvis.policy import Origin
from jarvis.posixutil import flock_exclusive

if TYPE_CHECKING:
    from collections.abc import Callable
    from threading import Event

    from jarvis.audit import AuditLog
    from jarvis.client.client import CliUpdate

DEFAULT_TIMEOUT_S: Final = 180
MAX_OUTPUT_CHARS: Final = 32_000
MAX_READ_BYTES: Final = 256 * 1024
MAX_SCAN_BYTES: Final = 16 * 1024 * 1024
MAX_WRITE_BYTES: Final = 256 * 1024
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
    if yolo:
        print(YOLO_WARNING, file=out)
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
    confirm_command: Callable[[str], str] | None = None
    confirm_edit: Callable[[str], bool] | None = None
    prompt: Callable[[str], str] = input
    stream: TextIO | None = None
    audit: AuditLog | None = None
    on_output: Callable[[str], None] | None = None

    def _record(self, event: str, command: str, **extra: object) -> None:
        if self.audit is not None:
            self.audit.record(event, command=command, **extra)

    def _choose(self, shown: str) -> str:
        if self.confirm_command:
            return self.confirm_command(shown)
        out = sys.stderr if self.stream is None else self.stream
        print(f"\nRun command: {shown}", file=out)
        return self.prompt("Allow? [y]es once / [a]ll this session / [n]o: ")

    def approve(self, command: str) -> bool:
        """Ask the tester whether `command` may run (or auto-approve under `allow_all`/`yolo`)."""
        if self.yolo:
            self._record("tester_yolo_command", command)
            return True
        if self.allow_all:
            self._record("tester_command_allowed", command, mode="session")
            return True
        shown = terminal_text(command)
        try:
            choice = self._choose(shown).strip().lower()
        except EOFError, KeyboardInterrupt:
            choice = "n"
        if choice in {"a", "all"}:
            self.allow_all = True
            self._record("tester_command_allowed", command, mode="session")
            return True
        if choice in {"y", "yes"}:
            self._record("tester_command_allowed", command, mode="once")
            return True
        self._record("tester_command_refused", command)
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
        msg = "Agent configuration is outside the project tools."
        raise ValueError(msg)
    if candidate.is_absolute() or ".." in candidate.parts:
        msg = "Paths must stay inside the trusted folder."
        raise ValueError(msg)
    base = root.resolve()
    current = base
    for part in candidate.parts:
        current /= part
        if current.is_symlink():
            msg = "Symlinks inside the trusted folder are not followed."
            raise ValueError(msg)
    resolved = current.resolve()
    if _protected(resolved) or not resolved.is_relative_to(base):
        msg = "Paths must stay inside the trusted folder."
        raise ValueError(msg)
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


def _shell_argv(command: str) -> list[str]:
    if os.name == "nt":
        return [os.environ.get("COMSPEC", "cmd.exe"), "/c", command]
    return ["/bin/sh", "-c", command]


def _collect_command(
    proc: subprocess.Popen[bytes], timeout_s: int, cancelled: Callable[[], bool]
) -> tuple[bytes, bytes] | Result:
    deadline = time.monotonic() + max(1, timeout_s)
    while True:
        try:
            return proc.communicate(timeout=0.1)
        except subprocess.TimeoutExpired:
            stop = cancelled()
            if stop or time.monotonic() >= deadline:
                break
    with contextlib.suppress(ProcessLookupError):
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    reason = "Command cancelled." if stop else f"Command timed out after {timeout_s} seconds."
    return Result(reason, ok=False)


def run_local_command(
    command: str,
    cwd: Path,
    *,
    timeout_s: int = DEFAULT_TIMEOUT_S,
    on_output: Callable[[str], None] | None = None,
    cancelled: Callable[[], bool] = lambda: False,
) -> Result:
    """Run one shell command in `cwd` across Linux, macOS, and Windows with a hard timeout."""
    if not command.strip():
        return Result("Provide a command to run.", ok=False)
    if cancelled():
        return Result("Command cancelled.", ok=False)
    try:
        with subprocess.Popen(
            _shell_argv(command),
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        ) as proc:
            response = _collect_command(proc, timeout_s, cancelled)
            if isinstance(response, Result):
                return response
            stdout, stderr = response
    except OSError as exc:
        return Result(f"Could not run command: {exc}", ok=False)
    combined = (stdout + (b"\n" if stdout and stderr else b"") + stderr).decode("utf-8", "replace")
    if on_output is not None:
        on_output(combined[-4096:])
    if len(combined) > MAX_OUTPUT_CHARS:
        combined = combined[:MAX_OUTPUT_CHARS] + "\n... (output truncated)"
    header = f"exit {proc.returncode}"
    body = f"{header}\n{combined}".strip() if combined else header
    return Result(body, ok=proc.returncode == 0, acted=True, origin=Origin.SHELL)


def shell_operation(
    root: Path,
    gate: CommandGate,
    *,
    timeout_s: int = DEFAULT_TIMEOUT_S,
) -> Operation:
    """Return the tester-mode `run_command` operation guarded by `gate`."""

    def _run(args: dict[str, Any]) -> Result:
        command = str(args["command"])
        if not gate.approve(command):
            return Result("Command refused by user.", ok=False)
        request = current_request()
        return run_local_command(
            command,
            root,
            timeout_s=timeout_s,
            on_output=gate.on_output,
            cancelled=request.cancelled if request else lambda: False,
        )

    return Operation(
        name="run_command",
        description=(
            "Run a shell command in the trusted project folder. The user is asked before each "
            "command runs unless --yolo was enabled."
        ),
        parameters={
            "type": "object",
            "properties": {"command": {"type": "string", "minLength": 1, "maxLength": 4000}},
            "required": ["command"],
            "additionalProperties": False,
        },
        run=_run,
        side_effect=True,
        audit_text=False,
        contained=False,
    )


def _list_folder(root: Path, args: dict[str, Any]) -> Result:
    sub = str(args.get("path", "."))
    try:
        target = project_path(root, sub)
    except ValueError as exc:
        return Result(str(exc), ok=False)
    if not target.is_dir():
        return Result(f"{sub} is not a folder.", ok=False)
    lines: list[str] = []
    entries = (
        p
        for p in target.iterdir()
        if not reserved(p.relative_to(root.resolve())) and not p.is_symlink() and not _protected(p)
    )
    for entry in sorted(entries, key=lambda p: (not p.is_dir(), p.name.lower()))[:200]:
        kind = "dir" if entry.is_dir() else "file"
        rel = entry.relative_to(root.resolve()).as_posix()
        size = entry.stat().st_size if entry.is_file() and not entry.is_symlink() else 0
        lines.append(f"{kind:4} {rel}" + (f" ({format_size(size)})" if kind == "file" else ""))
    return Result("\n".join(lines) if lines else "Folder is empty.", origin=Origin.FILE)


def _read_folder_file(root: Path, args: dict[str, Any]) -> Result:
    try:
        target = project_path(root, str(args["path"]))
    except ValueError as exc:
        return Result(str(exc), ok=False)
    if not target.is_file():
        return Result(f"{args['path']} does not exist.", ok=False)
    start = int(args.get("from_line", 1))
    count = int(args.get("lines", MAX_READ_BYTES))
    with target.open("rb") as handle:
        for _ in range(start - 1):
            if not handle.readline(MAX_SCAN_BYTES + 1 - handle.tell()):
                return Result("No lines at this position.", ok=False)
            if handle.tell() > MAX_SCAN_BYTES:
                return Result("Line exceeds the project scan limit.", ok=False)
        raw = handle.read(MAX_READ_BYTES + 1)
    return _line_page(raw, start, count)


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


def _file_hits(file: Path, base: Path, query: str, limit: int) -> list[str]:
    if file.is_symlink() or not file.is_file() or _protected(file):
        return []
    try:
        if file.stat().st_size > MAX_READ_BYTES:
            return []
        text = file.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []
    rel = file.relative_to(base).as_posix()
    out: list[str] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if query in line.lower():
            out.append(f"{rel}:{lineno}: {line.strip()[:160]}")
            if len(out) >= limit:
                break
    return out


def _search_folder(root: Path, args: dict[str, Any]) -> Result:
    query = str(args["query"]).lower()
    hits: list[str] = []
    base = root.resolve()
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [
            d
            for d in sorted(dirnames)
            if d not in _SKIP_DIRS
            and not reserved(Path(d))
            and not (Path(dirpath) / d).is_symlink()
            and not _protected(Path(dirpath) / d)
        ]
        for name in sorted(filenames):
            if reserved(Path(name)):
                continue
            hits.extend(_file_hits(Path(dirpath) / name, base, query, MAX_SEARCH_HITS - len(hits)))
            if len(hits) >= MAX_SEARCH_HITS:
                return Result("\n".join(hits), origin=Origin.FILE)
    return Result("\n".join(hits) if hits else "No matches found.", origin=Origin.FILE)


def _updated_bytes(target: Path, args: dict[str, Any]) -> bytes:
    """Apply one unambiguous change without normalizing newlines outside it.

    Raises:
        ValueError: the target or requested replacement is ambiguous or invalid.
    """
    mode = args.get("mode", "write")
    data = str(args["content"]).encode("utf-8")
    if mode != "edit" and "find" in args:
        msg = "Use mode edit with find."
        raise ValueError(msg)
    if mode == "write":
        return data
    if not target.is_file() or target.stat().st_size > MAX_WRITE_BYTES:
        msg = "Choose an existing text file within the project size limit."
        raise ValueError(msg)
    old = target.read_bytes()
    old.decode("utf-8")
    if mode == "append":
        return old + data
    find = str(args.get("find", "")).encode("utf-8")
    if mode != "edit" or not find or old.find(find) < 0 or old.find(find) != old.rfind(find):
        msg = "Edit refused. Read the file and supply one unique exact passage in find."
        raise ValueError(msg)
    return old.replace(find, data, 1)


def _write_folder_file(
    root: Path, args: dict[str, Any], notify: Callable[[Path, int], None]
) -> Result:
    try:
        target = project_path(root, str(args["path"]))
    except ValueError as exc:
        return Result(str(exc), ok=False)
    try:
        encoded = _updated_bytes(target, args)
    except (OSError, ValueError) as exc:
        return Result(str(exc), ok=False)
    if len(encoded) > MAX_WRITE_BYTES:
        return Result(f"File exceeds the {format_size(MAX_WRITE_BYTES)} write limit.", ok=False)
    if target.exists() and not target.is_file():
        return Result("Choose a regular file.", ok=False)
    mode = target.stat().st_mode & 0o777 if target.exists() else 0o600
    write_atomic_bytes(target, encoded, mode)
    rel = target.relative_to(root.resolve())
    notify(rel, len(encoded))
    return Result(f"Wrote {rel.as_posix()} ({format_size(len(encoded))}).", acted=True)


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


def file_operations(
    root: Path,
    *,
    on_written: Callable[[Path, int], None] | None = None,
    gate: CommandGate | None = None,
) -> list[Operation]:
    """Return list, read, search, and write operations scoped to the tester's trusted folder."""
    notify = on_written or report_written_file

    def write(args: dict[str, Any]) -> Result:
        if (
            gate is not None
            and not gate.yolo
            and gate.confirm_edit is not None
            and not gate.confirm_edit(
                edit_preview(
                    str(args.get("mode", "write")).capitalize()
                    + " "
                    + terminal_text(str(args["path"])),
                    args,
                )
            )
        ):
            return Result("File edit refused.", ok=False)
        return _write_folder_file(root, args, notify)

    return [
        Operation(
            name="list_files",
            description="List files and folders inside the trusted project folder.",
            parameters={
                "type": "object",
                "properties": {"path": {"type": "string", "maxLength": 200}},
                "additionalProperties": False,
            },
            run=lambda args: _list_folder(root, args),
            side_effect=False,
            contained=False,
        ),
        Operation(
            name="read_file",
            description="Read project text from a one-based line, optionally limiting line count.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "minLength": 1, "maxLength": 200},
                    "from_line": {"type": "integer", "minimum": 1, "maximum": MAX_READ_BYTES},
                    "lines": {"type": "integer", "minimum": 1, "maximum": MAX_READ_BYTES},
                },
                "required": ["path"],
                "additionalProperties": False,
            },
            run=lambda args: _read_folder_file(root, args),
            side_effect=False,
            contained=False,
        ),
        Operation(
            name="search_files",
            description="Search text files inside the trusted project folder for a substring.",
            parameters={
                "type": "object",
                "properties": {"query": {"type": "string", "minLength": 1, "maxLength": 200}},
                "required": ["query"],
                "additionalProperties": False,
            },
            run=lambda args: _search_folder(root, args),
            side_effect=False,
            contained=False,
        ),
        Operation(
            name="write_file",
            description="Write a project file. Default write replaces it. For edits set "
            "mode=edit, find=one unique exact passage and content=its replacement. "
            "Use append to add content at the end.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "minLength": 1, "maxLength": 200},
                    "content": {"type": "string", "maxLength": MAX_WRITE_BYTES},
                    "mode": {"type": "string", "enum": ["write", "edit", "append"]},
                    "find": {"type": "string", "minLength": 1, "maxLength": MAX_WRITE_BYTES},
                },
                "required": ["path", "content"],
                "additionalProperties": False,
            },
            run=write,
            verbatim=frozenset({"content", "find"}),
            hashed=frozenset({"content", "find"}),
            targets=("path",),
            side_effect=True,
            contained=False,
        ),
    ]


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
    ):
        return False


def _locked_install(update: CliUpdate, folder: Path) -> bool:
    cache = paths.cache_dir()
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    with os.fdopen(os.open(cache / "update.lock", os.O_CREAT | os.O_WRONLY, 0o600), "wb") as lock:
        flock_exclusive(lock.fileno(), nonblocking=True)
        # A different session may have replaced this exact package version.
        installed = Path(build_info.__file__).read_text(encoding="utf-8")
        if metadata.version("jarvis") != __version__ or (
            f"BUILD_NUMBER: Final[int] = {build_info.BUILD_NUMBER}" not in installed.splitlines()
        ):
            return False
        with tempfile.TemporaryDirectory(dir=cache) as directory:
            wheel = Path(directory) / f"jarvis-{update.version}-py3-none-any.whl"
            write_atomic_bytes(wheel, update.wheel, mode=0o600)
            return _install_wheel(wheel, folder)


def _install_wheel(wheel: Path, folder: Path) -> bool:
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
    if not binary:
        return _run_install(
            [
                sys.executable,
                "-I",
                "-m",
                "pip",
                "--isolated",
                "install",
                "--only-binary=:all:",
                "--force-reinstall",
                str(wheel),
            ],
            wheel.parent,
            env,
        )
    root = Path(sys.prefix)
    command = [binary, "--no-config"]
    if root.name == "jarvis" and (root / "uv-receipt.toml").is_file():
        receipt = tomllib.loads((root / "uv-receipt.toml").read_text(encoding="utf-8"))
        entry = next(item for item in receipt["tool"]["entrypoints"] if item["name"] == "jarvis")
        script = Path(entry["install-path"])
        if not script.is_absolute() or script.name not in {"jarvis", "jarvis.exe"}:
            return False
        env.update(UV_TOOL_DIR=str(root.parent), UV_TOOL_BIN_DIR=str(script.parent))
        command.extend(["tool", "install", "--python", "3.14"])
    else:
        command.extend(["pip", "install", "--python", sys.executable])
    command.extend(["--no-build", "--reinstall-package", "jarvis", str(wheel)])
    # Most updates only change Jarvis. Try the local cache before consulting PyPI.
    if _run_install([*command, "--offline"], wheel.parent, env):
        return True
    return not os.environ.get("UV_OFFLINE") and _run_install(command, wheel.parent, env)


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
