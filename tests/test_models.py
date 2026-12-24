"""The table of known model files and the hashing that checks a file against it."""

import hashlib
import re
from typing import TYPE_CHECKING

from jarvis_host import models

if TYPE_CHECKING:
    from pathlib import Path


SHA256 = re.compile(r"^[0-9a-f]{64}$")


def test_every_known_release_is_well_formed_and_unique() -> None:
    table = models.KNOWN_MODELS

    assert table
    assert all(SHA256.match(m.sha256) for m in table)
    assert all(m.project and m.version and m.licence for m in table)
    assert len({m.sha256 for m in table}) == len(table)
    assert len({(m.role, m.version) for m in table}) == len(table)


def test_the_wake_word_release_is_pinned() -> None:
    wake = [m for m in models.KNOWN_MODELS if m.role == "wake"]

    assert [(m.project, m.version, m.licence) for m in wake] == [
        ("LiveKit hey_jarvis", "2.1.3", "Apache-2.0")
    ]
    assert wake[0].sha256 == "8b554c50809888ac14f67fa21acc3bd85e58f5678ee4f2be5d0041f9a2e62843"


def test_the_digest_matches_hashlib(tmp_path: Path) -> None:
    path = tmp_path / "f.bin"
    path.write_bytes(b"some model bytes")

    assert models.sha256_file(path) == hashlib.sha256(b"some model bytes").hexdigest()


def test_a_file_is_hashed_in_chunks(tmp_path: Path) -> None:
    data = bytes(range(256)) * 41
    path = tmp_path / "f.bin"
    path.write_bytes(data)

    assert models.sha256_file(path, chunk_size=7) == hashlib.sha256(data).hexdigest()
