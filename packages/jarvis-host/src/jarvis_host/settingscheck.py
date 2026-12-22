"""Hold the new reader of the settings, in Rust, against the one Jarvis still uses (ADR 0081).

The Rust program `jarvis-ctl` reads `config.toml` by `contracts/settings.json`; Python goes on with
`jarvis.config`. For one release each long-running program lets both read the file as it starts.
What Python read counts. The logs say which keys the new one reads otherwise, never their values,
and an entry with a name of the user's own only as the table it is in.
"""

import json
import logging
import math
import threading
import time
from typing import TYPE_CHECKING, Any, Final, cast

from pydantic import BaseModel

from jarvis import config, paths
from jarvis.logline import event, ms_since
from jarvis_host import hostprogram

if TYPE_CHECKING:
    from collections.abc import Iterator

log = logging.getLogger(__name__)

NAME: Final = "jarvis-ctl"
PROTOCOL: Final = 1  # raised, here and in host-rs/ctl, when the answer changes its form
BUILT = hostprogram.BUILT / NAME
READ_S = 5.0  # for the program to read the file
MOST_KEYS = 50  # told of one file


def compare_in_background() -> None:
    """Compare the readers while the program goes on starting."""
    threading.Thread(target=compare_readers, name="settings-check", daemon=True).start()


def compare_readers() -> None:
    """Log what the new reader makes of the config file otherwise than Jarvis does.

    It changes nothing and stops nothing: without the program, or when that fails, a line says so.
    """
    began = time.perf_counter()
    path = paths.config_file()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError, ValueError:
        return  # no file, or none that is text: whoever needs it says so
    if hostprogram.problem(BUILT, NAME, PROTOCOL):
        _failed("no-program")  # `jarvisctl doctor` says more about the programs
        return
    try:
        ours = config.parse(text, path)
    except config.ConfigError, RecursionError:
        ours = None  # whoever needs it says why
    try:
        theirs = _read(text)
        keys = list(_differing(ours, theirs))
    except (OSError, ValueError, RecursionError) as exc:
        _failed(exc)
        return
    for key in keys[:MOST_KEYS]:
        event(
            log,
            "settings.differed",
            "The new reader reads a setting otherwise",
            level=logging.WARNING,
            key=key,
            what="refused" if "values" not in theirs else "value" if ours else "accepted",
        )
    event(
        log,
        "settings.compared",
        "Both readers read the settings",
        outcome="ok",
        differing=len(keys),
        duration_ms=ms_since(began),
    )


def _failed(why: object) -> None:
    event(
        log,
        "settings.compared",
        "The settings were read by the old reader alone",
        level=logging.WARNING,
        outcome="failed",
        error=why,
    )


def _read(text: str) -> dict[str, Any]:
    """What the program says of a config file with this text.

    Raises:
        ValueError: its answer has another form.
    """
    said = json.loads(hostprogram.answer(BUILT, ("settings", "check"), text, READ_S))
    keys = said.get("keys") if isinstance(said, dict) else None
    refused = isinstance(keys, list) and all(isinstance(key, str) for key in keys)
    if not isinstance(said, dict) or not (refused or isinstance(said.get("values"), dict)):
        msg = "not an answer about settings"
        raise ValueError(msg)
    return cast("dict[str, Any]", said)


def _differing(ours: config.Config | None, theirs: dict[str, Any]) -> Iterator[str]:
    if ours is None:  # refused, so the other has to refuse it too
        yield from ("file",) if "values" in theirs else ()
        return
    if "values" not in theirs:
        yield from theirs["keys"] or ["file"]
        return
    yield from _otherwise(ours, ours.model_dump(mode="json"), theirs["values"], "")


def _otherwise(
    model: BaseModel, ours: dict[str, Any], theirs: dict[str, Any], above: str
) -> Iterator[str]:
    """The keys of a section that are not the same on both sides."""
    for key in sorted(ours.keys() | theirs.keys()):
        way = f"{above}.{key}" if above else key
        section = getattr(model, key, None)
        mine, other = ours.get(key), theirs.get(key)
        if isinstance(section, BaseModel) and isinstance(mine, dict) and isinstance(other, dict):
            yield from _otherwise(section, mine, other, way)
        elif not _same(mine, other):
            yield way


def _same(mine: object, other: object) -> bool:
    if isinstance(mine, float) and not math.isfinite(mine):
        return other is None  # JSON has no such number
    return mine == other and isinstance(mine, bool) is isinstance(other, bool)
