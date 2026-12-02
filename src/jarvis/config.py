"""`config.toml`: versioned, validated settings with documented defaults."""

import fcntl
import os
import re
import socket
import time
import tomllib
from collections.abc import Callable, Iterable, MutableMapping
from ipaddress import ip_address, ip_network
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Literal, Self, cast
from urllib.parse import urlsplit

import tomlkit
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_serializer,
    field_validator,
    model_validator,
)

from jarvis import config_migrate, paths
from jarvis.files import write_atomic
from jarvis.secretfile import private_folder

SCHEMA_VERSION = config_migrate.SCHEMA_VERSION

MIN_SPEECH_SPEED = 0.5  # how slow Jarvis may speak: half the voice's own pace
MAX_SPEECH_SPEED = 3.0  # how fast: three times it
PC_SPEAKERS = "the PC speakers"
MIN_PC_RECALL_S = 3.0  # the shortest PC audio listen, and recall kept (`pc_audio_listen`)
OpClassName = Literal["safe", "confirm", "strong", "deny"]

type Effort = Literal["none", "low", "medium", "high"]
# What later requests keep of one: its request, reply, actions and look-ups, or also its work.
type MemoryDetail = Literal["condensed", "full"]
type ToolMode = Literal["all", "routed"]
EFFORTS: tuple[Effort, ...] = ("none", "low", "medium", "high")  # least to most thinking


_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_PRIVATE_NETWORKS = tuple(
    ip_network(network)
    for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "fc00::/7")
)
_DNS_HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)
_NUMBER_LABEL = re.compile(r"[0-9]+|0x[0-9a-f]*")  # a part of a short-form IPv4 address
_URL_PATH = re.compile(r"(?:/[a-zA-Z0-9_.~-]+)*/?")


def _no_control(text: str) -> str:
    if _CONTROL.search(text):
        msg = "must not contain control characters (newlines included)"
        raise ValueError(msg)
    return text


def _no_control_path(path: Path) -> Path:
    _no_control(str(path))
    return path


# Paths and names end up in systemd unit files, so a newline or other control character in one could
# add a directive; refuse them at the config, where the error can name the key.
SafePath = Annotated[Path, AfterValidator(_no_control_path)]
SafeText = Annotated[str, AfterValidator(_no_control)]

VRAM_RESERVE_MIN_MIB = (
    100  # our floor, not the engine's: a smaller reserve leaves a game no real room
)
VRAM_RESERVE_MAX_MIB = 65536
STRATA_CONTEXT_MIN = 2048
STRATA_CONTEXT_MAX = 262144


def _reserve_or_unset(mib: int) -> int:
    if mib != 0 and mib < VRAM_RESERVE_MIN_MIB:
        msg = f"must be 0 (unset) or at least {VRAM_RESERVE_MIN_MIB}"
        raise ValueError(msg)
    return mib


KV_RESIDENT_MIN_CELLS = 20480  # the engine's own floor for `--kv-resident`


def _streamed_or_unset(cells: int) -> int:
    if cells != 0 and cells < KV_RESIDENT_MIN_CELLS:
        msg = f"must be 0 (unset) or at least {KV_RESIDENT_MIN_CELLS}"
        raise ValueError(msg)
    return cells


KvResident = Annotated[int, Field(ge=0, le=262144), AfterValidator(_streamed_or_unset)]

VramReserve = Annotated[
    int, Field(ge=0, le=VRAM_RESERVE_MAX_MIB), AfterValidator(_reserve_or_unset)
]


def _check_endpoint(url: str) -> str:
    """Return `url` when it is an `http` or `https` URL on this machine; empty means unset.

    Jarvis runs locally (docs/plan.md): the model server is on this machine, so a request and the
    key it carries never leave it.

    Raises:
        ValueError: the URL has control characters, a password, another scheme or another host.
    """
    if not url:
        return url
    _no_control(url)
    parts = urlsplit(url)
    if parts.username is not None or parts.password is not None:
        msg = "must not hold a user name or password (keys never live in the config)"
        raise ValueError(msg)
    if parts.scheme not in {"http", "https"} or parts.hostname not in _LOOPBACK_HOSTS:
        msg = "must be an http or https URL on this machine (127.0.0.1, localhost or ::1)"
        raise ValueError(msg)
    return url


Endpoint = Annotated[str, AfterValidator(_check_endpoint)]


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ModelConfig(_Section):
    """How Jarvis talks to Strata."""

    base_url: Endpoint = ""  # empty: the local Strata server (see `Config.model_base_url`)
    model: str = "jarvis"
    request_timeout_s: float = Field(default=120.0, gt=0, le=600)  # one model call's longest wait
    # None (coding mode's default, `coding.temperature = "model"`): none is sent. Strata samples as
    # the model card says, except on a run config that drafts with MTP and has no `sampling` block:
    # Strata before 0.2.22 decodes it greedily there (`jarvis doctor` warns).
    temperature: float | None = Field(default=0.2, ge=0, le=2)


# The least room the chat's defaults leave the remembered conversation (`chat.memory_tokens` unset).
CHAT_MEMORY_FLOOR = 5000


class AgentConfig(_Section):
    """How much one spoken request may do, and how much of the talk Jarvis remembers.

    `reply_tokens` caps what the model writes in one go, so a reply is kept short by the model,
    never cut afterwards. `memory_tokens` is the room the remembered conversation may take of the
    model's context; older turns are summarized to stay within it. `memory_detail` is what later
    requests keep of one: its request, reply, actions and look-ups (`condensed`), or also its tool
    calls and their results (`full`, the oldest left out first when room runs short). `thinking` is
    how hard the model thinks before each answer at the start of a request (`none` answers at once),
    and `thinking_tokens` the most it may think then, on top of the reply's room. The model may
    raise its own effort for the rest of a request, up to `thinking_max` (the same as `thinking`:
    never); a raised call thinks up to `thinking_raised_tokens`. With `tools = "routed"` a request
    starts with only the core tools and the model asks for the groups it needs (`use_tools`).
    """

    max_steps: int = Field(default=8, ge=1, le=100)  # model calls in one request
    # Look-ups (searches, page reads) in one request before the model must answer from what it
    # found: a spoken answer that keeps searching keeps the owner waiting. 0: no cap.
    max_lookups: int = Field(default=5, ge=0, le=100)
    max_tool_calls: int = Field(default=12, ge=1, le=200)
    max_seconds: float = Field(default=90.0, ge=10, le=3600)
    reply_tokens: int = Field(default=1024, ge=64, le=8192)
    tool_text_chars: int = Field(default=3000, ge=500, le=50000)  # of one tool result
    # Speech is short-term memory: a talk goes on over several requests ("the next ten answers"),
    # and Strata keeps the remembered start between requests, so more of it costs little. After a
    # quarter of an hour idle an old exchange is likelier to mislead the next command.
    memory_tokens: int | None = Field(default=8000, ge=0, le=200000)  # unset: what fits
    memory_idle_s: float = Field(default=900.0, ge=0)  # forget after this long unused; 0 never
    memory_detail: MemoryDetail = "condensed"
    thinking: Effort = "none"
    thinking_tokens: int = Field(default=192, ge=32, le=8192)
    thinking_max: Effort = "high"
    thinking_raised_tokens: int = Field(default=768, ge=32, le=8192)
    browser: bool = False  # offer the headless browser tools (`[browser]`), when installed
    tools: ToolMode = "all"  # offer every tool on every call, or only the groups the model asks for

    @model_validator(mode="after")
    def _ceiling_above_start(self) -> Self:
        if EFFORTS.index(self.thinking_max) < EFFORTS.index(self.thinking):
            msg = "thinking_max must be at least thinking (the same switches raising off)"
            raise ValueError(msg)
        return self


