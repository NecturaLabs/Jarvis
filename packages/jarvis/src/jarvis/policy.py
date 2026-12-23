"""Boundaries enforced in code: typed operations, default deny, provenance on every message part.

Nothing is asked before an action (the owner, 2026-12-02; ADR 0041). A call runs unless the owner
switched its tool off (`deny`, which is not even offered to the model) or the agent refuses it for
who asked: PC audio without the owner's grant, or a serious call that may be PC audio's. The
decision table is plain data (`decide`), so tests cover it row by row.
"""

import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

from jarvis import contract
from jarvis.redact import TYPING, named_plainly

if TYPE_CHECKING:
    from collections.abc import Mapping


class OpClass(StrEnum):
    """Whether an operation may run: on (`safe`), or switched off by the owner (`deny`)."""

    SAFE = "safe"
    DENY = "deny"


class Origin(StrEnum):
    """Where a message part came from."""

    SYSTEM = "system"
    OWNER_SPEECH = "owner_speech"
    PC_AUDIO = "pc_audio"
    MODEL = "model"
    TOOL_STATUS = "tool_status"
    SPOTIFY = "spotify"
    WEB = "web"
    FILE = "file"
    PICTURE = "picture"  # a picture the owner shared: what it shows was made by anyone
    PROCESS = "process"  # program names and window titles: other programs' words
    SHELL = "shell"  # a shell command's output: anything the owner's user can read or reach
    OS_SKILL = "os_skill"  # Omarchy's guides: shipped OS text written for coding agents
    PLUGIN_SKILL = "plugin_skill"  # a plugin's skill read on request: third-party text (ADR 0027)
    # Read back from an earlier session, or a memory saved beside outside text (ADR 0040): the
    # owner's words, a page's, anyone's.
    TRANSCRIPT = "transcript"


TRUSTED_ORIGINS = frozenset({Origin.SYSTEM, Origin.OWNER_SPEECH, Origin.TOOL_STATUS})
# Outside text from this PC itself: the owner's files, command output, program listings and the
# skills they installed. Text from off the PC (a page, a message, a paste, a picture, PC audio, a
# song's details, an earlier session read back) is not among them.
ON_THE_PC = frozenset(map(Origin, contract.GATE["origins"]["on_the_pc"]))
# What a file holds or a command printed: an address in it is given, as one in the owner's words is.
GIVES_ADDRESSES = frozenset(map(Origin, contract.GATE["origins"]["gives_addresses"]))


class Classified(Protocol):
    """What the policy reads from an operation."""

    @property
    def name(self) -> str:
        """The operation's name."""
        ...


class Verdict(StrEnum):
    """The outcome of a policy decision."""

    RUN = "run"
    DENY = "deny"


@dataclass(frozen=True, slots=True)
class Decision:
    """A verdict and the reason for it, as recorded in the audit log."""

    verdict: Verdict
    reason: str
    op_class: OpClass | None


_SALT = secrets.token_bytes(32)


def action_hash(op_name: str, args: Mapping[str, object]) -> str:
    """Return the identity of one exact action: the operation and its canonical arguments."""
    if (key := TYPING.get(op_name, "")) in args:  # a digest of a password could be guessed from
        args = {**args, key: hmac.digest(_SALT, str(args[key]).encode(), "sha256").hex()}
    canonical = json.dumps({"op": op_name, "args": args}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def effective_class(op: Classified, overrides: Mapping[str, str]) -> OpClass:
    """Return the owner's class for the operation if set, else `safe`: every tool ships on."""
    override = overrides.get(op.name)
    return OpClass(override) if override in OpClass._value2member_map_ else OpClass.SAFE


def decide(op: Classified | None, name: str, overrides: Mapping[str, str]) -> Decision:
    """Decide whether a validated tool call may run or is refused: off, or unknown."""
    if op is None:
        named = f" {name!r}" if named_plainly(name) else ""  # it goes into the audit log
        return Decision(Verdict.DENY, f"unknown operation{named}", None)
    cls = effective_class(op, overrides)
    verdict = Verdict.RUN if cls is OpClass.SAFE else Verdict.DENY
    return Decision(verdict, f"class {cls.value}", cls)
