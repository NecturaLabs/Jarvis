"""Export the public CLI help at 80 columns for the standalone native client."""

import argparse
import json
import os
from unittest.mock import patch

from pydantic.version import version_short

from jarvis import config
from jarvis.cli.parser import REMOVED_CHAT_TIP, build_parser
from jarvis.client.gate import YOLO_WARNING


def capture() -> str:
    """Return the parser's own usage, options and subcommand order."""
    with patch.dict(os.environ, {"COLUMNS": "80", "NO_COLOR": "1", "TERM": "dumb"}):
        parser = build_parser()
        commands = next(
            action.choices
            for action in parser._actions  # ruff: ignore[private-member-access] - argparse has no public subparser iterator
            if isinstance(action, argparse._SubParsersAction)  # ruff: ignore[private-member-access]
        )
        help_text = {key: sub.format_help() for key, sub in {"": parser, **commands}.items()}
    return (
        json.dumps(
            {
                "commands": list(commands),
                "config_fields": list(config.Config.model_fields),
                "client_fields": list(config.ClientConfig.model_fields),
                "validation_url": f"https://errors.pydantic.dev/{version_short()}/v/",
                "help": help_text,
                "migration": REMOVED_CHAT_TIP,
                "yolo_warning": YOLO_WARNING,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    )


if __name__ == "__main__":
    print(capture(), end="")
