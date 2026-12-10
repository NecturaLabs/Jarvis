"""Spotify failures, told to the model as an operation's failure.

Words that Spotify wrote (error messages, names) are untrusted: an error built from them carries
`origin=Origin.SPOTIFY`; Jarvis's own fixed sentences keep the default trusted origin.
"""

from jarvis.operations import OperationError
from jarvis.policy import Origin

LOGIN_AGAIN = "Tell the owner Spotify needs them to log in again."


class SpotifyError(OperationError):
    """Spotify refused or failed a request.

    `status` and `reason` are Spotify's HTTP status and error reason when it answered, so a caller
    can tell "already paused" from "not allowed" without reading the message.
    """

    def __init__(
        self,
        message: str,
        *,
        origin: Origin = Origin.TOOL_STATUS,
        status: int | None = None,
        reason: str = "",
    ) -> None:
        """Keep the message, the origin of its words and Spotify's status and reason."""
        super().__init__(message, origin=origin)
        self.status = status
        self.reason = reason


class NoDeviceError(SpotifyError):
    """No Spotify player is available to play on."""


class SpotifyAuthError(SpotifyError):
    """Login or token refresh failed."""


class SpotifyLoginExpired(  # ruff: ignore[exception-class-without-error-suffix] - the name callers use
    SpotifyAuthError
):
    """Spotify no longer accepts the stored login; the owner must log in again."""