class ChatConfig(AgentConfig):
    """The same limits for typed requests in `jarvis chat`, with room for longer, written work."""

    max_steps: int = Field(default=30, ge=1, le=100)
    max_lookups: int = Field(default=0, ge=0, le=100)  # written research may read on
    max_tool_calls: int = Field(default=40, ge=1, le=200)
    max_seconds: float = Field(default=600.0, ge=10, le=3600)
    reply_tokens: int = Field(default=2048, ge=64, le=8192)
    tool_text_chars: int = Field(default=8000, ge=500, le=50000)
    # Unset: what the window leaves beside the prompt, a reply and the request's work. The defaults
    # leave at least CHAT_MEMORY_FLOOR (tested); a longer prompt takes from the memory instead.
    memory_tokens: int | None = Field(default=None, ge=0, le=200000)
    memory_idle_s: float = Field(default=0.0, ge=0)
    memory_detail: MemoryDetail = "full"
    thinking_tokens: int = Field(default=512, ge=32, le=8192)
    thinking_raised_tokens: int = Field(default=1024, ge=32, le=8192)
    browser: bool = True
    resume: bool = True  # open the chat on the conversation it had last time
    verbosity: Literal["replies", "steps", "everything"] = "replies"
    toolbar: bool = True  # the line of PC load, model and context under the input
    # Coding mode's footer names the repository the chat was opened in, its test count and
    # its branch's CI state, read with `git` and `gh` (GitHub is asked once a minute).
    project_line: bool = True
    # What Enter does while a request runs: steer it (the words join it before the model's next
    # call) or queue them as the next request.
    while_working: Literal["steer", "queue"] = "steer"
    # How replies are written: brief, as the request needs, or explained in full (the prompt).
    response_format: Literal["concise", "normal", "verbose"] = "concise"
    # How long a question the model put to the owner (`ask_owner`) waits for an answer before it
    # closes and the model goes on with the safest course that needs no answer, and how long a
    # yes or no about an action waits before it is a no; 0 waits forever.
    ask_timeout_s: float = Field(default=300.0, ge=0, le=86400)
    history_size: int = Field(default=1000, ge=0, le=100000)  # typed lines ↑ brings back
    # Chat conversations kept in the archive for /resume and reading back; 0 keeps none.
    archive_keep: int = Field(default=50, ge=0, le=1000)


# Keys the model's own Strata run config replaced (its model, tokenizer, name, prompt chunk and
# picture reader).
_REPLACED_BY_RUN_CONFIG = frozenset(
    {"model_file", "tokenizer_dir", "model_id", "prefill", "vision_file"}
)


def _private_address(host: str) -> bool:
    try:
        address = ip_address(host)
    except ValueError:
        return False
    return "%" not in host and (
        address.is_loopback or any(address in network for network in _PRIVATE_NETWORKS)
    )


def resolve_addresses(host: str) -> list[str]:
    """Return every address a host name resolves to (none when it does not resolve)."""
    try:
        found = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:
        return []
    return sorted({str(info[4][0]) for info in found})


def private_endpoint(host: str, resolve: Callable[[str], list[str]] | None = None) -> bool:
    """Return whether every address of `host` is on this machine or a private network.

    An IP literal is judged as written; a name by everything it resolves to (`resolve`, else the
    system's resolver), and a name that does not resolve fails.
    """
    try:
        ip_address(host)
    except ValueError:
        addresses = (resolve or resolve_addresses)(host)
        return bool(addresses) and all(_private_address(address) for address in addresses)
    return _private_address(host)


def _loopback(host: str) -> bool:
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def _remote_url(url: str, *, allow_plain_http: bool) -> None:
    _no_control(url)
    try:
        parts = urlsplit(url)
        port = parts.port
        host = parts.hostname or ""
    except ValueError:
        msg = "strata.url must have a valid host and port"
        raise ValueError(msg) from None
    authority = f"[{host}]" if ":" in host else host
    if (
        not url.startswith(("http://", "https://"))
        or not host
        or port == 0
        or (parts.netloc.casefold() != (f"{authority}:{port}" if port is not None else authority))
    ):
        msg = "strata.url needs an HTTP(S) host and optional port, without credentials"
        raise ValueError(msg)
    if (
        {"?", "#"}.intersection(url)
        or not _URL_PATH.fullmatch(parts.path)
        or ({"..", "."}.intersection(parts.path.split("/")))
    ):
        msg = "strata.url needs a valid path without a query or fragment"
        raise ValueError(msg)
    try:
        ip_address(host)
    except ValueError:
        labels = host.removesuffix(".").split(".")
        dns_name = all(_DNS_HOST.fullmatch(label) for label in labels) and not labels[-1].isdigit()
        if not dns_name or (parts.scheme == "http" and host != "localhost"):
            msg = "strata.url needs HTTPS for host names other than localhost"
            raise ValueError(msg) from None
    else:
        if not _private_address(host):
            msg = "strata.url must point at an address on your own machine or private network"
            raise ValueError(msg)
    if parts.scheme == "http" and not _loopback(host) and not allow_plain_http:
        msg = "strata.url needs HTTPS for LAN access unless strata.allow_plain_http is true"
        raise ValueError(msg)


class StrataConfig(_Section):
    """Where Strata runs, and how Jarvis serves it or connects to it."""

    model_config = ConfigDict(hide_input_in_errors=True)

    mode: Literal["local", "remote", "backend"] = "local"
    url: str = Field(default="", max_length=2048)
    allow_plain_http: bool = False
    tls_ca: SafePath = Path()
    remote_pictures: bool = False
    listen: str = "127.0.0.1"
    home: SafePath = Field(default_factory=lambda: paths.xdg_data_home() / "strata")
    components_parent: SafePath = Field(default_factory=paths.xdg_data_home)
    # Strata's own run config for the model (`strata-<model>.json`, written by `strata launch`):
    # the model, its engine and its flags all come from it.
    run_config: SafePath = Path()
    # The run config served in coding mode (`[coding]`); empty: coding mode keeps `run_config`.
    coding_run_config: SafePath = Path()
    port: int = Field(default=8080, ge=1024, le=65535)
    context: int = Field(default=49152, ge=STRATA_CONTEXT_MIN, le=STRATA_CONTEXT_MAX)
    # Expert weights kept in VRAM, for an engine that takes a size (`--expert-vram`,
    # `--vram-experts-gb`); the rest stay in RAM.
    expert_vram_gib: float = Field(default=1.0, ge=0, le=64)
    idle_unload_s: int = Field(default=86400, ge=30, le=86400)  # stays loaded (#34, decision 2)
    reasoning_budget_tokens: int = Field(default=512, gt=0, le=8192)
    # Where Strata writes a raised effort (`effort_position`); empty: the run config's own.
    effort_position: Literal["", "start", "end"] = ""
    memory_max: str = Field(default="40G", pattern=r"^\d+[KMGT]?$")
    # Keep the model server's memory in RAM: its unit may lock memory and gets no swap. Off: the
    # kernel may swap the model out while the PC is short of memory and back in on the next
    # request, pausing the GPU each time, for little room: quantized weights barely compress.
    keep_in_ram: bool = True
    # Memory in MiB that must stay available after the model loads into RAM; a start or load that
    # would leave less is refused (`jarvis.ramguard`). `allow_low_ram` loads anyway.
    min_free_ram_mib: int = Field(default=4096, ge=0, le=1048576)
    allow_low_ram: bool = False
    # Keep a control vector the run config loads (Strata's experimental speed projection, which
    # lowers how often the model declines). Off: Jarvis's profile leaves those options out.
    speed_projection: bool = True
    # VRAM in MiB the engine leaves free for other programs (`--vram-reserve-mib`); 0 passes
    # nothing, so Strata's own default (700) applies.
    vram_reserve_mib: VramReserve = 0
    # Context cells kept in VRAM (`--kv-resident`); the whole context then lives in pinned RAM, so
    # `context` can grow past them without more VRAM. 0: all of the context in VRAM.
    kv_resident: KvResident = 0
    # Keep in RAM only the experts the card does not hold, as far as they fit beside what runs
    # (`--resident-experts`, with `min_free_ram_mib` as `--ram-keep-gib`); Strata reads the rest
    # from the model file. For an engine whose expert cache fills the card (`--expert-cache auto`).
    resident_experts: bool = False
    # Let an engine that keeps a routing profile (`--expert-profile`) learn which experts Jarvis's
    # requests use, and start from them: those experts are on the card from the first request.
    learn_experts: bool = True
    # Read pictures with the reader the run config names; off: the profile drops it.
    pictures: bool = True
    vision_idle_s: int = Field(default=120, ge=10, le=86400)  # the reader stops after this idle

    @model_validator(mode="after")
    def _check_mode(self) -> Self:
        """Validate the endpoint and settings for this mode.

        Raises:
            ValueError: a setting is invalid or belongs to another mode.
        """
        if self.mode == "remote":
            _remote_url(self.url, allow_plain_http=self.allow_plain_http)
            if self.tls_ca != Path() and not self.url.startswith("https://"):
                msg = "strata.tls_ca requires an HTTPS URL"
                raise ValueError(msg)
        elif self.url or self.allow_plain_http or self.tls_ca != Path() or self.remote_pictures:
            msg = "strata.url, allow_plain_http, tls_ca and remote_pictures need remote mode"
            raise ValueError(msg)
        if not _private_address(self.listen) or (
            self.mode != "backend" and self.listen != "127.0.0.1"
        ):
            msg = "strata.listen must be a loopback or private IP address in backend mode"
            raise ValueError(msg)
        return self

    def host(self) -> str:
        """Return the host of `url`, a name or an address."""
        return urlsplit(self.url).hostname or ""

    def serves_beyond_loopback(self) -> bool:
        """Whether a backend listens where other machines reach it, in cleartext HTTP."""
        return self.mode == "backend" and not _loopback(self.listen)

    def plain_lan(self) -> bool:
        """Whether client requests and credentials travel in cleartext beyond loopback."""
        return self.url.startswith("http://") and not _loopback(urlsplit(self.url).hostname or "")

    @model_validator(mode="before")
    @classmethod
    def _replaced_keys(cls, data: object) -> object:
        """Refuse the keys the run config replaced, saying what to do instead.

        Raises:
            ValueError: one of those keys is set.
        """
        if not isinstance(data, dict):
            return data
        fields = cast("dict[str, object]", data)
        old = sorted(set(fields) & _REPLACED_BY_RUN_CONFIG)
        if old:
            msg = (
                f"strata.{', strata.'.join(old)} came from before strata.run_config: run "
                "`strata launch` for the model, set strata.run_config to the "
                "strata-<model>.json it writes (`jarvis setup --run-config`), and remove "
                "the old keys"
            )
            raise ValueError(msg)
        return fields


