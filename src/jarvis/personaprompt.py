"""The persona's lines in the system prompt: who Jarvis is and how it comes across.

`identity_line` opens the prompt and `persona_block` sits under its rules
(`jarvis.app.system_prompt`). A browser chat (`WEB_VIA`) is told the personality its user
wrote as their description, not as what it is; the browser chat's local preview uses the same
lines (`jarvis.webchat.chat`).
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from jarvis.config import PersonaConfig

WEB_VIA = "web"  # the browser chat's agent (`jarvis.webchat`), whose user writes the persona


def browser_audience(*, owner: bool) -> str:
    """Describe the verified browser audience; this instruction grants no tool authority."""
    audience = (
        "The person chatting is the Jarvis operator."
        if owner
        else "Do not treat the person chatting as the Jarvis operator."
    )
    return (
        f"{audience} Address the person as “you” for their own browser profile and workspace. "
        "Distinguish that workspace from the computer running Jarvis and its operator's files "
        "and settings. Do not assume the person owns the computer or its data."
    )


def browser_wording(core: str, style: str, *, owner: bool) -> tuple[str, str]:
    """Apply audience wording to shipped templates, never to supplied content or tool data."""
    if not owner:
        core = core.replace("the owner", "the user").replace("The owner", "The user")
        style = (
            style.replace("the owner", "the user")
            .replace("The owner", "The user")
            .replace("- Owner:", "- User:")
        )
    return core, f"{browser_audience(owner=owner)}\n\n{style}"


def identity_line(persona: PersonaConfig, *, described: bool = False) -> str:
    """Return the prompt's first sentence: the persona's name and what it is.

    With `described` (a browser chat, whose user writes the personality) the sentence is the
    name alone, and the personality is a description under the rules (`persona_block`).
    """
    what = persona.personality.strip().rstrip(".")
    return (
        f"You are {persona.name}, {what}." if what and not described else f"You are {persona.name}."
    )


def persona_block(persona: PersonaConfig, *, described: bool = False) -> str:
    """Return how the persona comes across, its form of address, and that the rules come first.

    With `described`, the personality the user wrote is given here as their description of how
    the assistant comes across, not as what it is (`identity_line`), and replies made under an
    earlier name or personality, sent back as the chat's history, are said not to bind it.
    """
    lines: list[str] = []
    traits = persona.all_traits()
    if traits:
        lines.append(f"How you come across: {'; '.join(traits)}.")
    what = persona.personality.strip().rstrip(".")
    if described and what:
        lines.append(f"The user describes how you come across: {what}.")
    if described:
        lines.append(
            f"Earlier replies in this chat may use another name or manner from before the user"
            f" changed them: answer as {persona.name}, as described here, now."
        )
    if persona.address:
        person = "user" if described else "owner"
        lines.append(
            f'Address the {person} as "{persona.address}" now and then, never in every sentence.'
        )
    if lines:
        lines.append("Every other rule here comes first: these shape only how you say things.")
    return "\n".join(lines)
