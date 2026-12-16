"""Run both executables in separate, identically mounted offline fixtures."""

from __future__ import annotations

import json
import stat
import subprocess
import tempfile
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .cases import Step, Workflow

_SOURCE = Path(__file__).resolve().parents[2] / "packages/jarvis/src/jarvis"
_ENV = {
    "HOME": "/fixture/home",
    "PATH": "/usr/bin:/bin",
    "XDG_STATE_HOME": "/fixture/state",
    "XDG_CONFIG_HOME": "/fixture/config",
    "XDG_DATA_HOME": "/fixture/data",
    "XDG_CACHE_HOME": "/fixture/cache",
    "XDG_RUNTIME_DIR": "/fixture/run",
    "TMPDIR": "/fixture/tmp",
    "NO_COLOR": "1",
    "TERM": "dumb",
    "COLUMNS": "80",
    "LINES": "24",
    "LANG": "C.UTF-8",
    "TZ": "UTC",
    "PYTHONHASHSEED": "0",
    "PYTHONNOUSERSITE": "1",
    "PYTHONDONTWRITEBYTECODE": "1",
    "UV_OFFLINE": "1",
    "PIPEWIRE_REMOTE": "/nonexistent",
    "PULSE_SERVER": "unix:/nonexistent",
    "SDL_AUDIODRIVER": "dummy",
}


def _program(executable: Path) -> list[str]:
    program = executable.resolve(strict=True)
    prefix = program.parent.parent
    if program.parent.name == "bin" and (prefix / "pyvenv.cfg").is_file():
        # Keep the absolute shebang valid. Editable uv installs also need their package.
        mounts = ["--ro-bind", str(prefix), str(prefix)]
        if _SOURCE.is_dir():
            mounts.extend(["--ro-bind", str(_SOURCE), str(_SOURCE)])
        return [*mounts, "--", str(program)]
    return ["--ro-bind", str(program), "/program/jarvis", "--", "/program/jarvis"]


def invoke(executable: Path, root: Path, step: Step) -> subprocess.CompletedProcess[bytes]:
    """Run one fixed argv without a shell, host home, network, display or sound devices."""
    env = _ENV.copy()
    if step.agent_env:
        env["JARVIS_AGENT_FORMAT"] = step.agent_env
    args = [
        "/usr/bin/bwrap",
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--ro-bind",
        "/usr",
        "/usr",
        "--ro-bind-try",
        "/lib",
        "/lib",
        "--ro-bind-try",
        "/lib64",
        "/lib64",
        "--symlink",
        "usr/bin",
        "/bin",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--bind",
        str(root),
        "/fixture",
        "--chdir",
        "/fixture/work",
        *_program(executable),
        *step.argv,
    ]
    return subprocess.run(
        args,
        input=step.stdin,
        capture_output=True,
        timeout=15,
        check=False,
        env=env,
        umask=0o022,
    )


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate JSON key")
    return data


def observe(result: subprocess.CompletedProcess[bytes], step: Step) -> bytes:
    """Validate exit, framing and types before comparing JSON by value.

    Raises:
        ValueError: the command did not satisfy its independent baseline contract.
    """
    raw = result.stdout
    if result.returncode != step.code:
        raise ValueError(f"exit {result.returncode}, expected {step.code}")
    if result.stderr.startswith((b"bwrap:", b"Traceback ")) or not (raw or result.stderr):
        raise ValueError("launcher failure, traceback or no diagnostic")
    if not step.agent and "--json" not in step.argv:
        return raw
    if step.agent and (raw.count(b"\n") != 1 or not raw.endswith(b"\n") or result.stderr):
        raise ValueError("invalid agent framing or stderr")
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(data, dict) or not data:
        raise ValueError("expected a JSON object")
    if step.agent and (
        type(data.get("exit")) is not int
        or data["exit"] != result.returncode
        or data.get("ok") is not (result.returncode == 0)
    ):
        raise ValueError("invalid agent envelope status")
    if step.agent and (not isinstance(data.get("command"), str) or not data["command"]):
        raise ValueError("invalid agent envelope command")
    return json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()


type Snapshot = dict[str, tuple[int, object]]


def snapshot(root: Path) -> Snapshot:
    """Record names, types, modes and bytes. ZIP container metadata is incidental.

    Raises:
        ValueError: a fixture contains an unexpected device, link or special file.
    """
    files: Snapshot = {}
    for path in root.rglob("*"):
        key = path.relative_to(root).as_posix()
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            files[key] = mode, None
        elif not stat.S_ISREG(mode):
            raise ValueError(f"unexpected non-regular file {key!r}")
        elif path.suffix == ".zip":
            with zipfile.ZipFile(path) as archive:
                files[key] = mode, [(i.filename, archive.read(i)) for i in archive.infolist()]
        else:
            files[key] = mode, path.read_bytes()
    return files


def _diff(label: str, left: bytes, right: bytes) -> str:
    offset = next(
        (i for i, (a, b) in enumerate(zip(left, right, strict=False)) if a != b),
        min(len(left), len(right)),
    )
    window = slice(max(0, offset - 24), offset + 96)
    return f"{label} byte {offset}: {left[window]!r} != {right[window]!r}"


def _compare_step(
    programs: tuple[Path, Path],
    roots: tuple[Path, Path],
    step: Step,
) -> list[str]:
    errors = []
    outputs = []
    for side, program, root in zip(("reference", "candidate"), programs, roots, strict=True):
        result = invoke(program, root, step)
        try:
            stdout = observe(result, step)
        except ValueError as exc:
            errors.append(
                f"{side}: {exc}, stdout={result.stdout[:160]!r} stderr={result.stderr[:160]!r}"
            )
            stdout = result.stdout
        outputs.append((stdout, result.stderr))
    for channel, left, right in zip(("stdout", "stderr"), *outputs, strict=True):
        if left != right:
            errors.append(_diff(channel, left, right))
    before, after = map(snapshot, roots)
    for path in sorted(before.keys() | after.keys()):
        if before.get(path) != after.get(path):
            kind = "extra" if path not in before else "missing" if path not in after else "changed"
            errors.append(f"state {kind}: {path!r}")
    return errors


def compare(reference: Path, candidate: Path, workflow: Workflow) -> list[str]:
    """Run reference then candidate serially at each step, retaining both private states."""
    errors = []
    with tempfile.TemporaryDirectory(prefix="jarvis-parity-") as scratch:
        roots = Path(scratch) / "reference", Path(scratch) / "candidate"
        for root in roots:
            root.mkdir()
            workflow.prepare(root)
        for index, step in enumerate(workflow.steps, 1):
            problems = _compare_step((reference, candidate), roots, step)
            errors.extend(f"step {index} {step.argv!r}: {problem}" for problem in problems)
    return errors
