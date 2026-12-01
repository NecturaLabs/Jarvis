"""One way to read and write Jarvis's private JSON state files (`~/.local/state/jarvis/`).

A state file is a JSON object written atomically with mode 0600 and a version number. Reading one
checks it is the owner's own regular file, not a link, readable by nobody else and not larger than
a cap (`secretfile.read_private`), then its version:

- no version is the oldest one the caller knows (`first`);
- an older version is brought up to date by the caller's steps, one per version;
- a newer version, or a file that is not a JSON object, is set aside as `<name>.bad-<UTC time>`
  (kept with mode 0600, the newest few only) and the caller starts from its empty default, with
  one warning logged.

A file that is not private, is a link or is not the owner's is not read and not moved: it may not
be Jarvis's to move. The caller starts empty and the next write replaces it.
"""

import errno
import json
import logging
import os
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

from jarvis.jsonutil import obj
from jarvis.secretfile import read_private, write_private

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

log = logging.getLogger(__name__)

MAX_BYTES = 32 * 1024 * 1024  # a state file larger than this is not Jarvis's own
KEPT_BAD = 3  # the set-aside copies kept for each file, newest first
BAD_MARK = ".bad-"

type Step = Callable[[dict[str, Any]], dict[str, Any]]


class StateFileError(ValueError):
    """A damaged state file: too large, not a JSON object, of no known version, or a step failed."""


class NewerStateError(ValueError):
    """A state file written by a newer Jarvis, which this one must not read or replace."""


def _narrow(path: Path) -> None:
    """Make the file at `path` 0600; a symbolic link is left as it is and never followed.

    Raises:
        OSError: the file could not be opened or changed.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return
        raise
    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)


@dataclass(frozen=True, slots=True)
class StateFile:
    """A private JSON state file at `path`, now at `version`.

    `steps[i]` brings a file of version `first + i` to `first + i + 1`, so there is one step for
    each version between `first` and `version`. `key` names the field holding the version.
    """

    path: Path
    version: int
    what: str  # how a warning names the file: "the saved reminders"
    steps: tuple[Step, ...] = field(default=())
    first: int = 1
    key: str = "version"
    max_bytes: int = MAX_BYTES

    def __post_init__(self) -> None:
        """Check there is one step for each version between `first` and `version`.

        Raises:
            ValueError: the steps do not bridge the versions.
        """
        needed = self.version - self.first
        if len(self.steps) != needed:
            msg = f"{self.path.name}: {needed} steps needed, {len(self.steps)} given"
            raise ValueError(msg)

    def read(self) -> dict[str, Any] | None:
        """Return the file's object at the current version, or None to start from the default.

        None when the file is missing; when it is not the owner's private regular file (left in
        place); and when it is damaged or of a newer version (set aside, so it is kept). Each but
        the missing file logs one warning.
        """
        try:
            return self.read_strict()
        except OSError as exc:  # a link, another user's, not private, unreadable
            log.warning("%s could not be read, so they start empty: %s", self.what, exc)
        except NewerStateError as exc:
            log.warning("%s could not be used, so they start empty: %s", self.what, exc)
            self.set_aside()
        return None

    def read_strict(self) -> dict[str, Any] | None:
        """Return the file's object at the current version; None when missing or damaged.

        A damaged file is set aside, with a warning. For a caller that must not replace a file it
        could not read, or one a newer Jarvis wrote, those pass through and the file stays: the
        `OSError` of `read_private` (a link, another user's file, one not private, unreadable)
        and `NewerStateError`.
        """
        try:
            text = self._text()
            return None if text is None else self.parse(text)
        except StateFileError as exc:
            log.warning("%s could not be used, so they start empty: %s", self.what, exc)
            self.set_aside()
            return None

    def _text(self) -> str | None:
        """Return the file's text, or None when it is missing.

        The size is checked before reading, so a huge file is never read in.

        Raises:
            StateFileError: the file is larger than `max_bytes`.
        """
        try:
            size = os.lstat(self.path).st_size
        except FileNotFoundError:
            return None
        if size > self.max_bytes:
            msg = f"{self.path.name} is larger than {self.max_bytes} bytes"
            raise StateFileError(msg)
        return read_private(self.path)

    def parse(self, text: str) -> dict[str, Any]:
        """Return the object in `text`, brought to the current version.

        Raises:
            StateFileError: `text` is too large, not a JSON object or of no known version, or a
                step failed on it.
            NewerStateError: `text` was written by a newer Jarvis.
        """
        if len(text) > self.max_bytes:
            msg = f"{self.path.name} is larger than {self.max_bytes} bytes"
            raise StateFileError(msg)
        try:
            loaded: object = json.loads(text)
        except (ValueError, RecursionError) as exc:
            msg = f"{self.path.name} is not JSON ({exc})"
            raise StateFileError(msg) from exc
        if not isinstance(loaded, dict):
            msg = f"{self.path.name} is not a JSON object"
            raise StateFileError(msg)
        data = cast("dict[str, Any]", loaded)
        found: object = data.get(self.key, self.first)
        if isinstance(found, bool) or not isinstance(found, int) or found < self.first:
            msg = f"{self.path.name} has no version Jarvis knows ({found!r})"
            raise StateFileError(msg)
        if found > self.version:
            msg = f"{self.path.name} was written by a newer Jarvis (version {found})"
            raise NewerStateError(msg)
        try:
            for step in self.steps[found - self.first :]:
                data = obj(step(data))
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            msg = f"{self.path.name} could not be brought up to version {self.version} ({exc})"
            raise StateFileError(msg) from exc
        data[self.key] = self.version
        return data

    def write(self, data: dict[str, Any], **dumps: Any) -> None:  # ruff: ignore[any-type] - json.dumps options
        """Write `data` with the current version, atomically and with mode 0600."""
        write_private(self.path, json.dumps({**data, self.key: self.version}, **dumps))

    def set_aside(self) -> Path | None:
        """Rename the file to `<name>.bad-<UTC time>`, keep the newest few such, and return it.

        None when it could not be moved (logged): the next write then replaces it.
        """
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        base = f"{self.path.name}{BAD_MARK}{stamp}"
        try:
            aside = self._link_aside(base)
            _narrow(aside)
            self.path.unlink()
        except OSError as exc:
            log.warning("%s could not be set aside: %s", self.what, exc)
            return None
        log.warning("%s were kept as %s", self.what, aside.name)
        self._prune()
        return aside

    def _link_aside(self, base: str) -> Path:
        """Link the file under `base`, or `base-2`, `base-3`… when that name is taken; return it.

        A link never replaces a name already there, so two files set aside in the same second
        are both kept.

        Raises:
            OSError: the link could not be made.
        """
        for n in range(1, 100):
            aside = self.path.with_name(base if n == 1 else f"{base}-{n}")
            try:
                os.link(self.path, aside, follow_symlinks=False)
            except FileExistsError:
                continue
            return aside
        msg = f"too many copies of {self.path.name} set aside this second"
        raise OSError(msg)

    def _prune(self) -> None:
        """Delete all but the newest `KEPT_BAD` set-aside copies of this file."""
        prefix = f"{self.path.name}{BAD_MARK}"
        kept = sorted(
            (p for p in self.path.parent.glob(f"{prefix}*") if p.name.startswith(prefix)),
            key=lambda p: p.name,
            reverse=True,
        )
        for old in kept[KEPT_BAD:]:
            try:
                old.unlink()
            except OSError as exc:
                log.warning("an old copy of %s could not be deleted: %s", self.what, exc)
