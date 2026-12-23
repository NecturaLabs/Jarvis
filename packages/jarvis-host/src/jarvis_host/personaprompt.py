"""The persona's lines in the system prompt: who Jarvis is and how it comes across.

`identity_line` opens the prompt and `persona_block` sits under its rules
(`jarvis_host.app.system_prompt`). A browser chat (`WEB_VIA`) is told the personality its user
wrote as their description, not as what it is; the browser chat's local preview uses the same
lines (`jarvis_host.webchat.chat`).
"""

import re
from typing import TYPE_CHECKING, Final

from jarvis.contract import PROMPT

if TYPE_CHECKING:
    from collections.abc import Iterable

    from jarvis.config import PersonaConfig

WEB_VIA = "web"  # the browser chat's agent (`jarvis_host.webchat`), whose user writes the persona
_OWNER_PHRASE = re.compile(r"\b([Tt])he(\s+)owner\b")
_PERSONA: Final = PROMPT["persona"]
_RULES: Final[dict[str, dict[str, str]]] = PROMPT["rules"]
_DEFAULT_DESKTOP_PERSONALITY: Final[str] = _PERSONA["desktop"]
WEB_PERSONALITY: Final[str] = _PERSONA["web"]
_LOYALTY: Final[dict[str, str]] = _PERSONA["loyalty"]


def web_personality(persona: PersonaConfig) -> str:
    """Use the workspace description in Web settings and the prompt, including older defaults."""
    if persona.personality == _DEFAULT_DESKTOP_PERSONALITY:
        return WEB_PERSONALITY
    return persona.personality


def for_browser_user(text: str) -> str:
    """Apply non-owner browser audience wording to shipped template text only."""
    return _OWNER_PHRASE.sub(r"\1he\2user", text).replace("- Owner:", "- User:")


def browser_audience(*, owner: bool) -> str:
    """Describe the verified browser audience; this instruction grants no tool authority."""
    said = PROMPT["audience"]
    return said["said"].format(audience=said["owner" if owner else "user"])


def browser_wording(core: str, style: str, *, owner: bool) -> tuple[str, str]:
    """Apply audience wording to shipped templates, never to supplied content or tool data."""
    if not owner:
        core = for_browser_user(core)
        style = for_browser_user(style)
    return core, f"{browser_audience(owner=owner)}\n\n{style}"


def identity_line(persona: PersonaConfig, *, described: bool = False) -> str:
    """Return the prompt's first sentence: the persona's name and what it is.

    With `described` (a browser chat, whose user writes the personality) the sentence is the
    name alone, and the personality is a description under the rules (`persona_block`).
    """
    what = persona.personality.strip().rstrip(".")
    said = _PERSONA["identity" if what and not described else "name"]
    return said.format(name=persona.name, what=what)


def persona_block(persona: PersonaConfig, *, described: bool = False, owner: bool = True) -> str:
    """Return how the persona comes across, its form of address, and that the rules come first.

    With `described`, a personality the user customized is given here as their description of how
    the assistant comes across, not as what it is (`identity_line`), and replies made under an
    earlier name or personality, sent back as the chat's history, are said not to bind it.
    """
    lines: list[str] = []
    traits = persona.all_traits()
    if described and not owner:
        traits = tuple(
            _LOYALTY["web"] if trait == _LOYALTY["desktop"] else trait for trait in traits
        )
    if traits:
        lines.append(_PERSONA["traits"].format(traits="; ".join(traits)))
    if described:
        description = web_personality(persona)
        if description == WEB_PERSONALITY:
            lines.append(description)
        elif what := description.strip().rstrip("."):
            lines.append(_PERSONA["described"].format(what=what))
        lines.append(_PERSONA["earlier"].format(name=persona.name))
    if persona.address:
        person = "user" if described else "owner"
        lines.append(_PERSONA["address"].format(person=person, address=persona.address))
    if lines:
        lines.append(_PERSONA["last"])
    return "\n".join(lines)


def voice_note(gender: str) -> str:
    """Return the prompt's note on how Jarvis refers to itself in a voice of `gender`.

    "" for a voice that is neither "female" nor "male" (a mixed blend, an unlabelled RVC voice).
    """
    if gender not in {"female", "male"}:
        return ""
    said = PROMPT["voice"]
    pronouns, forms = said[gender]
    return said["said"].format(gender=gender, pronouns=pronouns, forms=forms)


ABILITIES: Final[list[list[str]]] = PROMPT["abilities"]["desktop"]
WEB_ABILITIES: Final[list[list[str]]] = PROMPT["abilities"]["web"]
PICTURES_SEEN: Final[str] = PROMPT["pictures"]["seen"]
PICTURES_SEEN_WEB: Final[str] = PROMPT["pictures"]["seen_web"]
PICTURES_UNSEEN: Final[str] = PROMPT["pictures"]["unseen"]
HEARD_ALOUD: Final[str] = PROMPT["hearing"]["aloud"]
PRINTED: Final[str] = PROMPT["hearing"]["printed"]


def abilities_sentence(names: Iterable[str] | None, *, web: bool = False) -> str:
    """Return the sentence naming what the offered tools can do."""
    offered = None if names is None else frozenset(names)
    table = WEB_ABILITIES if web else ABILITIES
    can = [what for tool, what in table if offered is None or tool in offered]
    can.append(PROMPT["abilities"]["always"])
    listed = ", ".join(can[:-1]) + f" and {can[-1]}" if len(can) > 1 else can[0]
    return PROMPT["abilities"]["said"].format(listed=listed)


SHARED_CHANNELS_RULE: Final[str] = PROMPT["shared_channels"]
# Web chat never sings (its worker offers no `sing`), so its prompt has no word on singing.
DESKTOP_SING_RULE: Final[str] = PROMPT["sing"]
WEB_ABOUT_RULE: Final[str] = _RULES["about_rule"]["web"]


def undo_rule(*, web: bool, offered: frozenset[str] | None) -> str:
    """Return the undo rule, matching desktop bytes exactly when `web` is False."""
    queues = offered is None or "spotify_queue" in offered
    kind = ("web" if queues else "web_without_queue") if web else "desktop"
    return _RULES["undo_rule"][kind]


def channel_prompt_fill(
    *, web: bool, shared_channels: bool, offered: frozenset[str] | None
) -> dict[str, str]:
    """Return what fills the template's places that differ between the desktop and the web."""
    previews = offered is None or "browser_preview" in offered
    return {
        **{rule: said["web" if web else "desktop"] for rule, said in _RULES.items()},
        "undo_rule": undo_rule(web=web, offered=offered),
        "site_check": PROMPT["site_check"] if previews else "",
        "shared_channels": SHARED_CHANNELS_RULE if shared_channels else "",
        "sing_rule": "" if web else DESKTOP_SING_RULE,
    }
