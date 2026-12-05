"""Keep admitted web addresses across isolated turns without trusting conversation text."""

import re
from collections import deque
from dataclasses import dataclass, field
from typing import Annotated, Self
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from jarvis.pictures import Picture
from jarvis.web.ops import REMEMBERED, Found

MAX_STATE = 32_768
MAX_URL = 2_048
_MAX_NUMBER = 2**53 - 1
_SHA256 = re.compile(r"[a-f0-9]{64}")
_HOST = re.compile(r"[A-Za-z0-9.:-]{1,253}")
_Number = Annotated[int, Field(ge=1, le=_MAX_NUMBER)]
_URL = Annotated[str, Field(min_length=1, max_length=MAX_URL)]


def _web_url(url: str) -> bool:
    if len(url) > MAX_URL or any(c.isspace() or c < " " for c in url):
        return False
    try:
        url.encode()
        parsed = urlsplit(url)
        return (
            parsed.scheme in {"http", "https"}
            and bool(parsed.hostname)
            and parsed.username is None
            and parsed.port in {None, 80, 443}
        )
    except ValueError:
        return False


class _Snapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    last: Annotated[int, Field(ge=0, le=_MAX_NUMBER)]
    results: Annotated[list[tuple[_Number, _URL]], Field(max_length=REMEMBERED)]
    owner_hashes: Annotated[list[str], Field(max_length=REMEMBERED)]
    blocked: Annotated[list[str], Field(max_length=REMEMBERED)]
    unreadable: Annotated[list[_URL], Field(max_length=REMEMBERED)]

    @model_validator(mode="after")
    def _validate_links(self) -> Self:
        if any(
            number > self.last or (i > 0 and number <= self.results[i - 1][0]) or not _web_url(url)
            for i, (number, url) in enumerate(self.results)
        ):
            msg = "Invalid search result."
            raise ValueError(msg)
        if any(not _SHA256.fullmatch(value) for value in self.owner_hashes) or any(
            not _HOST.fullmatch(value) for value in self.blocked
        ):
            msg = "Invalid remembered address."
            raise ValueError(msg)
        if not set(self.unreadable) <= {url for _, url in self.results}:
            msg = "Unknown unreadable result."
            raise ValueError(msg)
        return self


@dataclass(slots=True)
class WebTurn:
    """Trusted link state, audience prompt, and shown pictures for one browser turn."""

    previous: str = ""
    current: str | None = None
    web_owner: bool = False  # wording only; never part of the persisted link state
    images: list[Picture] = field(default_factory=list[Picture])


def _parse(raw: object) -> _Snapshot | None:
    if not isinstance(raw, str) or not raw or len(raw) > MAX_STATE:
        return None
    try:
        if len(raw.encode()) > MAX_STATE:
            return None
        return _Snapshot.model_validate_json(raw)
    except ValidationError, UnicodeEncodeError:
        return None


def clean_web_state(raw: object) -> str | None:
    """Keep only a bounded, valid worker snapshot; never infer links from reply text."""
    state = _parse(raw)
    return state.model_dump_json() if state is not None else None


def restore_web_state(raw: str) -> Found:
    """Restore only server-held admissions, not replies, snippets or cached pages."""
    owner_hashes = deque[str](maxlen=REMEMBERED)
    found = Found(owner_url_hashes=owner_hashes)
    state = _parse(raw)
    if state is not None:
        found.listed.last = state.last
        found.listed.items.update(state.results)
        found.urls.extend(dict.fromkeys(url for _, url in state.results))
        owner_hashes.extend(state.owner_hashes)
        found.blocked.extend(state.blocked)
        found.unreadable.extend(state.unreadable)
    return found


def snapshot_web_state(found: Found) -> str:
    """Serialize successful search admissions and hashes of admitted user URLs."""
    with found.lock:
        results = [(number, url) for number, url in found.listed.items.items() if _web_url(url)]
        owner_hashes = list(found.owner_url_hashes or ())
        blocked = [host for host in found.blocked if _HOST.fullmatch(host)]
        unreadable = set(found.unreadable)
        last = found.listed.last
    while True:
        state = _Snapshot(
            last=last,
            results=results,
            owner_hashes=owner_hashes,
            blocked=blocked,
            unreadable=sorted(unreadable.intersection(url for _, url in results)),
        ).model_dump_json()
        if len(state.encode()) <= MAX_STATE:
            return state
        results.pop(0)
