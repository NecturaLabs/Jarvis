"""The model server's key, as a test needs it."""

import json
from typing import TYPE_CHECKING

from jarvis.paths import remote_strata_key_file, strata_key_file
from jarvis.secretfile import KEY_VARIABLE, write_private

if TYPE_CHECKING:
    from jarvis.config import Config

KEY = "a-key-of-the-tests"


def make_key() -> str:
    """Give Jarvis the key of a model server on this computer, and return it."""
    write_private(strata_key_file(), f"{KEY_VARIABLE}={KEY}\n")
    return KEY


def make_remote_key(cfg: Config, key: str) -> None:
    """Keep the key of the model server that `cfg` names on another computer, as setup does."""
    kept = {"url": cfg.model_base_url(), "key": key}
    write_private(remote_strata_key_file(), json.dumps(kept) + "\n")
