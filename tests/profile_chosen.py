"""The sandbox for a test of what runs in it, without the program that chooses it for the user."""

from jarvis import paths
from jarvis.secretfile import private_folder, read_private, write_private


def choose(profile: str) -> None:
    """Choose a profile. The sandbox has its two folders then, and the key of the model server.

    What the program does more than that is in `test_ctl_profile.py` and `test_ctl_switching.py`.
    """
    if profile == paths.SANDBOX:
        private_folder(paths.sandbox_config_dir())
        private_folder(paths.sandbox_state_dir())
        key = read_private(paths.live_state_dir() / "strata.env")
        if key is not None:
            write_private(paths.sandbox_state_dir() / "strata.env", key)
    write_private(paths.profile_file(), f"{profile}\n")
