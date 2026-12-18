"""Bounded command output and evidence for local process exits."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import stat
from dataclasses import dataclass, field, replace
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any

from jarvis.client.instructions import reserved
from jarvis.client.project import revision
from jarvis.client.recovery import Journal, RecoveryBlockedError, digest
from jarvis.operations import Result, current_request
from jarvis.policy import Origin, action_hash
from jarvis.redact import credential_input

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.client.gate import CommandGate

MAX_FILES = 10000
_SCAN_SECONDS = 0.4
_MAX_PATHS = 50
_CHAIN_LIMIT = 32000


@dataclass(slots=True)
class Inventory:
    """Fingerprints include untracked files. Omitted files prevent a whole-project claim."""

    files: dict[str, str] = field(default_factory=dict)
    pages: dict[str, tuple[int, int, int]] = field(default_factory=dict)
    incomplete: bool = False
    cut: bool = False

    @property
    def key(self) -> str:
        """Identify this inventory, including its gaps."""
        return digest(json.dumps([self.files, self.incomplete], sort_keys=True).encode())


def inventory(root: Path) -> Inventory:
    """Bound metadata work even on mounted drives. Never follow links or junctions."""
    result = Inventory()
    deadline = monotonic() + _SCAN_SECONDS
    folders = [root]
    while folders:
        if monotonic() >= deadline:
            result.cut = result.incomplete = True
            return result
        folder = folders.pop()
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    if len(result.files) >= MAX_FILES or monotonic() >= deadline:
                        result.incomplete = result.cut = True
                        return result
                    _inspect(entry, root, folders, result)
        except OSError:
            result.incomplete = True
    return result


def _inspect(entry: os.DirEntry[str], root: Path, folders: list[Path], result: Inventory) -> None:
    name = entry.name
    if name in {".git", "node_modules", ".venv", "__pycache__"} or reserved(Path(name)):
        result.incomplete = True
        return
    try:
        info = entry.stat(follow_symlinks=False)
    except OSError:
        result.incomplete = True
        return
    path = Path(entry.path)
    if stat.S_ISDIR(info.st_mode):
        if entry.is_junction():
            result.incomplete = True
        else:
            folders.append(path)
        return
    relative = path.relative_to(root).as_posix()
    result.files[relative] = revision(info)
    if name == "index.html":
        result.pages[relative] = info.st_dev, info.st_ino, info.st_size


def stop_tree_args(pid: int) -> list[str]:
    """Address the Windows shell tree by PID before its root process exits.

    Raises:
        FileNotFoundError: Windows did not supply its system directory.
    """
    root = os.environ.get("SYSTEMROOT")
    if not root or not Path(root).is_absolute():
        raise FileNotFoundError
    return [str(Path(root) / "System32" / "taskkill.exe"), "/PID", str(pid), "/T", "/F"]


def launch_failed() -> Result:
    """Distinguish a missing executable from a refused command."""
    return Result(
        "Executable or working directory not found.",
        reason="launch_failed",
        ok=False,
        category="failed",
        origin=Origin.SHELL,
    )


def interrupted(elapsed: float, *, cancelled: bool) -> Result:
    """Do not claim that stopping a shell undid changes or stopped detached children."""
    reason = "Command cancelled." if cancelled else "Command timed out."
    return Result(
        reason + " Inspect possible changes before proceeding.",
        category="cancelled" if cancelled else "timeout",
        ok=False,
        acted=True,
        uncertain=True,
        origin=Origin.SHELL,
        elapsed=elapsed,
    )


def invocation(command: str, *, check: bool) -> tuple[list[str] | str, str | None]:
    """Use argv for programs and preserve the exact shell text approved by the user."""
    if check:
        return direct(command), None
    if os.name != "nt":
        return ["/bin/sh", "-c", command], None
    # cmd.exe /s strips exactly the outer quotes. Passing a list here would
    # apply C runtime escaping to the inner quotes, changing the script.
    shell = os.environ.get("COMSPEC") or str(
        Path(os.environ["SYSTEMROOT"]) / "System32" / "cmd.exe"
    )
    return f'"{shell}" /d /s /c "{command}"', shell


class _ShellCheckError(ValueError):
    """A shell cannot supply a direct executable check."""


def direct(command: str) -> list[str]:
    """Parse a direct command and reject shell composition.

    Raises:
        ValueError: the command is blank or contains shell syntax.
        _ShellCheckError: direct checks exclude shell interpreters.
    """
    argv = shlex.split(command, posix=os.name != "nt")
    if not argv:
        raise ValueError("A check needs one executable.")
    if Path(argv[0].strip('"')).stem.lower() in {
        "sh",
        "bash",
        "zsh",
        "cmd",
        "powershell",
        "pwsh",
        "fish",
        "dash",
    }:
        raise _ShellCheckError("A shell interpreter cannot run as a direct check.")
    controls = "|;&<>\n`$"
    lexer = shlex.shlex(command, posix=True, punctuation_chars=controls)
    lexer.commenters = ""
    lexer.whitespace_split = True
    lexer.whitespace = " \t\r"
    if any(c in command for c in "`$\n") or any(
        token and all(char in controls for char in token) for token in lexer
    ):
        raise ValueError(
            "Use separate direct checks or join executables with &&. Shell syntax is unsupported."
        )
    return argv


def _bulk_stop(command: str) -> bool:
    """Catch accidental name-based stops in direct and compound commands."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars="();<>|&\n")
    lexer.whitespace_split = True
    lexer.whitespace = " \t\r"
    try:
        start = True
        for word in lexer:
            if start and Path(word).name.lower() in {"pkill", "killall"}:
                return True
            start = word in {"|", "||", "&&", "&", ";", "(", "\n"} or (
                start and word in {"env", "command", "sudo"}
            )
    except ValueError:
        return False
    return False


