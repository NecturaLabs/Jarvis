"""The model files Jarvis loads and the upstream releases their sha256 digests are pinned to.

`jarvisctl doctor` hashes each file it locates and looks the digest up in `contracts/models.json`,
which this reads. A digest is listed only when it was confirmed against the upstream release itself;
a file that matches nothing is not an error (a newer release, a different build), only a note. A
release `tools/get_models.py` fetches also names its size and where it goes in `data_dir`; the tool
holds where it is published.
"""

import hashlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from jarvis import contract

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

CHUNK_SIZE = 1 << 20


@dataclass(frozen=True, slots=True)
class KnownModel:
    """One file of one upstream release."""

    role: str  # which file it is: wake, vad, kokoro-model, kokoro-voices, vision, soulx-*
    project: str
    version: str  # the release's version or tag
    sha256: str
    licence: str  # SPDX identifier
    size: int = 0  # its size in bytes, for a release `tools/get_models.py` fetches
    file: str = ""  # where it goes under `data_dir`, for a release that tool fetches
    url: str = ""  # set by that tool from its own table (`get_models.URLS`), never here


@dataclass(frozen=True, slots=True)
class Verdict:
    """The digest of a local file and the release it matches, if any."""

    digest: str
    known: KnownModel | None


_LISTED: Final[dict[str, Any]] = contract.models()
KNOWN_MODELS: tuple[KnownModel, ...] = tuple(
    KnownModel(**{"sha256": contract.LIMITS["speech_detector"]["sha256"]} | known)
    for known in _LISTED["known"]
)


@dataclass(frozen=True, slots=True)
class RunnerFile:
    """One file of SoulX-Singer's runner bundle: its name in the bundle, its size and sha256."""

    name: str
    size: int
    sha256: str


# SoulX-Singer's model, `soulx-singer-q8_0.gguf` (the `soulx-model` release above), in bytes.
SOULX_MODEL_BYTES: Final[int] = _LISTED["singer"]["model_bytes"]
# Every file `tools/get_singer.py` takes from the audio.cpp v0.9.6 release
# audio-v0.9.6-bin-ubuntu-x64-vulkan-portable.tar.gz (the `soulx-binary` release above): the runner,
# its libraries and its licence, each read from the archive itself. Jarvis starts the runner only
# while all of them are in place as these files (`jarvis_host.sing.soulx.verify`).
SOULX_RUNNER: tuple[RunnerFile, ...] = tuple(
    RunnerFile(**file) for file in _LISTED["singer"]["files"]
)


def sha256_file(path: Path, chunk_size: int = CHUNK_SIZE) -> str:
    """Return the file's sha256 as lowercase hex, reading it in chunks."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


def verify(role: str, path: Path, table: Sequence[KnownModel] | None = None) -> Verdict:
    """Hash `path` and return the release of that role it matches (None: not a known release)."""
    digest = sha256_file(path)
    known = next(
        (
            m
            for m in (KNOWN_MODELS if table is None else table)
            if m.role == role and m.sha256 == digest
        ),
        None,
    )
    return Verdict(digest, known)
