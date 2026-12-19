"""Gateway-backed Spotify client and typed operations for the `jarvis` user CLI (ADR 0062).

Delegates all Spotify Web API calls to `/gateway/v1/spotify/*` using the computer's Bearer token,
sharing the account's existing Jarvis Web Spotify grant. No Spotify Client ID or tokens are ever
stored on the user's computer.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from jarvis.client.client import GatewayError, TokenSession, _extract_error, _json_object
from jarvis.operations import Operation, Result
from jarvis.policy import Origin

if TYPE_CHECKING:
    from collections.abc import Callable

_NO_ARGS: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {},
    "additionalProperties": False,
}
_SKIP_ARGS: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {"count": {"type": "integer", "minimum": 1, "maximum": 10}},
    "additionalProperties": False,
}
_QUERY: Final[dict[str, Any]] = {
    "type": "string",
    "minLength": 1,
    "maxLength": 120,
    "description": "What to search for: only the title when an artist is named",
}
_ARTIST: Final[dict[str, Any]] = {
    "type": "string",
    "maxLength": 120,
    "description": "Optional artist name",
}


@dataclass(frozen=True, slots=True)
class SpotifyStatus:
    """Whether the gateway has Spotify enabled and whether this account linked it."""

    configured: bool
    linked: bool


class GatewaySpotifyClient:
    """Calls `/gateway/v1/spotify/*` using the user's signed-in `TokenSession`."""

    def __init__(self, session: TokenSession) -> None:
        """Create a Spotify gateway client bound to `session`."""
        self.session = session

    def _call(self, method: str, path: str, *, json_body: object | None = None) -> dict[str, Any]:
        resp = self.session.request(method, path, json_body=json_body, timeout=30.0)
        if resp.is_error:
            code, message = _extract_error(resp)
            raise GatewayError(message, code=code, status=resp.status_code)
        return _json_object(resp)

    def status(self) -> SpotifyStatus:
        """Return whether Spotify is configured on the server and linked for this account."""
        data = self._call("GET", "/gateway/v1/spotify/status")
        return SpotifyStatus(
            configured=bool(data.get("configured")),
            linked=bool(data.get("linked")),
        )

    def connect(self) -> tuple[str, int]:
        """Request a one-time browser URL to connect Spotify to this account."""
        data = self._call("POST", "/gateway/v1/spotify/connect", json_body={})
        return str(data["url"]), int(data.get("expires_in", 600))

    def disconnect(self) -> None:
        """Disconnect this account's Spotify grant on the gateway."""
        self._call("POST", "/gateway/v1/spotify/disconnect", json_body={})

    def action(self, op: str, args: dict[str, Any]) -> Result:
        """Execute one typed Spotify operation on the gateway."""
        try:
            data = self._call(
                "POST", "/gateway/v1/spotify/action", json_body={"op": op, "args": args}
            )
        except GatewayError as exc:
            return Result(str(exc), ok=False)
        raw_origin = str(data.get("origin") or Origin.SPOTIFY.value)
        try:
            origin = Origin(raw_origin)
        except ValueError:
            origin = Origin.SPOTIFY
        return Result(str(data.get("text") or ""), ok=bool(data.get("ok", True)), origin=origin)


def _runner(client: GatewaySpotifyClient, op_name: str) -> Callable[[dict[str, Any]], Result]:
    def _run(args: dict[str, Any]) -> Result:
        return client.action(op_name, args)

    return _run


