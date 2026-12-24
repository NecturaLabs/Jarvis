"""What `jarvisctl` gives the model server, as its own library writes it.

A test that uses it needs `host-rs/services/examples/served.rs` built:
`JARVIS_SERVED_PROGRAM=<host-rs target>/release/examples/served`.
"""

import os
import subprocess
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

SERVED = os.environ.get("JARVIS_SERVED_PROGRAM", "")


def served(mode: str, what: str, python: Path | str = "") -> str:
    """Write the `profile` or the `unit` of a mode into the user's folders, or `show` the profile.

    `python` is the one of the Jarvis whose unit it is, by default the one that runs.
    """
    assert SERVED, "JARVIS_SERVED_PROGRAM names the built example"
    done = subprocess.run(
        [SERVED, python or sys.executable, mode, what],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout
