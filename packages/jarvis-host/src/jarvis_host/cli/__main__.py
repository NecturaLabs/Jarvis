"""`python -m jarvis_host.cli`: how `jarvisctl` starts Python's commands."""

import sys

from jarvis_host.cli.start import main

if __name__ == "__main__":
    sys.exit(main())
