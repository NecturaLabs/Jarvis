"""Public entry point for the gateway client."""

from jarvis.cli.entry import main
from jarvis.cli.parser import build_parser

__all__ = ["build_parser", "main"]