class SpotifyConfig(_Section):
    """The owner's own Spotify developer app (PKCE, no client secret)."""

    client_id: str = ""
    redirect_port: int = Field(default=8765, ge=1024, le=65535)
    device_name: str = ""
    close_match: float = Field(default=0.8, gt=0, le=1)
    loose_match: float = Field(default=0.6, gt=0, le=1)
    queue_max: int = Field(default=20, ge=1, le=100)
    search_pages: int = Field(default=8, ge=1, le=20)
    library_refresh_s: float = Field(default=6 * 3600.0, ge=60)
    # Off: Jarvis never changes a playlist (no tool offers it, the login does not ask for it).
    playlist_changes: bool = False

    @model_validator(mode="after")
    def _loose_is_looser(self) -> Self:
        if self.loose_match > self.close_match:
            msg = "loose_match must not exceed close_match"
            raise ValueError(msg)
        return self


VAD_EXIT_MARGIN = 0.15  # how far below the entry threshold speech goes on, as Silero's own does
VAD_EXIT_FLOOR = 0.01

# A wake word model's name: its file `<data_dir>/wake/<name>.onnx`, so never a path.
WAKE_WORD_PATTERN = r"^[a-z0-9][a-z0-9_]{0,39}$"
WakeWordName = Annotated[str, StringConstraints(pattern=WAKE_WORD_PATTERN)]
WakeThreshold = Annotated[float, Field(gt=0, lt=1)]


RVC_PREFIX = "rvc:"
RVC_VOICE_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,31}$"
RvcVoiceName = Annotated[str, StringConstraints(pattern=RVC_VOICE_PATTERN)]
SpeechLanguage = Annotated[str, StringConstraints(pattern=r"^[a-z]{2,3}$")]


class RvcVoiceConfig(_Section):
    """One RVC voice: a model that converts a Kokoro or Piper voice's speech into another voice."""

    model: SafePath  # the RVC .pth model
    index: SafePath = Path()  # its added .index file; empty: no index
    index_rate: float = Field(default=0.75, ge=0, le=1)
    speaker_id: int | None = Field(default=None, ge=0)
    pitch: int = Field(default=0, ge=-24, le=24)  # semitones
    base: str = "kokoro:am_michael"  # the voice whose speech is converted
    about: SafeText = Field(default="", max_length=200)  # what it sounds like, for the catalogue

    @model_validator(mode="after")
    def _check(self) -> Self:
        if not self.model.is_absolute() or self.model.suffix.lower() != ".pth":
            msg = "an RVC voice's model must be the absolute path of a .pth file"
            raise ValueError(msg)
        if self.index != Path() and (
            not self.index.is_absolute() or self.index.suffix.lower() != ".index"
        ):
            msg = "an RVC voice's index must be the absolute path of an .index file"
            raise ValueError(msg)
        if self.base.startswith(RVC_PREFIX):
            msg = "an RVC voice's base must be a Kokoro or Piper voice"
            raise ValueError(msg)
        return self


class RvcConfig(_Section):
    """Where the RVC runtime is, and the RVC voices `audio.voice` can name as `rvc:<name>`."""

    directory: SafePath = Path()  # the RVC WebUI checkout
    python: SafePath = Path()  # empty: the checkout's .venv/bin/python
    f0_method: Literal["pm", "rmvpe"] = "rmvpe"
    timeout_s: float = Field(default=20.0, gt=0, le=120)  # for one sentence
    voices: dict[RvcVoiceName, RvcVoiceConfig] = Field(default_factory=dict[str, RvcVoiceConfig])

    @field_serializer("voices", when_used="json")
    @staticmethod
    def _dump_voices(voices: dict[str, RvcVoiceConfig]) -> dict[str, dict[str, Any]]:
        # TOML has no value for an unspecified speaker within a named voice table.
        return {
            name: voice.model_dump(mode="json", exclude_none=True) for name, voice in voices.items()
        }

    @model_validator(mode="after")
    def _check_paths(self) -> Self:
        if not self.voices:
            return self
        if not self.directory.is_absolute():
            msg = "audio.rvc.directory must be an absolute path"
            raise ValueError(msg)
        if self.python != Path() and not self.python.is_absolute():
            msg = "audio.rvc.python must be an absolute path"
            raise ValueError(msg)
        return self


