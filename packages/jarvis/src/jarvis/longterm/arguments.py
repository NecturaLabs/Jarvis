"""`jarvisctl memory`'s arguments, apart from `jarvis.longterm.cli`, which runs them.

A command line adds them without loading the config or the memory store.
"""

import argparse

ACTIONS = ("list", "search", "forget", "correct")
DETAILS = (
    "With no action it lists the newest memories; `search WORDS` finds them by shared words, "
    "`forget ID...` deletes after asking, `correct ID TEXT` puts new words in place of a "
    "memory's (and `--topics` new words to find it by), and `--unused DAYS` lists what was "
    "neither saved, corrected nor used in that many days."
)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Add `jarvisctl memory`'s action, its values and options to `parser`."""
    parser.add_argument("action", nargs="?", choices=ACTIONS, default="list", help="what to do")
    parser.add_argument(
        "values", nargs="*", metavar="VALUE", help="words to search, or a number and new text"
    )
    parser.add_argument(
        "--unused", type=_days, metavar="DAYS", help="list what was not used in this many days"
    )
    parser.add_argument("--all", action="store_true", help="list every memory, not the newest")
    parser.add_argument("--yes", action="store_true", help="forget without asking")
    parser.add_argument(
        "--topics",
        metavar="WORDS",
        help="with correct: the words to find the memory by, separated by commas ('' for "
        "none); without it the memory keeps the ones it has",
    )


def _days(value: str) -> int:
    """Return `--unused`'s whole number of days, one or more.

    Raises:
        argparse.ArgumentTypeError: it is not a whole number of days, or less than one.
    """
    if not (value.isascii() and value.isdigit() and int(value) >= 1):
        msg = f"{value!r} is not a number of days, one or more"
        raise argparse.ArgumentTypeError(msg)
    return int(value)
