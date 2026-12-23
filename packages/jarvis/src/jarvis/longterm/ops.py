"""Names and words of long-term memory (ADR 0040) that the agent and the tools share.

The tools and what a request recalls are `jarvis_host.rustmemory`.
"""

from dataclasses import dataclass
from typing import Final

from jarvis import contract
from jarvis.operations import Result
from jarvis.wording import UNCERTAIN, line

SAVE_NAME = "memory_save"
SEARCH_NAME = "memory_search"
FORGET_NAME = "memory_forget"
EMPTY = "empty-memory"  # `Request.told`: a search found the store empty, in this request
_UNKNOWN: Final[dict[str, str]] = contract.MEMORY_TOOLS["unknown"]


@dataclass(frozen=True, slots=True)
class Recalled:
    """What long-term memory adds to one request: `text` after its words ("" for nothing).

    `ids` are the memories given, for the audit log. `outside` says one of them was saved while
    outside text was in the conversation: the request then holds outside text.
    """

    text: str = ""
    ids: tuple[int, ...] = ()
    outside: bool = False


def uncertain(what: str, **about: object) -> Result:
    """Return the answer for a change that was sent and got no answer. It is never sent again.

    `what` is its name in `unknown` of `contracts/memory_tools.json`, and `about` fills it in.
    """
    reason = _UNKNOWN[what].format(**about)
    return Result(line(UNCERTAIN, reason, _UNKNOWN["step"]), ok=False, uncertain=True)
