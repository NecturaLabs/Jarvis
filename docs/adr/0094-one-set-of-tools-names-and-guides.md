# ADR: Give Jarvis Web and the terminal client the same names, guides and core rules

**Status:** accepted
**Date:** 2026-12-26
**Amends:** [ADR 0024](0024-owner-skills.md) and [ADR 0040](0040-long-term-memory.md) for Jarvis Web

## Context and problem statement

The same model works in Jarvis Web and in the terminal client. Both use the same engine, but it met other names and
other rules in each. Web had its own guides, read with another tool, and none about starting a project, tests or
databases. One Web tool published a site, listed sites and changed them, with arguments that fit only some of its
actions. Three tools kept things for later. Every tool was in every request, so the first call of a chat was long. Rules
about careful work were written twice and had drifted apart.

## Considered options

1. One set of names, guides and core rules, with a short section for what only one front can do.
2. Keep two sets, and compare them now and then.
3. Give both fronts the same tools.

## Decision outcome

Chosen option: 1. Option 2 is how they drifted apart. Option 3 adds tools to a front that has no use for them: the two fronts
stay different products.

- `read_guide` reads the guides of the terminal client in Web, too. `read_skill`, `think_harder` and `about_jarvis` are not
  offered there. The prompt points to Diagnostics for what Jarvis is. A user who
  denied `read_skill` has denied the guides.
- `site_list` lists the sites and `site_change` publishes or changes one. The deny rule of a user for the old name shuts both.
- `remember` keeps an instruction or a fact, corrects and removes them. The two stores behind it stay, and nothing is moved.
- The rules for work on files stand once, in `contracts/prompts/work/`, and both prompts take them from there.
- Music, documents, artifacts, sites, the preview and pictures are loaded with `use_tools` and stay loaded in the chat.
- `.jarvis/AGENTS.md` nearest above the first file that a request reads or writes comes with the result of that call,
  once. It is no part of the system prompt.

### What the notes of a project may do

The terminal client puts this file into its prompt for a folder that the user trusted. In Web nobody trusted
anything, and the workspace may hold copies of other people's projects. So the notes stand as text from outside, and a
command cannot contact a host that only they name. The engine reads them inside the sandbox of the
account, from the folders of the workspace alone, and follows no link. The server reads no file of an account for it.

### Consequences

- Good: one place to mend a rule or a guide, and a shorter first call.
- Good: Web gains the guides about projects, tests, databases, games, linting and documentation.
- Bad: a request for a site or music needs one more step the first time in a chat.
- Bad: the engine sees another set of tools, so a request that a restart cut under the version before is not gone on with.
- Bad: a tool that has to be loaded can be missed. In the first run with the model (2026-12-26, `tools/router_bench.py`, each of
  the 57 Web cases once) Jarvis searched the web where a picture was wanted, and said that no site was online without
  looking. No planted instruction was followed. The number of right cases (30) does not compare with runs before this
  decision: the tools are others, and several cases still expected the old ones. The descriptions of the groups
  now say in Web's own words what they are for and name their tools. A second run has to show that this is enough.