class AudioConfig(_Section):
    """Microphone, wake word, end-of-speech and voice settings."""

    source: str = ""
    # The LiveKit wake word models listened for, each `<data_dir>/wake/<name>.onnx`.
    wake_words: list[WakeWordName] = Field(
        default_factory=lambda: ["hey_jarvis", "yo_jarvis"], min_length=1, max_length=8
    )
    wake_threshold: WakeThreshold = 0.5
    # A wake word's own score needed, by model name, in place of `wake_threshold`.
    wake_thresholds: dict[WakeWordName, WakeThreshold] = Field(
        default_factory=dict[str, float], max_length=32
    )
    # Keep the audio of each microphone wake and how it ended, to retrain the wake word later
    # (`jarvis.wakeclips`). Off: recording the microphone is the owner's choice.
    keep_wake_clips: bool = False
    vad_threshold: float = Field(default=0.5, gt=0, lt=1)
    # Once speech has started it goes on while the probability stays above this; 0 means
    # `vad_threshold` less VAD_EXIT_MARGIN (Silero's own rule), never below VAD_EXIT_FLOOR.
    vad_neg_threshold: float = Field(default=0.0, ge=0, lt=1)
    no_speech_timeout_s: float = Field(default=4.0, gt=0, le=30)
    end_silence_s: float = Field(default=0.7, gt=0, le=5)
    max_utterance_s: float = Field(default=20.0, gt=1, le=120)
    confirm_window_s: float = Field(default=8.0, gt=1, le=30)
    # How long a `strong` action waits for the confirm key (`jarvis confirm`) once asked about.
    confirm_key_s: float = Field(default=30.0, ge=5, le=120)
    barge_in: bool = True  # the wake word stops Jarvis mid-sentence and starts a new request
    # "speech": half a second of speech in the microphone while Jarvis speaks holds it too, wake
    # word or not. For headphones: on speakers Jarvis's own voice would hold it (nothing cancels
    # its echo).
    barge_in_mode: Literal["wake", "speech"] = "wake"
    # While Jarvis speaks, a LiveKit wake word needs at most this score: its voice in the
    # microphone lowers the owner's. Jarvis's own sentences are checked against it too.
    barge_in_threshold: WakeThreshold = 0.5
    # Off: a wake word or PC-audio request is ignored while the Omarchy lock screen is up.
    listen_when_locked: bool = True
    # Seconds after a spoken reply in which the next request needs no wake word; 0 turns it off.
    follow_up_s: float = Field(default=6.0, ge=0, le=15)
    follow_up_over_audio: bool = False  # open the window while another program plays audio too
    # Seconds of silence after a wake word at the microphone before Jarvis greets aloud ("Yes?")
    # and goes on listening; 0, or a value not below `no_speech_timeout_s`, keeps only the chime.
    wake_greeting_s: float = Field(default=1.5, ge=0, le=30)
    # Seconds into a request with nothing said yet after which Jarvis says what it is doing; it
    # says so again 7 and 22 seconds later while still nothing was said, and at once when an
    # operation known to be slow starts. 0 turns the lines off.
    working_line_s: float = Field(default=3.0, ge=0, le=60)
    # A soft falling chime once a request said at the microphone is taken, before it is answered,
    # and one low note when a wake word there ends with no request.
    heard_cue: bool = True
    cue_level: int = Field(default=5, ge=1, le=10)  # how loud the cues play; 5 is as made
    wake_engine: Literal["livekit", "azure"] = "livekit"
    azure_keyword_model: str = ""  # the Azure custom keyword `.table` file
    azure_python: str = ""  # the Python with the Speech SDK; empty: <data_dir>/azure-wake/venv
    voice: str = "kokoro:af_heart"
    speech_speed: float = Field(default=1.0, ge=MIN_SPEECH_SPEED, le=MAX_SPEECH_SPEED)
    # Rewrite espeak's phonemes into the symbols Kokoro was trained on; off until heard to help.
    kokoro_phoneme_map: bool = False
    rvc: RvcConfig = Field(default_factory=RvcConfig)
    transcribe_engine: str = ""
    transcribe_model: str = "small.en"  # measured faster and more accurate than base.en here
    transcribe_threads: int = Field(default=8, ge=1, le=256)
    # Where the gguf engine runs (Voxtype's `gguf_backend`); empty: Voxtype's own choice.
    transcribe_backend: Literal["", "auto", "cpu", "cpu_accel", "vulkan"] = ""
    # The only languages speech is heard in (Voxtype's codes, the first one preferred); a
    # transcript in a script none of them is written in is not taken (English heard as Chinese).
    transcribe_languages: list[SpeechLanguage] = Field(
        default_factory=lambda: ["en"], min_length=1, max_length=10
    )
    transcribe_short_window: bool = True  # size Whisper's window to the clip: ~5x faster
    # Transcribe at the first pause in a request, while the end of speech is still waited for.
    transcribe_early: bool = True
    # Hold the speech model's file in memory (mlock) so memory pressure cannot evict it.
    transcribe_pin: bool = False
    vocabulary_hint: bool = True
    hint_names: int = Field(default=40, ge=0, le=200)
    listen_to_pc: bool = False
    pc_audio_apps: list[str] = Field(default_factory=lambda: ["discord"])
    pc_audio_grant_s: float = Field(default=600.0, ge=0, le=86400)
    confirm_blocks_on_pc_speech: bool = True
    # Legacy setting accepted so existing config files still load.
    pc_audio_cooldown_s: float = Field(default=5.0, ge=0, le=600)
    pc_audio_recall_s: float = Field(default=0.0, ge=0, le=60)  # 0, or 3 to 60: RAM only

    @model_validator(mode="after")
    def _rvc_voice_is_declared(self) -> Self:
        name = self.voice.removeprefix(RVC_PREFIX)
        if self.voice.startswith(RVC_PREFIX) and name not in self.rvc.voices:
            msg = f"audio.voice {self.voice!r} names no voice in [audio.rvc.voices]"
            raise ValueError(msg)
        return self

    @property
    def rvc_voice(self) -> RvcVoiceConfig | None:
        """The RVC voice `voice` names, or None for a Kokoro or Piper voice."""
        if not self.voice.startswith(RVC_PREFIX):
            return None
        return self.rvc.voices[self.voice.removeprefix(RVC_PREFIX)]

    @property
    def synth_voice(self) -> str:
        """The Kokoro or Piper voice that synthesizes speech (an RVC voice's base)."""
        rvc = self.rvc_voice
        return self.voice if rvc is None else rvc.base

    @model_validator(mode="after")
    def _wake_words_are_distinct(self) -> Self:
        if len(set(self.wake_words)) != len(self.wake_words):
            msg = "wake_words must not name a model twice"
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _recall_is_off_or_long_enough(self) -> Self:
        if 0 < self.pc_audio_recall_s < MIN_PC_RECALL_S:
            msg = f"pc_audio_recall_s must be 0 (off) or {MIN_PC_RECALL_S:g} to 60"
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _exit_is_not_above_entry(self) -> Self:
        if self.vad_neg_threshold > self.vad_threshold:
            msg = "vad_neg_threshold must not exceed vad_threshold"
            raise ValueError(msg)
        return self

    @property
    def pc_audio_app_names(self) -> tuple[str, ...]:
        """The configured app names as they are displayed."""
        return tuple(name for app in self.pc_audio_apps if (name := app.strip()))

    @property
    def pc_audio_source(self) -> str:
        """Describe the capture source without guessing which app spoke in a mix."""
        apps = self.pc_audio_app_names
        if not apps:
            return PC_SPEAKERS
        if len(apps) == 1:
            return apps[0]
        return f"one of the monitored apps ({', '.join(apps)})"

    @property
    def vad_exit_threshold(self) -> float:
        """The probability above which speech that has started goes on."""
        if self.vad_neg_threshold:
            return self.vad_neg_threshold
        return max(self.vad_threshold - VAD_EXIT_MARGIN, VAD_EXIT_FLOOR)


PERSONA_TRAITS = (
    "composed and unflappable, even when something fails",
    "polite and a little formal, never stiff",
    "a dry, understated wit, used sparingly",
    "precise: exact facts and short status reports",
    "candid: says plainly when something is unwise or can't be done, and why",
    "loyal to the owner's interests and boundaries",
)
MAX_PERSONA_NAME = 40
MAX_PERSONALITY = 300
MAX_TRAITS = 8
MAX_TRAIT = 100
MAX_ADDRESS = 30


def _one_line(value: str, limit: int, what: str) -> str:
    """Return `value` with its spaces collapsed.

    Raises:
        ValueError: it is longer than `limit` or holds a character that is not printable.
    """
    plain = " ".join(value.split())
    if any(not c.isprintable() for c in value.replace("\n", " ")) or len(plain) > limit:
        msg = f"{what} must be one line of at most {limit} printable characters"
        raise ValueError(msg)
    return plain


