"""Owner Linux/Omarchy host package for Jarvis (`jarvisctl`)."""

import os

from jarvis import __version__ as __version__

# Microsoft's ONNX Runtime (speech, voices, wake words) otherwise queues usage events and uploads
# them. It reads this as it loads, so it is set before any module of this package can load it.
os.environ["ORT_DISABLE_TELEMETRY"] = "1"  # ruff: ignore[non-empty-init-module]
