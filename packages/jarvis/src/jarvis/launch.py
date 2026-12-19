"""Select a complete site release once, before importing any CLI implementation."""

from __future__ import annotations

import atexit
import json
import re
import sys
import tempfile
import tomllib
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from jarvis import __path__, posixutil

if TYPE_CHECKING:
    from jarvis.client.client import CliUpdate


@dataclass(frozen=True)
class Installation:
    """The stable package owns the release directory for this particular install."""

    root: Path
    active: str
    requirements: tuple[str, ...]

    def pin(self, directory: Path, stack: ExitStack) -> bool:
        """Keep files alive before any release code loads. Recheck after taking the lease."""
        marker = stack.enter_context(
            tempfile.NamedTemporaryFile(dir=directory, prefix="session-")  # ruff: ignore[open-file-without-context-manager] - ExitStack owns it until process exit
        )
        posixutil.flock_exclusive(marker.fileno())
        return self.current() == directory.name

    def current(self) -> str:
        """Return the last committed selection, or the original installation."""
        try:
            return (self.root / "current").read_text(encoding="ascii")
        except FileNotFoundError:
            return ""


def _candidate(base: Path) -> Installation | None:
    manifest = json.loads((base / "_site.json").read_bytes())
    root = base / f".releases-{int(manifest['build'])}"
    if root.is_symlink() or root.is_junction():
        return None
    original = Installation(root, "", tuple(manifest["requires"]))
    while active := original.current():
        if not re.fullmatch(r"r-[a-f0-9]{16}", active):
            return None
        if _select_release(original, active):
            return Installation(root, active, original.requirements)
        if original.current() == active:
            return None
    return original


def _select_release(original: Installation, active: str) -> bool:
    directory = original.root / active
    package = directory / "jarvis"
    if (
        directory.is_symlink()
        or directory.is_junction()
        or not (directory / "ready").is_file()
        or not (package / "client/build_info.py").is_file()
    ):
        return False
    with ExitStack() as stack:
        try:
            if not original.pin(directory, stack):
                return False
        except FileNotFoundError:
            return False
        atexit.register(stack.pop_all().close)
    __path__[:] = [str(package)]
    sys.path.insert(0, str(directory))
    return True


def _select() -> Installation | None:
    try:
        return _candidate(Path(__file__).resolve().parent)
    except OSError, ValueError, TypeError, KeyError:
        return None


installation = _select()


def smoke_command(directory: Path, update: CliUpdate, source: str) -> list[str]:
    """Start an isolated interpreter with the candidate first on its import path."""
    code = """
import sys
from pathlib import Path
from importlib.metadata import version as installed_version
folder, version, build, source = sys.argv[1:]
# Import the stable launcher exactly as a future invocation will. Only the
# candidate application modules and dependencies may come from the new release.
sys.path.insert(0, str(Path(folder).parents[2]))
import jarvis
if jarvis.installation is None:
    raise SystemExit(1)
if jarvis.installation.active:
    sys.path.remove(str(jarvis.installation.root / jarvis.installation.active))
sys.path.insert(0, folder)
jarvis.__path__[:] = [str(Path(folder) / "jarvis")]
jarvis.__version__ = installed_version("jarvis")
from jarvis.cli import main
from jarvis.client import build_info as info
valid = (
    Path(info.__file__).resolve() == Path(folder).resolve() / 'jarvis/client/build_info.py'
    and Path(jarvis.__file__).resolve().parent == Path(folder).resolve().parents[1]
    and jarvis.__version__ == version
    and info.TESTER_BUILD and info.BUILD_NUMBER == int(build)
    and info.UPDATE_SOURCE == source
)
raise SystemExit(0 if valid else 1)
"""
    return [
        sys.executable,
        "-I",
        "-B",
        "-c",
        code,
        str(directory),
        update.version,
        str(update.build),
        source,
    ]


def valid_receipt() -> bool:
    """Reject malformed launcher paths without ever using them as write targets."""
    receipt = Path(sys.prefix) / "uv-receipt.toml"
    if not receipt.is_file():
        return True
    data = tomllib.loads(receipt.read_text(encoding="utf-8"))
    entry = next(
        item for item in data["tool"]["entrypoints"] if item["name"] in {"jarvis", "jarvis.exe"}
    )
    script = Path(entry["install-path"])
    return script.is_absolute() and script.name in {"jarvis", "jarvis.exe"}