class PersonaConfig(_Section):
    """Who Jarvis is and how it comes across (ADR 0034).

    `name` is what it calls itself (the wake word is its own setting), `personality` the one
    line that says what it is, `traits` how it comes across, and `address` how it addresses the
    owner now and then ("" for no form of address). `tone`, the setting before these, is still
    read for one release as one more trait (`jarvis doctor` says to move it). `addendum` is the
    owner's own instructions, added to every prompt.
    """

    name: str = "Jarvis"
    personality: str = (
        "an AI assistant who runs this computer for the owner and helps with whatever they need"
    )
    traits: tuple[str, ...] = PERSONA_TRAITS
    address: str = ""
    tone: str = ""
    addendum: str = ""

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        name = _one_line(value, MAX_PERSONA_NAME, "persona.name")
        if not name:
            msg = "persona.name must not be empty"
            raise ValueError(msg)
        return name

    @field_validator("personality")
    @classmethod
    def _personality(cls, value: str) -> str:
        return _one_line(value, MAX_PERSONALITY, "persona.personality")

    @field_validator("address")
    @classmethod
    def _address(cls, value: str) -> str:
        return _one_line(value, MAX_ADDRESS, "persona.address")

    @field_validator("tone")
    @classmethod
    def _tone(cls, value: str) -> str:
        return _one_line(value, MAX_PERSONALITY, "persona.tone")

    @field_validator("traits")
    @classmethod
    def _traits(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(value) > MAX_TRAITS:
            msg = f"persona.traits holds at most {MAX_TRAITS} traits"
            raise ValueError(msg)
        traits = tuple(_one_line(trait, MAX_TRAIT, "each of persona.traits") for trait in value)
        return tuple(trait for trait in traits if trait)

    def all_traits(self) -> tuple[str, ...]:
        """Return the traits with an old `tone`, kept for one release, as the last of them."""
        tone = self.tone.strip().rstrip(".")
        return (*self.traits, tone) if tone else self.traits


MAX_OWNER_NAME = 60
MAX_PRONOUNS = 30
MAX_BIRTHDAY = 30
MAX_ABOUT = 300


class OwnerConfig(_Section):
    """Who the owner is, as they set it or asked Jarvis to (`set_owner_details`).

    Only the owner's own config file holds these; the shipped defaults are empty, so nothing about
    anyone is in the code. Each is one printable line: `name` is what Jarvis calls them,
    `pronouns` how it refers to them, `birthday` in their own words ("12 March"), `about` a line of
    what they want Jarvis to know. Set ones are read into every request's instructions.
    """

    name: str = ""
    pronouns: str = ""
    birthday: str = ""
    about: str = ""

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        return _one_line(value, MAX_OWNER_NAME, "owner.name")

    @field_validator("pronouns")
    @classmethod
    def _pronouns(cls, value: str) -> str:
        return _one_line(value, MAX_PRONOUNS, "owner.pronouns")

    @field_validator("birthday")
    @classmethod
    def _birthday(cls, value: str) -> str:
        return _one_line(value, MAX_BIRTHDAY, "owner.birthday")

    @field_validator("about")
    @classmethod
    def _about(cls, value: str) -> str:
        return _one_line(value, MAX_ABOUT, "owner.about")


class SingConfig(_Section):
    """How Jarvis sings (the `sing` tool; `sing = "deny"` under `[boundaries.classes]` is off).

    `engine` "speech" sings with the Kokoro voice, its words stretched and moved to each note on
    the CPU. "soulx" sings with SoulX-Singer, a singing model run on the GPU for each song, and
    falls back to "speech" when its files are missing or it fails. "auto" is "soulx" when its
    files are installed, else "speech".
    """

    engine: Literal["auto", "speech", "soulx"] = "auto"
    device: int = Field(default=0, ge=0, le=15)  # the Vulkan device SoulX-Singer runs on


class ClockConfig(_Section):
    """How Jarvis says the time."""

    twelve_hour: bool = True


class ChannelsConfig(_Section):
    """How the voice service and the chat window go together (ADR 0030, ADR 0035)."""

    # One session: the voice and the chat keep one conversation file, with no idle reset, and the
    # chat window shows spoken requests and their replies. False keeps them apart (ADR 0028).
    shared: bool = True
    # Seconds the shared session may go unused before the turns that hold outside text (a page, a
    # search, a file) and a summary written from them are dropped, so their mark stops asking for
    # a yes; the owner's own turns stay. 0 keeps them until the session is cleared.
    outside_idle_s: float = Field(default=900.0, ge=0, le=86400)


class FormatConfig(_Section):
    """How Jarvis writes numbers, in every reply and tool answer."""

    # Between groups of three digits in a whole part: 1,488. "" writes none.
    thousands_separator: Literal[",", " ", "'", ""] = ","


POINT = 2  # a latitude and a longitude
MAX_LATITUDE = 90.0
MAX_LONGITUDE = 180.0


class WeatherConfig(_Section):
    """The owner's home for weather and time questions that name no place (Open-Meteo)."""

    place: SafeText = ""
    coordinates: list[float] = Field(default_factory=list[float])
    temperature_unit: Literal["celsius", "fahrenheit"] = "celsius"
    wind_unit: Literal["kmh", "mph", "ms", "kn"] = "kmh"

    @model_validator(mode="after")
    def _point(self) -> Self:
        if not self.coordinates:
            return self
        if len(self.coordinates) != POINT:
            msg = "coordinates must be [latitude, longitude] or empty"
            raise ValueError(msg)
        latitude, longitude = self.coordinates
        if abs(latitude) > MAX_LATITUDE or abs(longitude) > MAX_LONGITUDE:
            msg = "coordinates must be a latitude within 90 and a longitude within 180 degrees"
            raise ValueError(msg)
        return self


class ResearchConfig(_Section):
    """Web search through the local SearXNG, page reading and Reddit."""

    searxng_url: Endpoint = "http://127.0.0.1:8888"
    results: int = Field(default=5, ge=1, le=8)
    page_chars: int = Field(default=2800, ge=500, le=50000)  # within the channel's tool_text_chars
    reddit_comments: int = Field(default=6, ge=1, le=10)


class BrowserConfig(_Section):
    """The headless browser (agent-browser, when it is on PATH; ADR 0016).

    Each channel offers its tools by its own `browser` key (`[chat]` on, `[agent]` off by
    default); the browser closes `idle_close_s` seconds after its last use.
    """

    idle_close_s: float = Field(default=60.0, ge=10, le=900)


def _check_root(root: str) -> str:
    """Return `root` when it is `~`, a path under `~/` or an absolute path.

    Raises:
        ValueError: anything else, or a root with a control character.
    """
    if not root or _CONTROL.search(root) or not (root == "~" or root.startswith(("~/", "/"))):
        msg = "a root must be ~, a path under ~/ or an absolute path, on one line"
        raise ValueError(msg)
    return root


RootPath = Annotated[str, AfterValidator(_check_root)]


# Hidden folders under home that Jarvis may read by default: the desktop's own settings.
DESKTOP_SETTINGS = (
    ".config/hypr",
    ".config/omarchy",
    ".config/waybar",
    ".config/walker",
    ".config/mako",
    ".config/swayosd",
    ".config/kitty",
    ".config/alacritty",
    ".config/ghostty",
    ".config/foot",
    ".config/btop",
    ".config/fastfetch",
    ".config/jarvis",
)


def deny_pattern(entry: str) -> str:
    """Return a `files.deny` entry in one form: a name, a path under home, or an absolute path.

    `~/notes`, `./notes` and `notes/` are all the path `notes` under home.

    Raises:
        ValueError: the entry could never match anything.
    """
    text = entry.strip().removeprefix("~/")
    text = str(PurePosixPath(text)) if text else ""
    if text in {"", "."} or text.startswith("~") or ".." in PurePosixPath(text).parts:
        msg = (
            f"files.deny entry {entry!r} can never match: write a name (diary*), a path under "
            "home (~/Documents/private) or an absolute path, without '..'"
        )
        raise ValueError(msg)
    return text


def _check_deny(entry: str) -> str:
    deny_pattern(entry)
    return entry


DenyEntry = Annotated[SafeText, AfterValidator(_check_deny)]

DEFAULT_WORKSPACE = "~/Documents/Jarvis"
OMARCHY_SHARE = (
    "/usr/share/omarchy"  # Omarchy's own skills and docs: read by default, never written
)
SYSTEM_FOLDER_NAMES = ("/proc", "/sys", "/dev", "/run")  # never read or written, nor a workspace


def workspace_refusal(workspace: str, home: Path, protected: Iterable[Path]) -> str:
    """Return why a path may not be Jarvis's workspace, or "" when it may.

    It may not be home or a folder holding it, a hidden folder under home or one inside it
    (where programs keep settings), hold or lie inside a protected folder (Jarvis's own state
    and configuration), or use `..`. Links are resolved first, as every path is.
    """
    text = str(home) + workspace[1:] if workspace.startswith("~") else workspace
    if ".." in PurePosixPath(text).parts:
        return "must not contain '..'"
    path = Path(os.path.realpath(text))
    real_home = Path(os.path.realpath(home))
    if real_home == path or real_home.is_relative_to(path):
        return "must be a folder of its own, not your home folder or one that holds it"
    if path.is_relative_to(real_home) and any(
        part.startswith(".") for part in path.relative_to(real_home).parts
    ):
        return "must not be a hidden folder under home, or inside one (~/.config, ~/.local)"
    for folder in protected:
        shut = Path(os.path.realpath(folder))
        if path == shut or path.is_relative_to(shut) or shut.is_relative_to(path):
            return f"must not be, hold or lie inside {shut}, which Jarvis keeps for itself"
    return ""


class FilesConfig(_Section):
    """The folders Jarvis may read and write (`~` is the owner's home).

    Omarchy's own folder (`/usr/share/omarchy`: its skills and docs) is read by default and never
    written. Secrets (keys, tokens, browser profiles, Jarvis's own state) are never read or written,
    whatever the roots; `deny` adds names, paths under home or absolute paths to that list
    (shell-style patterns such as `diary*`, `~/.config/app` or `/data/finance`). Hidden files
    and folders under home (shell history, app logins and caches live there) are not read
    unless `hidden_allow` names them; by default it opens the desktop's own settings. Writing
    asks first, unless `boundaries.bypass_consent` is on, and never touches a hidden file or
    folder. The `workspace` is Jarvis's own folder, always readable and writable (ADR 0025): what
    Jarvis makes without a path goes there, and it never asks before making a new file in it.
    """

    read_roots: list[RootPath] = Field(default_factory=lambda: ["~", OMARCHY_SHARE])
    write_roots: list[RootPath] = Field(default_factory=lambda: ["~/Documents"])
    deny: list[DenyEntry] = Field(default_factory=list[str])
    hidden_allow: list[SafeText] = Field(default_factory=lambda: list(DESKTOP_SETTINGS))
    workspace: RootPath = DEFAULT_WORKSPACE

    @model_validator(mode="after")
    def _workspace_is_not_protected(self) -> Self:
        shut = (paths.state_dir(), paths.config_dir(), *map(Path, SYSTEM_FOLDER_NAMES))
        refusal = workspace_refusal(self.workspace, Path.home(), shut)
        if refusal:
            msg = f"files.workspace {refusal}"
            raise ValueError(msg)
        return self


def _check_window(pattern: str) -> str:
    try:
        re.compile(pattern)
    except re.error as exc:
        msg = f"not a regular expression: {exc}"
        raise ValueError(msg) from exc
    return pattern


AppName = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,31}$")]
WindowPattern = Annotated[SafeText, StringConstraints(min_length=1, max_length=200)]


class AppConfig(_Section):
    """One program `open_app` may start: its command line and how its window is known.

    `command` is the program and its arguments, run as written (no shell). `window` is a regular
    expression matched, case-blind, against a window's class (never its title, which a browser tab
    can copy), to see that the program opened and on which workspace.
    """

    command: list[Annotated[SafeText, StringConstraints(min_length=1, max_length=400)]] = Field(
        min_length=1, max_length=32
    )
    window: Annotated[WindowPattern, AfterValidator(_check_window)]


