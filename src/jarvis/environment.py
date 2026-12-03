"""The two environments, `live` and `sandbox` (ADR 0043): the choice, getting one ready, a switch.

`live` is Jarvis as the owner runs it. `sandbox` has a config folder and a state folder of its
own, inside live's (`paths.sandbox_config_dir`, `paths.sandbox_state_dir`), and shares only what
is not about the owner: the model server, the microphone and speakers, and the downloaded models
and voices. A process runs in one environment from its start to its end
(`paths.select_environment`), so a switch takes effect by a restart of the voice service, never by
changing the paths of a process that already holds stores open.
"""

import logging

from jarvis import paths
from jarvis.audit import AuditLog
from jarvis.files import write_atomic
from jarvis.secretfile import private_folder, read_private, write_private

log = logging.getLogger(__name__)

STRATA_KEY = "strata.env"  # the model server's key, which the sandbox needs to reach the server
STALE = (
    "Jarvis was switched to {chosen}, and this still runs in {running}. Ask again in a few "
    "seconds, or open this window again."
)


def chosen() -> str:
    """Return the environment the owner chose; `live` when none was or the file is unreadable."""
    try:
        word = paths.environment_file().read_text(encoding="utf-8").strip()
    except OSError, UnicodeDecodeError:
        return paths.LIVE
    return word if word in paths.ENVIRONMENTS else paths.LIVE


def start_process() -> None:
    """Run this process in the environment chosen, as it starts (the command line's first step)."""
    paths.select_environment(chosen())


def stale() -> bool:
    """Whether the choice moved on from the environment this process runs in."""
    return chosen() != paths.environment()


def stale_reply() -> str:
    """Return what a request refused as stale is answered with, without the model."""
    return STALE.format(chosen=chosen(), running=paths.environment())


def provision() -> None:
    """Make the sandbox's folders (0700) and give it the key of the model server it shares.

    The sandbox reads nothing of live's, and the key is the one thing it cannot do without, so
    it is copied here, by a process that runs in live, each time the sandbox is chosen.
    """
    private_folder(paths.sandbox_config_dir())
    private_folder(paths.sandbox_state_dir())
    key = read_private(paths.live_state_dir() / STRATA_KEY)
    target = paths.sandbox_state_dir() / STRATA_KEY
    if key is not None and read_private(target) != key:
        write_private(target, key)


def audit_files() -> dict[str, AuditLog]:
    """Return each environment's own audit log."""
    return {
        paths.LIVE: AuditLog(paths.live_state_dir() / "audit.jsonl"),
        paths.SANDBOX: AuditLog(paths.sandbox_state_dir() / "audit.jsonl"),
    }


def switch(to: str, *, source: str) -> str:
    """Choose environment `to` and audit it in both logs; return the one it was before.

    Nothing changes in this process: the voice service restarts to run in `to`, and a window
    runs on until it is opened again, refusing requests meanwhile (`stale`).

    Raises:
        ValueError: `to` is not an environment.
    """
    if to not in paths.ENVIRONMENTS:
        msg = f"{to!r} is not an environment ({', '.join(paths.ENVIRONMENTS)})"
        raise ValueError(msg)
    was = chosen()
    if to == paths.SANDBOX:
        provision()
    write_atomic(paths.environment_file(), f"{to}\n", 0o600)
    for log_ in audit_files().values():
        log_.record("environment_switched", was=was, to=to, source=source)
    return was


def status_fields(running: object = None) -> dict[str, object]:
    """Return the status keys for the environment: where Jarvis runs, and where it is moving.

    `running` is the environment the running voice service reports; without one, the process's own
    is used. `switching_to` is there only while the choice is ahead of the service.
    """
    here = running if isinstance(running, str) else paths.environment()
    fields: dict[str, object] = {"environment": here}
    if chosen() != here:
        fields["switching_to"] = chosen()
    return fields
