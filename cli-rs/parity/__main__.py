"""Compare two installed tester CLI executables without signing in."""

import argparse
import os
import subprocess
import sys
import zipfile
from pathlib import Path

from .cases import CASES
from .compare import compare


def main() -> int:
    """Run every named case or a requested subset."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python", type=Path, required=True, help="reference jarvis executable")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--rust", type=Path, help="candidate jarvis executable")
    group.add_argument("--self-check", action="store_true", help="use Python on both sides")
    parser.add_argument("--case", choices=CASES, action="append", help="repeat to select workflows")
    args = parser.parse_args()
    candidate = args.rust or args.python
    for executable in (args.python, candidate, Path("/usr/bin/bwrap")):
        if not executable.is_file() or not os.access(executable, os.X_OK):
            parser.error(f"unavailable executable: {executable}")
    if args.rust and args.python.samefile(args.rust):
        parser.error("identical executables require --self-check")
    label = "Python self-check" if args.self_check else "Python vs Rust"
    cases = args.case or list(CASES)
    failures = 0
    for name in cases:
        try:
            errors = compare(args.python, candidate, CASES[name])
        except (OSError, ValueError, zipfile.BadZipFile, subprocess.TimeoutExpired) as exc:
            print(f"{label} aborted in {name}: {exc}", file=sys.stderr)
            return 2
        failures += bool(errors)
        print(f"{label} {name}: {'FAIL' if errors else 'ok'}", flush=True)
        for error in errors:
            print(f"  {error}", file=sys.stderr)
    print(f"{label}: {failures} failed of {len(cases)} workflows")
    return int(bool(failures))


if __name__ == "__main__":
    sys.exit(main())
