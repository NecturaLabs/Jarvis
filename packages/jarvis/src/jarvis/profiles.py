"""The two profiles, `live` and `sandbox` (ADR 0043): the choice, and what each holds.

`live` is Jarvis as the owner runs it. `sandbox` has a config folder and a state folder of its
own, inside live's (`paths.sandbox_config_dir`, `paths.sandbox_state_dir`), and shares only what
is not about the owner: the model server, the microphone and speakers, and the downloaded models
and voices. A process runs in one profile from its start to its end
(`paths.select_profile`), so a switch takes effect by a restart of the voice service, never by
changing the paths of a process that already holds stores open.
"""

import logging
import os
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, cast

from jarvis import contract, paths
from jarvis.audit import AuditLog
from jarvis.files import write_atomic

if TYPE_CHECKING:
    from collections.abc import Callable


class BoundaryLike(Protocol):
    """Minimal file-boundary contract used by `own_files_refused`."""

    @property
    def protected(self) -> tuple[Path, ...]:
        """Locations hidden from the agent."""
        ...

    def secret(self, path: Path) -> bool:
        """Return whether `path` is refused as a secret or protected location."""
        ...


log = logging.getLogger(__name__)

STALE = (
    "Jarvis was switched to {chosen}, and this still runs in {running}. Ask again in a few "
    "seconds, or open this window again."
)


def chosen() -> str:
    """Return the profile the owner chose; `live` when none was or the file is unreadable."""
    try:
        word = paths.profile_file().read_text(encoding="utf-8").strip()
    except OSError, UnicodeDecodeError:
        return paths.LIVE
    return word if word in paths.PROFILES else paths.LIVE


class SandboxLinkError(OSError):
    """A symbolic link lies in the sandbox's folders, so they may lead into live's."""


def linked(folder: Path) -> Path | None:
    """Return the first symbolic link at or under `folder` (none followed), else None."""
    if folder.is_symlink():
        return folder
    pending = [folder]
    while pending:
        try:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    if entry.is_symlink():
                        return Path(entry.path)
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(Path(entry.path))
        except OSError:
            continue  # not made yet, or not readable: nothing to follow
    return None


def refuse_links() -> None:
    """Refuse a sandbox whose folders hold a link (ADR 0043): a store would follow it into live's.

    Raises:
        SandboxLinkError: a link lies in the sandbox's config or state folder.
    """
    for folder in (paths.sandbox_config_dir(), paths.sandbox_state_dir()):
        if (link := linked(folder)) is not None:
            msg = contract.SERVICES["said"]["profile_link"].format(link=link)
            raise SandboxLinkError(msg)


def start_process() -> str:
    """Run this process in the profile chosen, as it starts (the command line's first step).

    A sandbox whose folders hold a link is not entered: live is chosen again and the reason is
    returned for the caller to say. Else it returns "".
    """
    want = chosen()
    if want == paths.SANDBOX:
        try:
            refuse_links()
        except SandboxLinkError as exc:
            write_atomic(paths.profile_file(), f"{paths.LIVE}\n", 0o600)
            for log_ in audit_files().values():
                log_.record("profile_switched", was=want, to=paths.LIVE, source="link")
            paths.select_profile(paths.LIVE)
            return f"the sandbox was left, and this runs in live: {exc}"
    paths.select_profile(want)
    return ""


def own_files_refused(boundary: BoundaryLike) -> Callable[[Path], bool]:
    """Return what `read_jarvis_file` refuses: the file tools' refusals but its own config folder.

    The file tools never touch Jarvis's config folder; `read_jarvis_file` reads only the files
    `about.jarvis_files` names there and masks their secrets. Secret names, `files.deny` and
    Jarvis's state stay refused. In the sandbox it reads its own config folder alone, judged on
    the resolved path: live's config folder, which holds the sandbox's, stays shut.
    """
    configs = {Path(os.path.realpath(p)) for p in (paths.config_dir(), paths.live_config_dir())}
    own = replace(
        cast("Any", boundary), protected=tuple(p for p in boundary.protected if p not in configs)
    )
    live = Path(os.path.realpath(paths.live_config_dir()))
    sandbox = Path(os.path.realpath(paths.sandbox_config_dir()))
    in_sandbox = paths.profile() == paths.SANDBOX

    def refused(path: Path) -> bool:
        if own.secret(path):
            return True
        return in_sandbox and path.is_relative_to(live) and not path.is_relative_to(sandbox)

    return refused


def stale() -> bool:
    """Whether the choice moved on from the profile this process runs in."""
    return chosen() != paths.profile()


def stale_reply() -> str:
    """Return what a request refused as stale is answered with, without the model."""
    return STALE.format(chosen=chosen(), running=paths.profile())


def audit_files() -> dict[str, AuditLog]:
    """Return each profile's own audit log."""
    return {
        paths.LIVE: AuditLog(paths.live_state_dir() / "audit.jsonl"),
        paths.SANDBOX: AuditLog(paths.sandbox_state_dir() / "audit.jsonl"),
    }