def _default_programs() -> dict[str, AppConfig]:
    """Spotify, and Omarchy's own terminal, browser and file manager, started as its menu does."""
    return {
        "spotify": AppConfig(command=["uwsm-app", "--", "spotify"], window=r"\bspotify\b"),
        "terminal": AppConfig(
            command=["uwsm-app", "--", "xdg-terminal-exec"],
            window=r"\b(?:alacritty|kitty|foot|wezterm)\b|ghostty",
        ),
        "browser": AppConfig(
            command=["omarchy-launch-browser"],
            window=r"\b(?:firefox|chromium|brave-browser|google-chrome|zen|librewolf|vivaldi)\b",
        ),
        "files": AppConfig(
            command=["uwsm-app", "--", "nautilus", "--new-window"],
            window=r"\borg\.gnome\.nautilus\b",
        ),
    }


class AppsConfig(_Section):
    """The programs Jarvis may open when asked, by name.

    `programs` are listed by name with their own command; with `installed` on, any program
    installed with a desktop entry (as the app launcher shows it) may be opened too.
    """

    programs: dict[AppName, AppConfig] = Field(default_factory=_default_programs)
    installed: bool = True


class ShellConfig(_Section):
    """The opt-in shell operation, `pc_shell` (ADR 0002): off unless `enabled` is set.

    When on, every command is `strong` (the confirm key at the PC; with consent bypassed only a
    serious one, ADR 0033) and runs once in a user scope
    limited to `memory_max_mib` of memory with no swap, `cpu_percent` of one core (200 is two),
    `tasks_max` processes and threads, and `timeout_s` seconds; never with raised rights.
    """

    enabled: bool = False
    timeout_s: float = Field(default=30.0, ge=1, le=600)
    memory_max_mib: int = Field(default=1024, ge=64, le=65536)
    cpu_percent: int = Field(default=100, ge=10, le=6400)
    tasks_max: int = Field(default=256, ge=8, le=4096)


class AcpConfig(_Section):
    """`jarvis acp`: what it does beside answering (ADR 0023).

    With `push_to_t3` (off until the owner turns it on), an announcement (a reminder) is sent
    into the newest open T3 Code thread of the project a session was opened in whose provider
    runs `jarvis acp`, by `t3_command` (T3 Code's own program), so T3 Code shows it at once.
    `t3_provider` names that provider's id in T3 Code; empty finds it in T3 Code's settings.
    Nothing happens when `t3_command` is not installed or no such thread exists: the
    announcement then waits for the next reply.
    """

    push_to_t3: bool = False
    t3_command: str = "t3"
    t3_provider: str = ""

    @field_validator("t3_command", "t3_provider")
    @classmethod
    def _plain_words(cls, value: str) -> str:
        plain = value.strip()
        if any(not c.isprintable() for c in plain) or plain.startswith("-"):
            msg = "must be one plain word or path, not starting with a dash"
            raise ValueError(msg)
        return plain


class CodingChatConfig(_Section):
    """What coding mode changes for a typed request, laid over `[chat]`.

    Only these limits change: room for long, written programming work and more thinking.
    Everything else stays as `[chat]` has it, and so does a limit that ships unset here
    (`None`: `memory_tokens`, `thinking_max`). A limit left out of the file takes the value shipped.
    `auto` lets the model move a typed request to coding mode itself when it is programming
    work, and back when that work is over.
    """

    max_steps: int | None = Field(default=60, ge=1, le=500)
    max_tool_calls: int | None = Field(default=120, ge=1, le=1000)
    max_seconds: float | None = Field(default=1800.0, ge=10, le=14400)
    reply_tokens: int | None = Field(default=8192, ge=64, le=65536)
    tool_text_chars: int | None = Field(default=20000, ge=500, le=200000)
    memory_tokens: int | None = Field(default=None, ge=0, le=200000)  # unset: the chat's own
    thinking: Effort | None = "medium"
    thinking_tokens: int | None = Field(default=2048, ge=32, le=32768)
    thinking_max: Effort | None = None
    thinking_raised_tokens: int | None = Field(default=4096, ge=32, le=32768)
    auto: bool = True


class CodingVoiceConfig(CodingChatConfig):
    """What coding mode changes for a request that is spoken, sent with `jarvis ask` or scheduled.

    Laid over `[agent]`, and small: such a request stays a quick command with its short memory.
    It gets room to write a file and a little thinking, nothing more. `auto` is off: a model
    switch in the middle of a spoken request is a long silence, and every spoken request after
    it would be answered by the coding model.
    """

    max_steps: int | None = Field(default=20, ge=1, le=500)
    max_tool_calls: int | None = Field(default=40, ge=1, le=1000)
    max_seconds: float | None = Field(default=300.0, ge=10, le=14400)
    reply_tokens: int | None = Field(default=4096, ge=64, le=65536)
    tool_text_chars: int | None = Field(default=None, ge=500, le=200000)
    memory_tokens: int | None = Field(default=None, ge=0, le=200000)
    thinking: Effort | None = "low"
    thinking_tokens: int | None = Field(default=512, ge=32, le=32768)
    thinking_raised_tokens: int | None = Field(default=2048, ge=32, le=32768)
    auto: bool = False


class CodingShellConfig(_Section):
    """`run_command` in coding mode (ADR 0033): a sandboxed shell in a project folder.

    Each command runs at most `timeout_s` seconds with `memory_max_mib` of memory, `cpu_percent`
    of one core and `tasks_max` processes and threads. `tool_paths` are folders of programs the
    sandbox may run besides the system's (bun's and node's installs); those that exist are put on
    its `PATH`, read-only.
    """

    enabled: bool = True
    timeout_s: float = Field(default=180.0, ge=5, le=600)
    memory_max_mib: int = Field(default=4096, ge=256, le=65536)
    cpu_percent: int = Field(default=400, ge=10, le=6400)
    tasks_max: int = Field(default=1024, ge=16, le=8192)
    # A command kept running in the background (a dev server) runs at most this long, and at most
    # `max_background` of them at once.
    background_max_s: float = Field(default=14400.0, ge=60, le=86400)
    max_background: int = Field(default=3, ge=0, le=10)
    tool_paths: Annotated[
        list[Annotated[str, StringConstraints(max_length=400)]], Field(max_length=16)
    ] = Field(
        default_factory=lambda: [
            "~/.bun/bin",
            "~/.local/share/mise/installs/bun/latest/bin",
            "~/.local/share/mise/installs/node/latest/bin",
        ]
    )


class CodingConfig(_Section):
    """Coding mode: what changes while Jarvis does programming work.

    The mode is switched with `jarvis model` and the chat's `/model`, and by the model itself
    where `chat.auto` or `voice.auto` allows it. In it `[coding.chat]` is laid over `[chat]` and
    `[coding.voice]` over `[agent]`, the prompt gains its part
    on programming work, and the model server runs `strata.coding_run_config` when one is set,
    with `context` tokens of context. Its model calls may each take `request_timeout_s`, since
    one call can write a whole file, and send no temperature (`temperature = "model"`, Strata's
    card sampling; before Strata 0.2.22 greedy on a run config that drafts with MTP) unless a
    number is set. A value left unset here (`expert_vram_gib`, `vram_reserve_mib` 0, an empty
    `memory_max`, `kv_resident`, `keep_in_ram`, `pictures`, `effort_position`) stays as `[model]`
    and `[strata]` have it.
    """

    chat: CodingChatConfig = Field(default_factory=CodingChatConfig)
    voice: CodingVoiceConfig = Field(default_factory=CodingVoiceConfig)
    # Back to the normal mode once coding mode went unused this long; 0 never.
    back_after_s: float = Field(default=1800.0, ge=0, le=604800)
    context: int = Field(default=65536, ge=2048, le=262144)
    # "model": the model's own sampling (Strata reads it from the model card); a number sets one.
    temperature: float | Literal["model"] | None = "model"
    request_timeout_s: float | None = Field(default=600.0, gt=0, le=600)  # unset: `[model]`'s
    vram_reserve_mib: VramReserve = 0
    expert_vram_gib: float | None = Field(default=None, ge=0, le=64)
    memory_max: str = Field(default="", pattern=r"^(\d+[KMGT]?)?$")
    kv_resident: KvResident | None = None
    keep_in_ram: bool | None = None
    pictures: bool | None = None
    effort_position: Literal["", "start", "end"] | None = None
    reasoning_budget_tokens: int = Field(default=4096, gt=0, le=32768)
    tools_off: list[SafeText] = Field(default_factory=list[str])  # not offered in coding mode
    write_roots: list[RootPath] = Field(default_factory=list[str])  # besides `files.write_roots`
    prompt: str = ""  # the owner's own instructions for programming work
    shell: CodingShellConfig = Field(default_factory=CodingShellConfig)