def _stop(reason: str, explanation: str, *, check: bool) -> Result:
    mode = "check" if check else "shell"
    text = f"{'Check' if check else 'Command'} not started. {explanation}"
    return Result(
        text,
        ok=False,
        category="invalid" if reason == "shell_check" else "blocked",
        reason=reason,
        command_mode=mode,
        ends=True,
        spoken=f"{text} No automatic retry is scheduled.",
    )


_SEGMENT = re.compile(r"""'(?:[^']*)'|"(?:[^"\\]|\\.)*"|\\.|\&\&""")


def _stages(command: str) -> list[str]:
    """Split unquoted AND operators only. Never reinterpret a check as a shell."""
    start = 0
    parts = []
    for match in _SEGMENT.finditer(command):
        if match[0] == "&&":
            parts.append(command[start : match.start()].strip())
            start = match.end()
    parts.append(command[start:].strip())
    return parts


def _invalid_check(command: str) -> Result | None:
    try:
        for stage in _stages(command):
            direct(stage)
    except _ShellCheckError as exc:
        return _stop("shell_check", str(exc), check=True)
    except ValueError as exc:
        return Result(str(exc), ok=False, category="invalid")
    return None


def _simple_local_command(gate: CommandGate, command: str) -> bool:
    """Recognize literal filesystem operands only. Leave shell syntax to the prompt."""
    if not gate.pc_wide or not re.fullmatch(r"[A-Za-z0-9_./ -]+", command):
        return False
    words = command.split()
    if not words:
        return False
    program, *args = words
    if os.name == "nt":
        reads, edits = {"dir", "type"}, {"mkdir", "md", "copy", "move"}
    else:
        reads, edits = (
            {"pwd", "ls", "cat", "head", "tail", "wc"},
            {"mkdir", "touch", "mv", "cp", "rm", "rmdir"},
        )
    if program not in reads and not (gate.auto_edit and program in edits and args):
        return False
    if not args:
        return program in {"pwd", "ls", "dir"}
    return all(_local_operand(gate, arg) for arg in args) and _literal_destination(
        gate.journal.root, program, args
    )


def _system_command(root: Path, command: str) -> str | None:
    """Use the checked utility even when the shell starts in another directory."""
    if os.name == "nt":
        return command
    program, *args = command.split()
    search = os.pathsep.join(str(root / entry) for entry in os.get_exec_path())
    binary = shutil.which(program, path=search)
    system = shutil.which(program, path=os.defpath)
    try:
        if binary and system and Path(binary).samefile(system):
            return shlex.join([system, *args])
    except OSError:
        return None
    return None


def _literal_destination(root: Path, program: str, args: list[str]) -> bool:
    if program not in {"cp", "mv", "copy", "move"}:
        return True
    pair = 2
    return len(args) == pair and not (root / args[-1]).is_dir()


