"""Keep admitted web addresses across isolated turns without trusting conversation text."""

import re
from dataclasses import dataclass, field
from typing import Annotated, Any, Self
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from jarvis.pictures import Picture
from jarvis_host.web.ops import REMEMBERED, Found
from jarvis_host.web.outgoing import Given
from jarvis_host.web.searxng import MAX_TITLE as MAX_IMAGE_TITLE
from jarvis_host.web.searxng import ImageHit
from jarvis_host.webchat.steps import StepTrace

MAX_STATE = 32_768
MAX_URL = 2_048
MAX_POST_HEAD = 200
MAX_GIVEN = 120  # addresses given in a chat that are kept with it, as digests
_MAX_DIMENSION = 100_000
_MAX_NUMBER = 2**53 - 1
_SHA256 = re.compile(r"[a-f0-9]{64}")
_HOST = re.compile(r"[A-Za-z0-9.:-]{1,253}")
_GIVEN = re.compile(r"[a-f0-9]{32}")
_POST_ID = re.compile(r"[a-z0-9]{1,12}")
_IMAGE_ID = re.compile(r"i([1-9][0-9]{0,9})")  # as `Found.remember_image` names them
_Number = Annotated[int, Field(ge=1, le=_MAX_NUMBER)]
_URL = Annotated[str, Field(min_length=1, max_length=MAX_URL)]
_PostId = Annotated[str, Field(min_length=1, max_length=12)]
_Head = Annotated[str, Field(min_length=1, max_length=MAX_POST_HEAD)]
_ImageTitle = Annotated[str, Field(max_length=MAX_IMAGE_TITLE)]
_OptURL = Annotated[str, Field(max_length=MAX_URL)]
_Dim = Annotated[int, Field(ge=0, le=_MAX_DIMENSION)]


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


class _ImageEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: Annotated[str, Field(min_length=2, max_length=11)]
    title: _ImageTitle
    image_url: _URL
    page_url: _OptURL = ""
    width: _Dim = 0
    height: _Dim = 0
    thumbnail_url: _OptURL = ""


def _valid_image(entry: _ImageEntry, image_number: int, seen: set[str]) -> bool:
    matched = _IMAGE_ID.fullmatch(entry.id)
    if matched is None or int(matched[1]) > image_number or entry.id in seen:
        return False
    if not all(c.isprintable() for c in entry.title) or not _web_url(entry.image_url):
        return False
    return (not entry.page_url or _web_url(entry.page_url)) and (
        not entry.thumbnail_url or _web_url(entry.thumbnail_url)
    )


class _Snapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    last: Annotated[int, Field(ge=0, le=_MAX_NUMBER)]
    results: Annotated[list[tuple[_Number, _URL]], Field(max_length=REMEMBERED)]
    # Snapshots older than any-address reads carried hashes of addresses the owner wrote: read
    # and ignored, never written.
    owner_hashes: Annotated[list[str], Field(max_length=REMEMBERED)] = Field(
        default_factory=list, exclude=True
    )
    blocked: Annotated[list[str], Field(max_length=REMEMBERED)]
    unreadable: Annotated[list[_URL], Field(max_length=REMEMBERED)]
    post_last: Annotated[int, Field(ge=0, le=_MAX_NUMBER)] = 0
    posts: Annotated[list[tuple[_Number, _PostId]], Field(max_length=REMEMBERED)] = Field(
        default_factory=list
    )
    post_heads: Annotated[list[tuple[_PostId, _Head]], Field(max_length=REMEMBERED)] = Field(
        default_factory=list
    )
    image_number: Annotated[int, Field(ge=0, le=_MAX_NUMBER)] = 0
    images: Annotated[list[_ImageEntry], Field(max_length=REMEMBERED)] = Field(default_factory=list)
    given: Annotated[list[str], Field(max_length=MAX_GIVEN)] = Field(default_factory=list)
    web: bool = False  # whether text of the web is in the chat

    @model_validator(mode="after")
    def _validate_links(self) -> Self:
        if any(
            number > self.last or (i > 0 and number <= self.results[i - 1][0]) or not _web_url(url)
            for i, (number, url) in enumerate(self.results)
        ):
            msg = "Invalid search result."
            raise ValueError(msg)
        if (
            any(not _SHA256.fullmatch(value) for value in self.owner_hashes)
            or any(not _HOST.fullmatch(value) for value in self.blocked)
            or any(not _GIVEN.fullmatch(value) for value in self.given)
        ):
            msg = "Invalid remembered address."
            raise ValueError(msg)
        if not set(self.unreadable) <= {url for _, url in self.results}:
            msg = "Unknown unreadable result."
            raise ValueError(msg)
        if any(
            number > self.post_last
            or (i > 0 and number <= self.posts[i - 1][0])
            or not _POST_ID.fullmatch(post_id)
            for i, (number, post_id) in enumerate(self.posts)
        ):
            msg = "Invalid Reddit post result."
            raise ValueError(msg)
        known_posts = {post_id for _, post_id in self.posts}
        if any(
            post_id not in known_posts or not all(c.isprintable() for c in head)
            for post_id, head in self.post_heads
        ):
            msg = "Invalid Reddit post heading."
            raise ValueError(msg)
        seen_images: set[str] = set()
        for entry in self.images:
            if not _valid_image(entry, self.image_number, seen_images):
                msg = "Invalid image result."
                raise ValueError(msg)
            seen_images.add(entry.id)
        return self