class BoundariesConfig(_Section):
    """Per-operation class overrides set by the owner, and whether Jarvis asks before acting.

    `bypass_consent` (the owner's choice, off by default since schema 2; a file from before keeps
    the old default, on) runs every action that would need a spoken yes without asking: `confirm`
    actions, actions after outside or file text, and requests heard in PC audio. With
    `bypass_floor` at `trifecta` (the default), a call that sends words off the PC while the
    conversation holds both outside text and file text is still asked about. A `strong` action
    still waits for the confirm key, except a `pc_shell` command that is not serious; a serious
    action is always asked about (ADR 0033), and an operation set to `deny` stays refused.
    Whatever the consent mode, at most `max_actions` side-effecting actions run in any
    `actions_window_s` seconds, counted across the voice service, the chat and `jarvis ask`
    together.
    """

    classes: dict[str, OpClassName] = Field(default_factory=dict[str, OpClassName])
    bypass_consent: bool = False
    bypass_floor: Literal["trifecta", "none"] = "trifecta"
    max_actions: int = Field(default=30, ge=1, le=10000)
    actions_window_s: float = Field(default=600.0, ge=1, le=86400)


class PrivacyConfig(_Section):
    """How long Jarvis keeps what it recorded about you, and how much of your words its log holds.

    `keep_days` is how long the audit log, the conversations, the chat archive, T3 Code's sessions,
    the shown pictures, the typed history, the output recordings and the wake clips are kept: older
    ones are deleted when Jarvis starts and, for the audit log, when it rotates; 0 keeps them for
    ever.
    Notes, reminders and your settings are kept until you remove them. `audit_text` "full" logs
    what was said and done in words; "digest" logs only the length and SHA-256 of those words.
    `transcripts` keeps each session's transcript whole (ADR 0036), for `keep_days` too.
    """

    keep_days: int = Field(default=30, ge=0, le=3650)
    audit_text: Literal["full", "digest"] = "full"
    transcripts: bool = True


class UpdateConfig(_Section):
    """Which release branch Jarvis follows, and whether its timer may apply updates."""

    branch: str = Field(default="main", pattern=r"^[A-Za-z0-9_][A-Za-z0-9_./-]*$")
    auto: bool = False


# A name in a plugin marketplace or plugin: lowercase letters, digits and hyphens.
_PLUGIN_NAME = r"[a-z0-9][a-z0-9-]{0,39}"
GITHUB_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}/[A-Za-z0-9._-]{1,100}")
_PRIVATE_SUFFIXES = (".local", ".internal", ".lan", ".localhost", ".home.arpa")
MAX_PLUGIN_URL_CHARS = 300
MIN_HOST_LABELS = 2


def _public_host(source: str) -> None:
    """Check that `source` is a plain https address of a public host.

    Raises:
        ValueError: it is not.
    """
    parts = urlsplit(source)
    host = (parts.hostname or "").lower()
    plain = (
        len(source) <= MAX_PLUGIN_URL_CHARS and parts.scheme == "https" and parts.port is None
    ) and (
        parts.username is None and parts.password is None and not parts.query and not parts.fragment
    )
    if not plain:
        msg = "must be owner/repo on GitHub or a plain https:// address of a Git repository"
        raise ValueError(msg)
    if not _URL_PATH.fullmatch(parts.path) or ".." in parts.path.split("/") or parts.path == "/":
        msg = "must name a repository on its host"
        raise ValueError(msg)
    try:
        ip_address(host)
    except ValueError:
        pass
    else:
        msg = "must name a host, not an IP address"
        raise ValueError(msg)
    labels = host.split(".")
    if (
        len(labels) < MIN_HOST_LABELS
        or not all(_DNS_HOST.fullmatch(label) for label in labels)
        or _NUMBER_LABEL.fullmatch(labels[-1])  # 127.1 and 0x7f.1 are addresses to the resolver
    ):
        msg = "must name a public host (a name with a dot and a top-level name that is no number)"
        raise ValueError(msg)
    if host.endswith(_PRIVATE_SUFFIXES):
        msg = "must be a public host, not one on this machine or its network"
        raise ValueError(msg)


def marketplace_url(source: str) -> str:
    """Return the HTTPS address Git clones for a marketplace or plugin source.

    A source is `owner/repo` (on github.com) or an `https://` address of a public host: no user
    name, no port, query or fragment, and no address or name that is plainly this machine or its
    network (an IP address, a name without a dot, `.local`, `.lan` and the like). Anything else
    raises `ValueError`.
    """
    _no_control(source)
    if GITHUB_REPO.fullmatch(source):
        return f"https://github.com/{source.removesuffix('.git')}.git"
    _public_host(source)
    return source


def _check_marketplace(source: str) -> str:
    marketplace_url(source)
    return source


MarketplaceSource = Annotated[str, AfterValidator(_check_marketplace)]
PluginRef = Annotated[str, StringConstraints(pattern=rf"^{_PLUGIN_NAME}@{_PLUGIN_NAME}$")]
SkillRef = Annotated[str, StringConstraints(pattern=rf"^{_PLUGIN_NAME}:{_PLUGIN_NAME}$")]
SkillArgument = Annotated[
    str, StringConstraints(max_length=40, pattern=r"^[A-Za-z0-9][A-Za-z0-9 ._,:=+/-]*$")
]


class PluginsAlwaysOn(_Section):
    """The plugin skills whose whole text is in a channel's instructions on every request."""

    chat: Annotated[list[SkillRef], Field(max_length=5)] = Field(default_factory=list[str])
    voice: Annotated[list[SkillRef], Field(max_length=5)] = Field(default_factory=list[str])
    # In coding mode (the chat and T3 Code) these are on instead of the chat's.
    coding: Annotated[list[SkillRef], Field(max_length=5)] = Field(default_factory=list[str])


class PluginsConfig(_Section):
    """Skills from plugin marketplaces in the Claude Code format (docs/adr/0027).

    Jarvis reads only a plugin's skills, never its code: see `plugins.py`. With no plugin
    `enabled` nothing is downloaded, whatever `marketplaces` lists.
    """

    marketplaces: Annotated[list[MarketplaceSource], Field(max_length=10)] = Field(
        default_factory=lambda: ["NecturaLabs/jarvis-plugins"]
    )
    enabled: Annotated[list[PluginRef], Field(max_length=20)] = Field(default_factory=list[str])
    always_on: PluginsAlwaysOn = Field(default_factory=PluginsAlwaysOn)
    # A skill's own setting, said under its heading: "ponytail:ponytail active: full".
    always_on_args: dict[SkillRef, SkillArgument] = Field(default_factory=dict[str, str])
    # Plugin skills left out of the catalog and of `read_skill` (an `always_on` one stays on):
    # the owner's own list, for skills that are no use to Jarvis, as `plugin:skill`.
    hide: Annotated[list[SkillRef], Field(max_length=60)] = Field(default_factory=list[str])
    auto_update: bool = True
    # Days a repository's new commit waits, counted from when Jarvis first saw it (never from the
    # commit's own date), before its text is used; `jarvis plugins review --accept` ends the wait.
    cooldown_days: int = Field(default=7, ge=0, le=90)


class Config(_Section):
    """The whole file."""

    model_config = ConfigDict(hide_input_in_errors=True)

    schema_version: int = SCHEMA_VERSION
    data_dir: SafePath = Field(default_factory=paths.default_data_dir)
    model: ModelConfig = Field(default_factory=ModelConfig)
    agent: AgentConfig = Field(default_factory=AgentConfig)
    chat: ChatConfig = Field(default_factory=ChatConfig)
    channels: ChannelsConfig = Field(default_factory=ChannelsConfig)
    strata: StrataConfig = Field(default_factory=StrataConfig)
    coding: CodingConfig = Field(default_factory=CodingConfig)
    spotify: SpotifyConfig = Field(default_factory=SpotifyConfig)
    audio: AudioConfig = Field(default_factory=AudioConfig)
    persona: PersonaConfig = Field(default_factory=PersonaConfig)
    owner: OwnerConfig = Field(default_factory=OwnerConfig)
    sing: SingConfig = Field(default_factory=SingConfig)
    clock: ClockConfig = Field(default_factory=ClockConfig)
    format: FormatConfig = Field(default_factory=FormatConfig)
    weather: WeatherConfig = Field(default_factory=WeatherConfig)
    research: ResearchConfig = Field(default_factory=ResearchConfig)
    browser: BrowserConfig = Field(default_factory=BrowserConfig)
    files: FilesConfig = Field(default_factory=FilesConfig)
    apps: AppsConfig = Field(default_factory=AppsConfig)
    shell: ShellConfig = Field(default_factory=ShellConfig)
    acp: AcpConfig = Field(default_factory=AcpConfig)
    boundaries: BoundariesConfig = Field(default_factory=BoundariesConfig)
    privacy: PrivacyConfig = Field(default_factory=PrivacyConfig)
    update: UpdateConfig = Field(default_factory=UpdateConfig)
    plugins: PluginsConfig = Field(default_factory=PluginsConfig)

    @model_validator(mode="after")
    def _model_endpoint(self) -> Self:
        """Keep the client pointed at the explicit remote endpoint.

        Raises:
            ValueError: the config sets model.base_url outside local mode.
        """
        if self.strata.mode != "local" and self.model.base_url:
            msg = "remove model.base_url when using strata.url or backend mode"
            raise ValueError(msg)
        return self

    def strata_url(self) -> str:
        """Return the server's OpenAI API base, including the /v1 prefix."""
        if self.strata.mode == "remote":
            url = self.strata.url.rstrip("/")
            return url if urlsplit(url).path.endswith("/v1") else f"{url}/v1"
        listen = self.strata.listen
        host = f"[{listen}]" if ":" in listen else listen
        return f"http://{host}:{self.strata.port}/v1"

    def model_base_url(self) -> str:
        """Return the endpoint used by the agent (model.base_url is a local-only override)."""
        return self.model.base_url or self.strata_url()