def _local_operand(gate: CommandGate, arg: str) -> bool:
    path = Path(arg)
    if arg.startswith("-") or path.anchor or not path.parts or ".." in path.parts or reserved(path):
        return False
    target = gate.journal.root
    for part in path.parts:
        target /= part
        if part.startswith(".") or target.is_symlink() or target.is_junction():
            return False
    return True


def _approved(gate: CommandGate, args: dict[str, Any]) -> str | None:
    if not gate.allowed():
        return None
    command = str(args["command"])
    if gate.editor_action and not gate.yolo:
        return command if gate.editor_action("run_command", args, "") and gate.allowed() else None
    if (
        not gate.yolo
        and args.get("mode") != "check"
        and _simple_local_command(gate, command)
        and (verified := _system_command(gate.journal.root, command))
    ):
        return verified if gate.allowed() else None
    return command if gate.approve(command) and gate.allowed() else None


def _blocked(gate: CommandGate, key: str, *, check: bool) -> None:
    if check:
        gate.journal.observe(key, "exit", "blocked", "not started", "")


def execute(
    root: Path, gate: CommandGate, timeout: int, args: dict[str, Any], run: Callable[..., Result]
) -> Result:
    """Record intent, receipt and coverage on both successful and unsuccessful commands."""
    check = args.get("mode") == "check"
    key = action_hash("run_command", args)
    journal = gate.journal
    try:
        prepared = _prepare(root, gate, args, key, check=check)
    except RecoveryBlockedError as exc:
        return _stop(exc.reason, str(exc), check=check)
    except OSError, ValueError:
        return _stop(
            "recovery_unavailable", "Check project access and local recovery storage.", check=check
        )
    if isinstance(prepared, Result):
        return prepared
    old, approved = prepared
    result = _run_stages(root, gate, timeout, {**args, "command": approved}, run)
    gate.on_phase("Checking changes")
    result = replace(result, command_mode="check" if check else "shell")
    try:
        return _record(root, journal, old, result, key)
    except OSError, ValueError:
        journal.invalidate()
        if not (result.dispatched or result.acted or result.uncertain):
            return _stop(
                "recovery_unavailable", "Could not update local recovery storage.", check=check
            )
        journal.actions[-1]["status"] = "uncertain"
        text = "Command started. Could not record its outcome. Inspect changes before continuing."
        return replace(
            result,
            text=text,
            ok=False,
            uncertain=True,
            dispatched=True,
            acted=True,
            reason="receipt_failed",
            command_mode="check" if check else "shell",
            ends=True,
            spoken=f"{text} No automatic retry is scheduled.",
        )


def _run_stages(
    root: Path, gate: CommandGate, timeout: int, args: dict[str, Any], run: Callable[..., Result]
) -> Result:
    check = args.get("mode") == "check"
    command = str(args["command"])
    stages = _stages(command) if check else [command]
    private = not check and credential_input(command)
    request = current_request()
    deadline = monotonic() + timeout
    output = []
    limit = _CHAIN_LIMIT
    truncated = False
    for index, stage in enumerate(stages, 1):
        phase = "Running check" if check else "Running command"
        part = f"{index}/{len(stages)}"
        gate.on_phase(f"{phase} {part}" if len(stages) > 1 else phase)
        remaining = deadline - monotonic()
        if request:
            remaining = min(remaining, request.time_left())
        if remaining <= 0:
            result = Result(
                "Time limit reached.", ok=False, category="timeout" if index > 1 else "blocked"
            )
        else:
            result = run(
                stage,
                root,
                timeout_s=remaining,
                on_output=None if private else gate.on_output,
                cancelled=lambda: not gate.allowed() or bool(request and request.cancelled()),
                check=check,
            )
        if len(stages) == 1:
            return (
                replace(result, text="Shell output hidden: possible password input.")
                if private
                else result
            )
        line = f"Check {part} · {result.text}"
        truncated |= result.truncated
        if not result.ok or index == len(stages):
            # Keep the terminal status visible even if earlier output filled the budget.
            combined = (
                "\n".join([line, *output])
                if not result.ok or len(line) > limit
                else "\n".join([*output, line])
            )
            return replace(
                result,
                text=combined[:_CHAIN_LIMIT],
                origin=Origin.SHELL,
                dispatched=result.dispatched or index > 1,
                acted=result.acted or (index > 1 and not result.ok),
                truncated=truncated or len(combined) > _CHAIN_LIMIT,
            )
        truncated |= len(line) >= limit
        if limit:
            output.append(line[:limit])
            limit = max(0, limit - len(line) - 1)
    raise AssertionError("Missing command")