@dataclass(slots=True)
class WebTurn:
    """Trusted link state, audience prompt, and shown pictures for one browser turn."""

    previous: str = ""
    run_id: str = ""
    recovering: bool = False
    current: str | None = None
    # The profile is the owner's: what it sends to the web is not judged (ADR 0079). Never part of
    # the persisted link state.
    web_owner: bool = False
    mode: str = "normal"  # Read legacy mode records without switching.
    images: list[Picture] = field(default_factory=list[Picture])
    steps: StepTrace = field(default_factory=StepTrace)
    todos: list[dict[str, str]] | None = None  # the list it ends with; None when it wrote none
    memory: dict[str, Any] | None = None  # the turn the worker kept (`turn_memory`)
    prior_summary: dict[str, Any] | None = None  # persisted cross-turn summary loaded before turn
    summary: dict[str, Any] | None = None  # updated cross-turn summary from the worker
    sites: list[dict[str, object]] = field(default_factory=list)
    chat_site: str = ""  # the address of the site that the chat's latest replies delivered
    chat_went_on: bool = False  # it changed something after that
    site: dict[str, object] = field(default_factory=dict)
    site_change: dict[str, object] = field(default_factory=dict)
    site_begun: bool = False  # it had begun to change a site when a restart cut it
    changed: str = ""  # the whole reply that says of a site that it was changed: a stop keeps it
    partial: str = ""  # the reply as far as it was written: kept when the request is stopped
    # The run's last checkpoint, and the last step it covers: what a stopped request had read.
    checkpoint: dict[str, object] | None = None
    covered: int = 0
    work: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])  # what it had read
    given: Given = field(default_factory=Given)  # by what it read beside the tools
    remembers: bool = False  # the chat before the request, or its pictures, held outside text

    def gave(self, text: str) -> None:
        """Remember the addresses in what a file or a command of the turn gave."""
        found = restore_web_state(self.current if self.current is not None else self.previous)
        self.given.web = found.given.web
        self.given.from_work(text)

    def state(self, words: str) -> str | None:
        """Return the link state to keep with the chat, with the addresses the turn was given.

        They stand in the user's words, or in what its files and commands gave (`given`), also
        where the turn called no tool that opens one, or was stopped. None changes nothing.
        """
        found = restore_web_state(self.current if self.current is not None else self.previous)
        given = found.given.newest(MAX_GIVEN)
        found.given.restore(self.given.newest(MAX_GIVEN))
        found.given.read(words)
        return self.current if found.given.newest(MAX_GIVEN) == given else snapshot_web_state(found)

    def checkpointed(self, snapshot: dict[str, object]) -> None:
        """Keep the run's newest checkpoint, which covers every step reported so far."""
        self.checkpoint = snapshot
        self.covered = max(self.steps.rows, default=0)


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
    """Restore what searches listed, not replies, snippets or cached pages."""
    found = Found()
    state = _parse(raw)
    if state is not None:
        found.listed.last = state.last
        found.listed.items.update(state.results)
        found.urls.extend(dict.fromkeys(url for _, url in state.results))
        found.given.restore(state.given)
        found.given.web = state.web
        found.blocked.extend(state.blocked)
        found.unreadable.extend(state.unreadable)
        found.listed_posts.last = state.post_last
        found.listed_posts.items.update(state.posts)
        found.posts.extend(dict.fromkeys(post_id for _, post_id in state.posts))
        found.post_heads.update(state.post_heads)
        found.image_number = state.image_number
        for entry in state.images:
            found.images[entry.id] = ImageHit(
                entry.title,
                entry.image_url,
                entry.page_url,
                entry.width,
                entry.height,
                entry.thumbnail_url,
            )
    return found


def _clean_text(text: str, limit: int) -> str:
    return "".join(c for c in text if c.isprintable())[:limit]


def snapshot_web_state(found: Found) -> str:
    """Serialize what searches listed: results, Reddit threads and pictures."""
    with found.lock:
        results = [(number, url) for number, url in found.listed.items.items() if _web_url(url)]
        blocked = [host for host in found.blocked if _HOST.fullmatch(host)]
        unreadable = set(found.unreadable)
        last = found.listed.last
        posts = [
            (number, post_id)
            for number, post_id in found.listed_posts.items.items()
            if _POST_ID.fullmatch(post_id)
        ]
        post_last = found.listed_posts.last
        post_heads_map = {
            post_id: _clean_text(head, MAX_POST_HEAD)
            for post_id, head in found.post_heads.items()
            if _POST_ID.fullmatch(post_id)
        }
        image_number = found.image_number
        images = [
            _ImageEntry(
                id=image_id,
                title=_clean_text(hit.title, MAX_IMAGE_TITLE),
                image_url=hit.image_url,
                page_url=hit.page_url if _web_url(hit.page_url) else "",
                width=max(0, min(int(hit.width), _MAX_DIMENSION)),
                height=max(0, min(int(hit.height), _MAX_DIMENSION)),
                thumbnail_url=hit.thumbnail_url if _web_url(hit.thumbnail_url) else "",
            )
            for image_id, hit in found.images.items()
            if (matched := _IMAGE_ID.fullmatch(image_id)) is not None
            and int(matched[1]) <= image_number
            and _web_url(hit.image_url)
        ][-REMEMBERED:]
        given, web = found.given.newest(MAX_GIVEN), found.given.web
    while True:
        kept_posts = {post_id for _, post_id in posts}
        post_heads = [
            (post_id, head)
            for post_id, head in post_heads_map.items()
            if post_id in kept_posts and head
        ]
        state = _Snapshot(
            last=last,
            results=results,
            blocked=blocked,
            unreadable=sorted(unreadable.intersection(url for _, url in results)),
            post_last=post_last,
            posts=posts,
            post_heads=post_heads,
            image_number=image_number,
            images=images,
            given=given,
            web=web,
        ).model_dump_json()
        if len(state.encode()) <= MAX_STATE:
            return state
        if images:
            images.pop(0)
        elif posts:
            posts.pop(0)
        elif given:
            given.pop(0)
        else:
            results.pop(0)
