"""`jarvisctl speech`: the process that holds the speech models (`jarvis_host.speechproc`)."""

import signal
import sys
from typing import TYPE_CHECKING

from jarvis_host.logsetup import log_start, setup_logging
from jarvis_host.settingscheck import compare_in_background

if TYPE_CHECKING:
    import argparse


def cmd_speech(_args: argparse.Namespace) -> int:
    """Serve speech until stopped; a second speech process refuses to start."""
    from jarvis_host.speechproc.server import SpeechProcess  # ruff: ignore[import-outside-top-level] - loads numpy and ONNX Runtime, which most commands never need

    setup_logging("speech")
    log_start()
    compare_in_background()
    process = SpeechProcess()
    try:
        process.start()
    except OSError as exc:
        print(f"jarvis: the speech process cannot start: {exc}", file=sys.stderr)
        return 2

    def stop(_signum: int, _frame: object) -> None:
        process.close()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    process.serve()
    return 0