def _validate(command: str, *, check: bool) -> Result | None:
    if _bulk_stop(command):
        return Result(
            "Do not stop processes by name. Use only a PID recorded when you started the process.",
            ok=False,
            category="invalid",
        )
    return _invalid_check(command) if check else None


def _prepare(
    root: Path, gate: CommandGate, args: dict[str, Any], key: str, *, check: bool
) -> Result | tuple[Inventory, str]:
    command = str(args["command"])
    request = current_request()
    journal = gate.journal
    if request and "write_file" in request.blocked:
        _blocked(gate, key, check=check)
        return Result(
            "An edit was denied. Commands and checks are blocked for the rest of this request. "
            "Report what remains unverified. Do not retry or redirect the action.",
            ok=False,
            category="denied",
            reason="edit_denied",
            command_mode="check" if check else "shell",
        )
    needs_preview = not (gate.yolo or gate.allow_all)
    if (check or gate.editor_action is not None or needs_preview) and credential_input(command):
        return _stop("credential_input", "Keep passwords out of commands.", check=check)
    if invalid := _validate(command, check=check):
        return invalid

    journal.check_ready(None if check else key)
    if check and journal.recovering and gate.allowed():
        journal.check_ready(digest((key + inventory(root).key).encode()))
    approved = _approved(gate, args)
    if approved is None:
        _blocked(gate, key, check=check)
        return Result("Command refused. Do not work around it.", ok=False, category="denied")
    gate.on_phase("Scanning project")
    old = inventory(root)
    journal.begin("run_command", digest((key + old.key).encode()) if check else key)
    if not gate.allowed():
        journal.finish("withheld")
        return Result("Project access changed.", ok=False, category="denied")
    return old, approved


def _record(root: Path, journal: Journal, old: Inventory, result: Result, key: str) -> Result:
    check = result.command_mode == "check"
    new = inventory(root)
    paths = old.files.keys() | new.files.keys()
    if old.cut or new.cut:
        paths = old.files.keys() & new.files.keys()
    changed = sorted(path for path in paths if old.files.get(path) != new.files.get(path))
    gaps = old.incomplete or new.incomplete or len(changed) > _MAX_PATHS
    journal.actions[-1].update(changed=changed[:_MAX_PATHS], incomplete=gaps)
    status = "uncertain" if result.uncertain else ("ok" if result.ok else "failed")
    if result.reason != "launch_failed" and not (
        result.dispatched or result.acted or result.uncertain or result.ok
    ):
        status = "withheld"
    journal.finish(status)
    if check and result.ok and not (old.cut or new.cut):
        journal.builds.update(_outputs(old, new))
    if check:
        verdict = (
            "verified"
            if result.ok
            else (
                "failed"
                if result.exit_code is not None or result.reason == "launch_failed"
                else "blocked"
            )
        )
        journal.observe(key, "exit", verdict, str(result.exit_code), new.key)
    else:
        journal.observe(key, "shell", "unverified", str(result.exit_code), new.key)
    note = (
        "Direct process exit only. Confirm tests ran and inspect failures."
        if check
        else "Shell exit only. Pipeline stages are unverified."
    )
    if result.reason == "launch_failed":
        note = "A command could not start. Check the executable and working directory."
    note += f" {len(changed)} project changes observed. Shell changes cannot be restored."
    if gaps:
        note += " Inventory incomplete."
    return replace(
        result,
        note=f"{result.note} {note}".strip(),
        changes=len(changed),
        incomplete=gaps,
    )


def _outputs(old: Inventory, new: Inventory) -> dict[str, str]:
    # Metadata alone cannot establish a fresh output. In-place rewrites the same size
    # as an earlier build need a clean build directory to disambiguate.
    revision_key = new.key
    return {
        path.removesuffix("/index.html"): revision_key
        for path, identity in new.pages.items()
        if path.endswith("/index.html") and old.pages.get(path) != identity
    }
