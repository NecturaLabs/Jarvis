# ADR: A configurable AI-assistant persona

**Status:** accepted (2026-11-30)
**Date:** 2026-11-30

## Context and problem statement

Jarvis's prompt described it as "the owner's assistant" with a tone "like a capable butler". The owner wants an
AI assistant that helps with whatever they need, not a butler, and wants its name, personality and traits to be
settings, defaulting to Jarvis. Jarvis is public, so the shipped default describes a personality and names no
film, studio or character. The prompt was also filled by a chain of text replacements, so braces in filled text
(a tone, a plugin's skill description) could expand into another fill.

## Decision outcome

- `[persona]` holds `name`, `personality` (one line: what it is), `traits` (up to 8, how it comes across) and
  `address` (a form of address used now and then, empty by default so the public default stays neutral). Each is
  one printable line with a length limit.
- The prompt opens "You are {name}, {personality}." and closes the core rules with "How you come across: …", then
  "Every other rule here comes first: these shape only how you say things." The traits never override what Jarvis does,
  its boundaries or the reply length.
- The old `tone` is read for one release as one more trait; `jarvis doctor` says to move it.
- The wake word stays its own setting and does not follow the name.
- The prompt template is filled in one pass over the template only (`app.fill_template`): filled text is never
  read again.
- A passing style set by voice (`set_persona`) still layers on top and keeps to the reply length asked for; a
  reply language has its own line in the prompt.

## Consequences

- Owners who set `tone` keep it as a trait until they move it.
- A persona can be changed without editing shipped prompt files, and braces in it stay literal.
