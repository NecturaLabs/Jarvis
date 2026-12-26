# ADR: Ask about nothing in Jarvis Web but what others will see

**Status:** accepted
**Date:** 2026-12-25
**Amends:** [ADR 0067](0067-the-workspace-is-the-limit.md), whose check of what a request may change goes away

## Context and problem statement

Before the first edit or command of a request, the model was asked what the user's words let it change. The answer
refused edits, made commands read-only or kept them in one folder. A private site had six more holds: a preview, a
second question whether the work was complete, no failed call in the request, no open task, nothing looked at since, and a
label for every action. All of that happens in a workspace that nobody else sees. The checks cost a model call each, and they
stopped work that the user had asked for. The owner decided that the user's own workspace needs no
permission, and that only what others will see is asked about.

The owner also set the other limit: nothing that a user does or may do in Jarvis Web happens outside the
workspace and the sandbox of their account.

## Considered options

1. Remove every question about the user's own workspace. Keep the questions about what others see, and all limits of the sandbox.
2. Keep the check for edits and commands, and drop only the holds on private sites.
3. Bring the permission modes of the terminal client to Web.

## Decision outcome

Chosen option: 1. The sandbox decides what can be reached, and the user's words decide what others see. Option 2 keeps a model
call before the first change of every request. Option 3 asks people about changes to files that only they have.

What goes away decided whether a change in the workspace was wanted. None of it decided what can be reached:

| Gate that is gone | What it did | What limits the reach, before and now |
|---|---|---|
| The label before edits and commands | refused both after "change nothing" | file tools take paths inside `/workspace` only and follow no link out of it. A command sees what its own sandbox mounts |
| "Only this file" and "only this project" | refused other files of the workspace, or made commands read-only | the same |
| "No commands" | refused `run_command` | the same, with the command's own way out and its limits of traffic, time and processors |
| Preview before a private site | asked for a look at the build | `build` takes one folder of the workspace, refuses links, credential files and what is over its size, and needs an `index.html` |
| Completeness, failed calls, open tasks | held a private site back | a private site is served to its account only |
| Label for actions on a private site | refused rename, stop, resume, rollback | the store finds a site by its account |
| The label an instruction to remember needed | refused notes in other words | the words must be the user's own. Notes lie in the account's profile |

What stays:

- Making a site public, and any change to one that is public, needs the user's own words in this request and the fingerprint of
  the build that they were said about. What else is unfinished is told and holds nothing back.
- After text from outside was read, a host that only this text named is refused, and for testers the filters judge each
  host that a command contacts.
- Hosts, ports and sockets of this computer, its network and other accounts are out of reach for everyone, the owner too.
- "Change nothing" and "only this file" are now kept by the model alone, as they are in the terminal client's modes that do not ask.

## Consequences

- **Good:** a request makes no model call for permission before its first change. A private site is there as soon as it is built.
- **Good:** what was left undone is recorded without a label, so "go on" also works after requests in which nothing was asked.
- **Bad:** a model that misreads "only look" can change a file. The change stays in the workspace, and the steps of the reply show it.

## Related

- `host-rs/gate/src/web/allow.rs`, `host-rs/web/src/toolhost/sites.rs`, `host-rs/web/src/engine/turn/allowed.rs`
- `tests/test_webchat_isolation.py` tries the ways out, as a tester and as the owner
