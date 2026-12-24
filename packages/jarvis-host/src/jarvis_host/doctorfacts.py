"""What only Python can tell `jarvisctl doctor`, a Rust program (`host-rs/ctl/src/doctor/`).

`python -P -m jarvis_host.doctorfacts '{"wake": ["/a.onnx"]}'` prints one line of JSON:
under `wake`, the wake word models of these files that do not load, each with the reason. ONNX
Runtime loads them as the voice service would.

It starts nothing, and no model but those small ones is loaded.
"""

import json
import sys
from pathlib import Path
from typing import Any

from jarvis import cliout, profiles
from jarvis.jsonutil import obj
from jarvis_host import paths


def told(asked: dict[str, Any]) -> dict[str, object]:
    """Return the answers to what is `asked`."""
    answers: dict[str, object] = {}
    if wake := asked.get("wake"):
        from jarvis_host.audio import wake_load_errors  # ruff: ignore[import-outside-top-level] - loads NumPy and ONNX Runtime, only when it is asked

        errors = wake_load_errors([Path(path) for path in wake])
        answers["wake"] = {str(path): why for path, why in errors.items()}
    return answers


def main() -> int:
    """Answer what the first argument asks, on one line."""
    paths.activate()
    profiles.start_process()
    cliout.emit(told(obj(json.loads(sys.argv[1]))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
