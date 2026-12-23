"""Run the tests of Jarvis Web's requests with the turn in Rust, unchanged.

    export JARVIS_ENGINE_PROGRAM=…/jarvis-engine PYTHONPATH=tests
    uv run pytest -p turn_plugin tests/test_webchat_engine_server.py

Each request that a test has an `EngineSandbox` answer is then answered by the program of
`turn_program.py`.
"""

import turn_program

from jarvis_host.webchat.engine import EngineSandbox


def pytest_configure() -> None:
    """Put the program in the place of Python's turn."""
    EngineSandbox.reply = turn_program.reply
