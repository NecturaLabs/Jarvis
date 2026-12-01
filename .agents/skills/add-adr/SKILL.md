---
name: add-adr
description: How to record a consequential Jarvis decision as an architecture decision record - copy docs/adr/template.md, number it, fill it in, index it, and amend an accepted record by a dated section or a new record that links back. Use when a change settles a decision with alternatives (a product rule, a boundary, a dependency or model choice, a change of an earlier ADR), before the code that depends on it merges.
---

# Add or amend an ADR

A record answers "why", at a date, for someone who was not there. It is for a decision with real alternatives
and lasting consequences, not for a bug fix or a setting. The format is `docs/adr/template.md`; the index and
the rule for changing a record are in `docs/adr/README.md`; `tools/check_docs.py` checks both.

## A new record

1. **Number and name it.** The next free number, four digits: `docs/adr/` plus `NNNN-short-name.md` (look at
   `ls docs/adr`). Copy `docs/adr/template.md` there.
2. **Fill it in from the facts**, not from memory: the title line `# ADR: <decision>`; `**Status:**` `proposed`
   (the owner turns it to `accepted`, with a date, when they confirm; never mark your own proposal accepted);
   `**Date:**` today (UTC); `Context and problem statement` with the product rules, earlier records and
   measurements that bear on it, each with its date; `Considered options`; `Decision outcome` (what changes, what
   stays, what Jarvis will not do); `Consequences` with the bad ones and what is unmeasured; `Related`. Link
   records as `[ADR 0002](0002-typed-operation-policy.md)` and name code by path and symbol.
3. **Index it.** Add the row to the table in `docs/adr/README.md`; its status word is the record's first
   status word, which the check compares.
4. **Make the docs true.** The decision shows in `docs/configuration.md`, `docs/plan.md` or `docs/architecture.md`
   where it applies, and the change goes in `CHANGELOG.md` (Unreleased) when behaviour changes.
5. **Words.** Plain and short, no filler; run `jarvis-slop-check` on the record.

## Changing an accepted record

Never edit its decision text. Either:

- **a dated amendment** at the end of the same record, `## Amendment (YYYY-MM-DD): what changed`, when the
  decision stands and something is added or measured; and say so on the Status line (`accepted (...); amended
  YYYY-MM-DD (below): ...`) and in the index row; or
- **a new record** with `**Supersedes:**` or `**Amends:**` linking the old one, when the decision itself
  changes; the old record's Status line then says `superseded by` or `amended by` with the new link.

## Done

`uv run python tools/check_docs.py` prints no problem; the index row and the record agree; every document the
decision touches says the same thing; the record's `proposed` or `accepted` status is the owner's, not yours,
and the report says which it is waiting for.
