"""Jarvis, a local always-on voice agent for Omarchy."""

from importlib.metadata import version

from jarvis.tester.build_info import TESTER_BUILD

__version__ = version("jarvis-tester" if TESTER_BUILD else "jarvis")