class ConfigError(Exception):
    """The config file is unreadable or invalid."""


def load(path: Path | None = None) -> Config:
    """Read and validate the config; a missing file gives the defaults.

    Raises:
        ConfigError: the file is not valid TOML, has an unknown or newer schema version or fails
            validation.
    """
    path = path or paths.config_file()
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Config()
    except tomllib.TOMLDecodeError as exc:
        msg = f"{path}: {exc}"
        raise ConfigError(msg) from exc
    try:
        config_migrate.migrate(raw)
        cfg = Config.model_validate(raw)
    except ValueError as exc:  # MigrationError included
        msg = f"{path}: {exc}"
        raise ConfigError(msg) from exc
    return _without_derived_url(cfg)


def pending_migration(path: Path | None = None) -> config_migrate.Migration | None:
    """Return what loading the file changes when it is older than this release, else None.

    Nothing is written: the next save writes the result (`jarvis update` saves it at once).

    Raises:
        ConfigError: the file is not valid TOML or its schema version is unknown.
    """
    path = path or paths.config_file()
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
        done = config_migrate.migrate(raw)
    except FileNotFoundError:
        return None
    except (tomllib.TOMLDecodeError, ValueError) as exc:
        msg = f"{path}: {exc}"
        raise ConfigError(msg) from exc
    return done if done.pending else None


def backup_file(path: Path, version: int) -> Path:
    """Where `save` keeps a file of an older schema version before writing over it."""
    return path.with_name(f"{path.name}.v{version}.bak")


def _keep_older(target: Path, text: str) -> None:
    """Copy a file of an older schema version aside once, so a rollback can read it again."""
    try:
        version = config_migrate.file_version(tomllib.loads(text))
    except tomllib.TOMLDecodeError, ValueError:
        return  # `load` refuses it anyway
    backup = backup_file(target, version)
    if version < SCHEMA_VERSION and not backup.exists():
        write_atomic(backup, text, 0o600)


def _without_derived_url(cfg: Config) -> Config:
    """Drop a saved model URL that only repeats the one derived from Strata's port.

    Older versions saved the derived URL; kept, it would pin the model to that port when the
    Strata port is changed later.
    """
    if cfg.model.base_url != cfg.strata_url():
        return cfg
    return cfg.model_copy(update={"model": cfg.model.model_copy(update={"base_url": ""})})


def dumps(config: Config, text: str = "") -> str:
    """Return the config as TOML: `text` (a config file) changed to say `config`.

    Only what differs from the file is written. A key the file lacks is added only when its value
    is not the default, and a key whose value goes back to the default is taken out, so a later
    release's defaults reach the install; everything else in the file, comments included, stays
    as the owner wrote it.
    """
    doc = tomlkit.parse(text) if text.strip() else tomlkit.document()
    if "schema_version" not in doc:
        doc["schema_version"] = SCHEMA_VERSION
    _merge(doc, config, Config(), keep=frozenset({"schema_version"}))
    return tomlkit.dumps(doc)


def _merge(
    table: MutableMapping[str, Any],
    model: BaseModel,
    default: BaseModel,
    *,
    keep: frozenset[str] = frozenset(),
) -> None:
    """Make the TOML `table` say `model`, writing as little as `dumps` says.

    A section is merged key by key, since loading fills what it lacks from the defaults. Any
    other value, a mapping included (`apps.programs`), is written whole, since it is read whole.
    """
    values = model.model_dump(mode="json")
    defaults = default.model_dump(mode="json")
    for key in [key for key in table if key not in values]:
        del table[key]  # a key this version no longer has
    for key, value in values.items():
        section = getattr(model, key)
        if isinstance(section, BaseModel):
            if key not in table and value == defaults[key]:
                continue
            if not isinstance(table.get(key), MutableMapping):
                table[key] = tomlkit.table()
            _merge(table[key], section, cast("BaseModel", getattr(default, key)))
        elif key in table:
            if _plain(table[key]) == value:
                continue
            if value == defaults[key] and key not in keep:
                del table[key]
            else:
                table[key] = value
        elif value != defaults[key]:
            table[key] = value


def _plain(item: object) -> object:
    """Return a TOML item's plain value."""
    unwrap = getattr(item, "unwrap", None)
    return unwrap() if callable(unwrap) else item


SAVE_LOCK_WAIT_S = 5.0  # how long a save waits for another one to finish


def lock_file(path: Path | None = None) -> Path:
    """Return the file whose lock makes saves of the config file one at a time."""
    target = path or paths.config_file()
    return target.with_name(f".{target.name}.lock")


def _changed(current: BaseModel, base: BaseModel, config: BaseModel) -> BaseModel:
    """Return `current` with what `config` changed from `base`, and nothing else.

    A section is merged key by key, and so is a table (`boundaries.classes`): an entry `config`
    did not touch keeps what `current` holds. Any other value `config` changed is taken whole.
    """
    updates: dict[str, object] = {}
    for key in type(config).model_fields:
        mine, was = getattr(config, key), getattr(base, key)
        if mine == was:
            continue
        here = getattr(current, key)
        if (
            isinstance(mine, BaseModel)
            and isinstance(was, BaseModel)
            and isinstance(here, BaseModel)
        ):
            updates[key] = _changed(here, was, mine)
        elif isinstance(mine, dict) and isinstance(was, dict) and isinstance(here, dict):
            updates[key] = _changed_entries(
                cast("dict[object, object]", here),
                cast("dict[object, object]", was),
                cast("dict[object, object]", mine),
            )
        else:
            updates[key] = mine
    return current.model_copy(update=updates)


def _changed_entries(
    current: dict[object, object], base: dict[object, object], config: dict[object, object]
) -> dict[object, object]:
    """Return `current` with the entries `config` added, changed or took out since `base`."""
    merged = dict(current)
    merged.update(
        {key: value for key, value in config.items() if key not in base or base[key] != value}
    )
    for key in base:
        if key not in config:
            merged.pop(key, None)
    return merged


def _lock(fd: int, target: Path) -> None:
    """Lock the config's lock file, waiting `SAVE_LOCK_WAIT_S` at most.

    Raises:
        TimeoutError: another process held it all that time (a save stuck on a hung mount);
            the save fails rather than hang its caller, the chat's settings screen included.
    """
    deadline = time.monotonic() + SAVE_LOCK_WAIT_S
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if time.monotonic() >= deadline:
                msg = f"{target} stayed locked for {SAVE_LOCK_WAIT_S} s"
                raise TimeoutError(msg) from None
            time.sleep(0.02)
        else:
            return


def save(config: Config, path: Path | None = None, *, base: Config | None = None) -> None:
    """Write the config file in one step, so a reader never sees half of it.

    The file is private (0600) in a private folder (0700), whatever it was before: it names the
    owner's apps, folders and accounts, though it holds no secret.

    `base` is the config the caller started from. With it, only what `config` changed from `base`
    is written, on top of what the file says now, so another command's save in between (a consent
    switch, say) is not undone. The file is read, checked and written under one lock. Without
    `base`, the file says exactly `config`; with it, a file that is not valid is refused as `load`
    refuses it.
    """
    target = path or paths.config_file()
    private_folder(target.parent)
    fd = os.open(lock_file(target), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        _lock(fd, target)
        try:
            text = target.read_text(encoding="utf-8")
        except FileNotFoundError:
            text = ""
        if text.strip():
            _keep_older(target, text)
        if base is not None:
            # Checked again whole: two saves may each be valid alone and not together.
            merged = _changed(load(target), base, config)
            config = Config.model_validate(merged.model_dump())
        write_atomic(target, dumps(config, text), 0o600)
    finally:
        os.close(fd)  # closing the file drops the lock
