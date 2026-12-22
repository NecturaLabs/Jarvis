"""`[testers]` configuration: tier token limits and gateway caps (ADR 0061)."""

import re
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field

from jarvis import contract

_LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})
_PTT_KEY = re.compile(r"^[a-z0-9-]{1,24}$")


def normalize_server_url(raw: str) -> str:
    """Validate and normalize a gateway server origin (HTTPS, or loopback HTTP for testing).

    Raises:
        ValueError: the URL is malformed, uses non-HTTPS for a remote host, or carries userinfo.
    """
    bad = contract.TEXTS["server_address"]["bad"]
    cleaned = raw.strip().rstrip("/")
    scheme, found, rest = cleaned.partition("://")
    authority, slash, path = rest.partition("/")
    steps = {step.lower().replace("%2e", ".") for step in path.split("/")}
    if (
        not found
        or not authority
        or any(char in authority for char in "@%")
        or any(char in "?#\\" or char.isspace() or not char.isprintable() for char in cleaned)
        or {".", ".."} & steps
    ):
        raise ValueError(bad)
    scheme, authority = scheme.lower(), authority.lower()
    try:
        parts = urlsplit(f"{scheme}://{authority}")
        host, _port = parts.hostname, parts.port
    except ValueError as exc:  # a port or an IPv6 address that is none
        raise ValueError(bad) from exc
    if not host:
        raise ValueError(bad)
    if scheme != "https" and not (scheme == "http" and host in _LOOPBACK):
        raise ValueError(contract.TEXTS["server_address"]["insecure"])
    return f"{scheme}://{authority}{slash}{path}"


def check_client_temp_dir(value: str) -> str:
    """Validate optional `[client] temp_dir`: empty or an absolute path without NUL bytes.

    Raises:
        ValueError: the path is relative or contains NUL bytes.
    """
    cleaned = value.strip()
    if not cleaned:
        return ""
    if "\0" in cleaned or not Path(cleaned).is_absolute():
        msg = "client.temp_dir must be an absolute path"
        raise ValueError(msg)
    return cleaned


def check_ptt_key(value: str) -> str:
    """Validate `[client] ptt_key`, the key that starts and stops push to talk.

    Raises:
        ValueError: it is not the name of one key.
    """
    cleaned = value.strip().lower()
    if not _PTT_KEY.fullmatch(cleaned):
        msg = "client.ptt_key must be a prompt_toolkit key name like 'c-g' or 'f4'"
        raise ValueError(msg)
    return cleaned


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class TierLimits(_Section):
    """One tier's usage limits, in tokens; unset is no limit for that window (ADR 0061)."""

    five_hours: int | None = Field(default=None, ge=1)
    week: int | None = Field(default=None, ge=1)


class TestersConfig(_Section):
    """What a tester account may use through the web chat's gateway and web chat (ADR 0061).

    Each account has a tier: T0 has no limit (the owner's account is T0), T1 is the default.
    Tokens are those Strata reports, prompt and reply together; a prompt token Strata read from
    its cache counts as `cached_weight` of one. `warn_at` is the share of a limit at which the CLI
    and the web chat warn. `reply_tokens` caps what one gateway call may write.
    """

    t1: TierLimits = Field(
        default_factory=lambda: TierLimits(five_hours=1_000_000, week=12_000_000)
    )
    t2: TierLimits = Field(
        default_factory=lambda: TierLimits(five_hours=5_000_000, week=60_000_000)
    )
    t3: TierLimits = Field(default_factory=lambda: TierLimits(week=120_000_000))
    reply_tokens: int = Field(default=32768, ge=256, le=262144)
    warn_at: float = Field(default=0.8, gt=0, lt=1)
    cached_weight: float = Field(default=0.1, ge=0, le=1)
    upload_bytes_per_hour: int = Field(default=2_000_000_000, ge=1)
    download_bytes_per_hour: int = Field(default=10_000_000_000, ge=1)
