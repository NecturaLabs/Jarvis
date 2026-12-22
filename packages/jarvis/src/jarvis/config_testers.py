"""`[testers]` configuration: tier token limits and gateway caps (ADR 0061)."""

from pathlib import Path
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field

_LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})


def normalize_server_url(raw: str) -> str:
    """Validate and normalize a gateway server origin (HTTPS, or loopback HTTP for testing).

    Raises:
        ValueError: the URL is malformed, uses non-HTTPS for a remote host, or carries userinfo.
    """
    cleaned = raw.strip().rstrip("/")
    parts = urlsplit(cleaned)
    host = (parts.hostname or "").lower()
    if not host or "@" in parts.netloc or parts.query or parts.fragment:
        msg = "Use the server's https:// address."
        raise ValueError(msg)
    if not (parts.scheme == "https" or (parts.scheme == "http" and host in _LOOPBACK)):
        msg = "Use an https:// server address (plain http:// is allowed only for localhost)."
        raise ValueError(msg)
    path = parts.path.rstrip("/")
    return f"{parts.scheme}://{parts.netloc.lower()}{path}"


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
