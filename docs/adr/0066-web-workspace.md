# ADR: Use one Web workspace and release verified sites at a stable link

**Status:** proposed; amended by [ADR 0067](0067-the-workspace-is-the-limit.md)
**Date:** 2026-12-20
**Amends:** [ADR 0042](0042-outside-text-steers-no-side-effect.md) and [ADR 0051](0051-webchat-switches-coding-mode-itself.md)

## Context and problem statement

A single Web request can involve research, editing, building and checking a page.
Switching modes changed tools and budgets during the request. A private browser
preview gave the signed-in user no way to open the result. Serving a workspace
folder directly exposed intermediate edits.

## Considered options

1. Keep separate modes and require the user to publish each update.
2. Use one workspace and let the server release a verified snapshot on completion.

## Decision outcome

Choose option 2. Web workers use the same tools and limits for existing and new
chats. User instructions determine permitted effects. A local rebuild can follow
outside reading with network access disabled. Public downloads use a separate
destination check. The desktop, voice and terminal policies stay unchanged.

The worker proposes one change. The server selects the account, checks the
starting revision and final build, and switches the live version transactionally.
New links start private unless the user explicitly requests public sharing.
A draft stays in the workspace. Subsequent releases preserve the audience.

## Consequences

Transfers count against the account’s allowance. Each account has a storage limit for two retained versions
per site. Rollback keeps the latest visibility. Static builds must work under
a sandboxed content security policy. See [Sites](../web-chat.md#hosted-sites).
