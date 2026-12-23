"""What only Python can tell `jarvisctl doctor`, a Rust program (`host-rs/ctl/src/doctor/`).

`python -P -m jarvis_host.doctorfacts '{"wake": ["/a.onnx"], "plugins": true}'` prints one line of
JSON with an answer for each thing it was asked and nothing else:

- `wake`: the wake word models of these files that do not load, each with the reason. ONNX Runtime
  loads them as the voice service would.
- `plugins`: the notes on the plugins. `pluginsync` reads them, which is Python.
- `server`: the check of a model server on another computer, or of one that other computers use:
  whether it is right, what is said of it, and how to mend it. `wait` in the question gives it time
  to start.
- `state`: the state of the model server on this computer, or null, at an address that the Rust
  program cannot ask. `wait` as above.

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
    if asked.get("plugins"):
        from jarvis_host import pluginsync  # ruff: ignore[import-outside-top-level] - as above
        from jarvis_host.cli import doctor  # ruff: ignore[import-outside-top-level] - as above

        answers["plugins"] = pluginsync.doctor_notes(doctor.load_config(), doctor.launch_for_update)
    if server := asked.get("server"):
        from jarvis_host.cli import doctor  # ruff: ignore[import-outside-top-level] - as above

        answers["server"] = doctor.far_server_check(doctor.load_config(), wait=server == "wait")
    if state := asked.get("state"):
        from jarvis_host.cli import doctor  # ruff: ignore[import-outside-top-level] - as above

        answers["state"] = doctor.waited_status(doctor.load_config(), wait=state == "wait")
    return answers


def main() -> int:
    """Answer what the first argument asks, on one line."""
    paths.activate()
    profiles.start_process()
    cliout.emit(told(obj(json.loads(sys.argv[1]))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