def spotify_operations(client: GatewaySpotifyClient) -> list[Operation]:
    """Return typed Spotify operations backed by `/gateway/v1/spotify/action`."""
    return [
        Operation(
            "spotify_play",
            "Play music on Spotify. For music by an artist use kind artist with the artist name "
            "in query. Use liked only for the user's liked songs.",
            {
                "type": "object",
                "properties": {
                    "query": _QUERY,
                    "kind": {
                        "type": "string",
                        "enum": ["track", "album", "artist", "playlist", "genre", "liked"],
                    },
                    "artist": _ARTIST,
                    "mine": {"type": "boolean"},
                },
                "required": ["kind"],
                "additionalProperties": False,
            },
            _runner(client, "spotify_play"),
        ),
        Operation(
            "spotify_pause", "Pause Spotify playback.", _NO_ARGS, _runner(client, "spotify_pause")
        ),
        Operation(
            "spotify_resume",
            "Resume Spotify playback, or move it to another Spotify device by name.",
            {
                "type": "object",
                "properties": {"device": {"type": "string", "maxLength": 60}},
                "additionalProperties": False,
            },
            _runner(client, "spotify_resume"),
        ),
        Operation(
            "spotify_seek",
            "Jump within the current Spotify track: to_s (seconds) or by_s (relative seconds).",
            {
                "type": "object",
                "properties": {
                    "to_s": {"type": "integer", "minimum": 0, "maximum": 21600},
                    "by_s": {"type": "integer", "minimum": -3600, "maximum": 3600},
                },
                "additionalProperties": False,
            },
            _runner(client, "spotify_seek"),
        ),
        Operation(
            "spotify_next",
            "Skip to the next Spotify track.",
            _SKIP_ARGS,
            _runner(client, "spotify_next"),
        ),
        Operation(
            "spotify_previous",
            "Go back to the previous Spotify track.",
            _SKIP_ARGS,
            _runner(client, "spotify_previous"),
        ),
        Operation(
            "spotify_set_volume",
            "Set Spotify playback volume to a percentage (0-100).",
            {
                "type": "object",
                "properties": {"percent": {"type": "integer", "minimum": 0, "maximum": 100}},
                "required": ["percent"],
                "additionalProperties": False,
            },
            _runner(client, "spotify_set_volume"),
        ),
        Operation(
            "spotify_change_volume",
            "Adjust Spotify playback volume up (positive) or down (negative).",
            {
                "type": "object",
                "properties": {"delta": {"type": "integer", "minimum": -100, "maximum": 100}},
                "required": ["delta"],
                "additionalProperties": False,
            },
            _runner(client, "spotify_change_volume"),
        ),
        Operation(
            "spotify_shuffle",
            "Turn Spotify shuffle on or off.",
            {
                "type": "object",
                "properties": {"on": {"type": "boolean"}},
                "required": ["on"],
                "additionalProperties": False,
            },
            _runner(client, "spotify_shuffle"),
        ),
        Operation(
            "spotify_repeat",
            "Set Spotify repeat mode: off, track, or context.",
            {
                "type": "object",
                "properties": {"mode": {"type": "string", "enum": ["off", "track", "context"]}},
                "required": ["mode"],
                "additionalProperties": False,
            },
            _runner(client, "spotify_repeat"),
        ),
        Operation(
            "spotify_queue",
            "Add one or more songs to the Spotify play queue.",
            {
                "type": "object",
                "properties": {
                    "query": _QUERY,
                    "artist": _ARTIST,
                    "count": {"type": "integer", "minimum": 1, "maximum": 10},
                    "random_order": {"type": "boolean"},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            _runner(client, "spotify_queue"),
        ),
        Operation(
            "spotify_like",
            "Save the currently playing track to the user's Spotify library.",
            _NO_ARGS,
            _runner(client, "spotify_like"),
        ),
        Operation(
            "spotify_playlists",
            "List the user's Spotify playlists by name and size.",
            _NO_ARGS,
            _runner(client, "spotify_playlists"),
            side_effect=False,
        ),
        Operation(
            "spotify_now_playing",
            (
                "Show what is currently playing on Spotify; "
                "set more=true for device, queue, and volume."
            ),
            {
                "type": "object",
                "properties": {"more": {"type": "boolean"}},
                "additionalProperties": False,
            },
            _runner(client, "spotify_now_playing"),
            side_effect=False,
        ),
    ]
