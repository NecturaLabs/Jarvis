# ADR: The owner's details are settings Jarvis may change when the owner asks

**Status:** accepted 2026-12-03 as built
**Date:** 2026-12-02

## Context and problem statement

The owner asked on 2026-12-02 for their own details to be configurable, never pushed to git, and for Jarvis to
change them when asked. Until then a detail such as the owner's name could only be a free-text note
(`remember`, `jarvis.notes`), which the owner cannot see or edit as a setting, and `[persona]`
([ADR 0034](0034-configurable-persona.md)) describes Jarvis, not the owner. Jarvis is public
(GPL-3.0-or-later), so nothing about any owner may be in the code or its defaults. No tool had changed the config
file before; `jarvis update` and the plugin sync save it through `config.save`, which changes only what differs
and keeps the owner's comments.

## Considered options

1. An `[owner]` section in the owner's config file, empty by default, and a typed core tool,
   `set_owner_details`, that saves the fields it is given through `config.save`.
2. Keep details as `remember` notes: no setting to read or edit, and a name is one note among standing
   instructions.
3. A separate private state file written only by Jarvis: not a setting the owner edits beside the rest.

## Decision outcome

Chosen option: 1, because it is the only one that makes the details settings the owner can see and edit and
Jarvis can change.

- `[owner]` holds `name`, `pronouns`, `birthday` (in the owner's own words) and `about` (one line they want
  Jarvis to know). Each is one printable line with a length limit (60, 30, 30 and 300 characters). The defaults
  are empty, so the shipped code holds nothing about anyone; the file lives in the owner's config folder, outside
  the repository.
- The details that are set are read into every request's instructions, by voice and in the chat, before the
  notes. They are read again from the file once it changes, so an edit by hand or by the tool reaches the next
  request without a restart; a file that stops being valid keeps the last good details.
- `set_owner_details` takes only the fields that change; an empty string clears one. It saves only the
  `[owner]` section, on top of what the file says at the time, under the config's own lock, and keeps the file
  private (0600).
- Only the owner's own request may call it: not a request heard in PC audio, even under the owner's authority,
  and not a scheduled one. With outside text in the request or the conversation it remembers, a call is serious
  ([ADR 0033](0033-serious-actions-and-coding-commands.md)): it is asked about even with consent bypassed,
  as `remember` is.
- It is a core tool, so the first call grows by 160 estimated tokens (16,497 to 16,657); the ceiling in
  `tests/test_prompt_size.py` is 16,700.
- Jarvis changes no other setting this way: this is not a general config tool.

## Consequences

- **Good:** the owner sees and edits their details as settings; Jarvis keeps them when told; they hold across
  conversations, sessions and restarts.
- **Bad:** every request costs 160 more tokens in tool schemas, plus the details that are set. Whether the
  local model picks `set_owner_details` over `remember` for a name is not yet measured in the tool benchmark.
  Details already kept as notes stay notes until the owner moves them.

## Related

- [ADR 0034](0034-configurable-persona.md): `[persona]`, who Jarvis is
- [ADR 0033](0033-serious-actions-and-coding-commands.md): serious calls, asked about even with consent bypassed
- `packages/jarvis-host/src/jarvis_host/owner.py`, `packages/jarvis/src/jarvis/config.py` (`OwnerConfig`), `packages/jarvis-host/src/jarvis_host/notes.py`, `docs/configuration.md`
