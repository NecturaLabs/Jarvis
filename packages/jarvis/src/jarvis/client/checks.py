"""Bounded command output and evidence for local process exits."""

from __future__ import annotations

import json
import os
import shlex
import stat
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from jarvis.client.instructions import reserved
from jarvis.client.project import revision
from jarvis.client.recovery import Journal, RecoveryBlockedError, digest
from jarvis.operations import Result, current_request
from jarvis.policy import action_hash

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.client.gate import CommandGate

MAX_FILES = 10000
_MAX_PATHS = 50


@dataclass(slots=True)
class Inventory:
    """Fingerprints include untracked files. Omitted files prevent a whole-project claim."""

    files: dict[str, str] = field(default_factory=dict)
    pages: dict[str, tuple[int, int, int]] = field(default_factory=dict)
    incomplete: bool = False

    @property
    def key(self) -> str:
        """Identify this inventory, including its gaps."""
        return digest(json.dumps([self.files, self.incomplete], sort_keys=True).encode())

    def missed(self, _error: OSError) -> None:
        """Record an unreadable directory."""
        self.incomplete = True


def inventory(root: Path) -> Inventory:
    """Collect metadata without executing project code or following links."""
    result = Inventory()
    for base, dirs, names in os.walk(root, onerror=result.missed):
        for name in [*dirs, *names]:
            path = Path(base) / name
            if len(result.files) >= MAX_FILES:
                result.incomplete = True
                return result
            if name in {".git", "node_modules", ".venv", "__pycache__"} or reserved(Path(name)):
                result.incomplete = True
                if name in dirs:
                    dirs.remove(name)
                continue
            try:
                info = path.lstat()
            except OSError:
                result.incomplete = True
                continue
            if not stat.S_ISDIR(info.st_mode):
                relative = path.relative_to(root).as_posix()
                result.files[relative] = revision(info)
                if name == "index.html":
                    result.pages[relative] = info.st_dev, info.st_ino, info.st_size
    return result


class _ShellCheckError(ValueError):
    """A shell cannot supply a direct executable check."""


def direct(command: str) -> list[str]:
    """Parse a direct command and reject shell composition.

    Raises:
        ValueError: the command is blank or contains shell syntax.
        _ShellCheckError: direct checks exclude shell interpreters.
    """
    controls = "|;&<>\n`$"
    lexer = shlex.shlex(command, posix=True, punctuation_chars=controls)
    lexer.commenters = ""
    lexer.whitespace_split = True
    lexer.whitespace = " \t\r"
    if any(c in command for c in "`$\n") or any(
        token and all(char in controls for char in token) for token in lexer
    ):
        raise ValueError(
            "Run one executable per check. Send separate calls for chained commands or pipelines."
        )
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
        raise _ShellCheckError(
            "Direct checks require one executable. Shell interpreters are excluded."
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


def _invalid_check(command: str) -> Result | None:
    try:
        direct(command)
    except _ShellCheckError as exc:
        return _stop("shell_check", str(exc), check=True)
    except ValueError as exc:
        return Result(str(exc), ok=False, category="invalid")
    return None


def _approved(gate: CommandGate, args: dict[str, Any]) -> bool:
    if not gate.allowed():
        return False
    if gate.editor_action and not gate.yolo:
        return gate.editor_action("run_command", args, "") and gate.allowed()
    return gate.approve(str(args["command"])) and gate.allowed()


def _blocked(gate: CommandGate, key: str, *, check: bool) -> None:
    if check:
        gate.journal.observe(key, "exit", "blocked", "not started", "")


def execute(
    root: Path, gate: CommandGate, timeout: int, args: dict[str, Any], run: Callable[..., Result]
) -> Result:
    """Record intent, receipt and coverage on both successful and unsuccessful commands."""
    check = args.get("mode") == "check"
    request = current_request()
    key = action_hash("run_command", args)
    journal = gate.journal
    try:
        old = _prepare(root, gate, args, key, check=check)
    except RecoveryBlockedError as exc:
        return _stop(exc.reason, str(exc), check=check)
    except OSError, ValueError:
        return _stop(
            "recovery_unavailable", "Check project access and local recovery storage.", check=check
        )
    if isinstance(old, Result):
        return old
    result = run(
        str(args["command"]),
        root,
        timeout_s=min(timeout, request.time_left()) if request else timeout,
        on_output=gate.on_output,
        cancelled=lambda: not gate.allowed() or bool(request and request.cancelled()),
        check=check,
    )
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


def _prepare(
    root: Path, gate: CommandGate, args: dict[str, Any], key: str, *, check: bool
) -> Result | Inventory:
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
    if _bulk_stop(command):
        return Result(
            "Do not stop processes by name. Use only a PID recorded when you started the process.",
            ok=False,
            category="invalid",
        )
    if check and (invalid := _invalid_check(command)):
        return invalid

    journal.check_ready(None if check else key)
    if check and journal.recovering and gate.allowed():
        journal.check_ready(digest((key + inventory(root).key).encode()))
    if not _approved(gate, args):
        _blocked(gate, key, check=check)
        return Result("Command refused. Do not work around it.", ok=False, category="denied")
    old = inventory(root)
    journal.begin("run_command", digest((key + old.key).encode()) if check else key)
    if not gate.allowed():
        journal.finish("withheld")
        return Result("Project access changed.", ok=False, category="denied")
    return old


def _record(root: Path, journal: Journal, old: Inventory, result: Result, key: str) -> Result:
    check = result.command_mode == "check"
    new = inventory(root)
    changed = sorted(
        path
        for path in old.files.keys() | new.files.keys()
        if old.files.get(path) != new.files.get(path)
    )
    gaps = old.incomplete or new.incomplete or len(changed) > _MAX_PATHS
    journal.actions[-1].update(changed=changed[:_MAX_PATHS], incomplete=gaps)
    status = "uncertain" if result.uncertain else ("ok" if result.ok else "failed")
    journal.finish(status)
    if check and result.ok:
        journal.builds.update(_outputs(old, new))
    if check:
        verdict = (
            "verified" if result.ok else ("failed" if result.exit_code is not None else "blocked")
        )
        journal.observe(key, "exit", verdict, str(result.exit_code), new.key)
    else:
        journal.observe(key, "shell", "unverified", str(result.exit_code), new.key)
    note = (
        "Direct process exit only. Confirm tests ran and inspect failures."
        if check
        else "Shell exit only. Pipeline stages are unverified."
    )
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
