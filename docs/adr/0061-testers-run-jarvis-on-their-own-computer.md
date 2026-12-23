# ADR: Testers run Jarvis on their own computer and borrow only the owner's model

**Status:** accepted; amended by [ADR 0062](0062-cli-split-inline-tui-and-server-side-wake.md) (2026-12-13): split into `packages/jarvis` (`jarvis`) and `packages/jarvis-host` (`jarvisctl`), inline TUI, gateway Spotify and voice; amended by [ADR 0085](0085-artifacts-are-filled-templates.md): what an artifact may be
**Date:** 2026-12-12
**Amends:** [ADR 0005](0005-local-only.md), [ADR 0020](0020-model-on-another-machine.md),
[ADR 0041](0041-nothing-asks-before-an-action.md)

## Context and problem statement

The owner wants a few people they trust to try Jarvis from their own computers, on Linux, Windows or macOS,
without a copy of the model. The web chat already lets an approved account talk to the owner's model, but
its tools run in a sandbox on the owner's PC. A tester wants Jarvis to work on their own files and run their
own commands, so the agent has to run where they are, and only the model calls can travel.

Until now the model was reached only by the owner's own client, from a private address, with one shared key
(ADR 0020). Nothing asked before an action (ADR 0041), which is the owner's choice for the owner's own PC and
not one a tester has made for theirs.

## Considered options

1. The tester runs the Jarvis CLI on their computer; the agent, its tools, its rules and its questions run
   there, and only model calls go to a gateway route on the owner's Jarvis web backend, which signs each
   tester's computer in and forwards to Strata with the owner's key.
2. Give testers the owner's Strata key and the remote mode of ADR 0020: the key would leave the owner's PC,
   and Strata would have to be reachable from the internet with no per-person limit or revocation.
3. Run each tester's agent on the owner's PC and send their commands back to their computer: a new remote
   control channel into every tester's computer, with the owner's PC holding it.
4. Only the web chat: tools run in the owner's sandbox, not on the tester's files.

## Decision outcome

Chosen option: 1, because the owner's key and PC stay closed, each computer can be revoked on its own, and
the tester's files never leave their computer except as the conversation they choose to have.

- **Sign in.** `jarvis login` uses the OAuth device authorization grant (RFC 8628). The CLI asks the backend
  for a code (`POST /device/start`), shows an eight-letter code and a link to `/device` on the backend, and
  polls `POST /device/token`. The tester opens the link while signed in to the web chat with the terms
  accepted, checks the code and presses Allow. The code lasts ten minutes; a sign-in session that types a
  handful of wrong codes is refused. No link carries a token.
- **Tokens.** An access token lasts an hour and a refresh token thirty days, replaced on every use. A refresh
  token used twice revokes its computer, as it can only mean a copy. The backend keeps only SHA-256 digests;
  the CLI keeps the tokens in a file of mode 0600 (owner read-write; Windows keeps it in the user's own
  profile). A computer unseen for thirty days must sign in again. `jarvis logout`, the Devices list in the
  web chat, a revoked account and a new version of the terms all end a computer's sign-in.
- **The gateway.** `/gateway/v1/models` and `/gateway/v1/chat/completions` answer the client contract of
  ADR 0020 for a valid access token, and nothing else does: the token cannot open the web chat. A tester's
  call waits in the same line as the web chat (`--slots`), one call at a time per account; a reply is capped
  in length; the prompt goes to Strata untouched, without the owner's pinned prefix; generation stops when
  the tester's connection closes. Each call is logged with the account, computer, time and token counts,
  never the text.
- **Usage limits.** Every account has a tier. T1, the default, has 1,000,000 tokens per five hours and
  12,000,000 per week; T2 five times both; T3 no five-hour limit and ten times the week; T0 no limit, and the
  owner's account is T0. Tokens are those Strata reports, in and out, with cached prompt tokens counted at a
  tenth once Strata reports them. The web chat and the CLI share an account's limits. Over a limit the
  gateway answers 429 with the reset time, and the CLI does not retry it. Only the owner sets a tier, with
  `python -m jarvis.webchat --tier` or the Accounts page, which only the `--owner` account can open; anyone
  else gets "not found".
- **The tester's computer.** The tester build has the coding and chat tools only: run a command, read, list,
  search and write files, read web pages. The first time Jarvis works in a folder it asks to be trusted;
  after that it asks before every command (yes, yes for this session, no) and shows each file it writes with
  its size. `--yolo` skips the folder question and every command question, says so, and logs each command.
  This amends ADR 0041 for the tester build only: the owner's own build still asks nothing. ADR 0042's
  refusal of a side effect steered by outside text still runs.
- **Two builds.** One source, two packages: the owner's, unchanged, and the tester's, which carries no web
  chat server, setup, model switching, voice, wake word, Spotify or desktop code. A CI check fails if an owner
  module or command reaches the tester package. The tester installs with one line per system, which installs
  uv and the tester build from a GitHub release. No backend address or token is written in the code: the
  tester gives the address to `jarvis login --server`, or the release carries the one the owner set.

## Consequences

- **Good:** testers get Jarvis on their own files with no model of their own, and the owner's key, Strata
  and PC stay closed; every computer can be cut off on its own.
- **Good:** the limits keep one tester from taking the model from the owner or the others.
- **Bad:** the owner's model is now reachable through the backend from wherever the web chat is: the
  gateway is a new door, guarded only by its tokens, and belongs in every security review of the web chat.
- **Bad:** a tester's conversation, files Jarvis reads and command output cross the internet to the owner's
  PC, encrypted by HTTPS. A tester who does not want that should not use it.
- **Bad:** two builds to keep apart, and Windows and macOS to keep working.
- **Bad:** Strata does not yet say how many prompt tokens came from its cache, so until it does every prompt
  token counts in full.

## Related

- [ADR 0020](0020-model-on-another-machine.md): the client contract the gateway answers.
- [ADR 0041](0041-nothing-asks-before-an-action.md): still holds for the owner's build.
- [ADR 0042](0042-outside-text-steers-no-side-effect.md): still holds everywhere.
- [Testers](../testers.md): how the owner invites a tester and what the tester installs.

## Amendment (2026-12-13): transfer limits, CLI workspace API, and workspace artifacts

- **Hourly workspace transfer limits.** Non-T0 accounts have configurable hourly workspace transfer
  limits under `[testers]`: 2 GB/hour for uploads plus Jarvis workspace writes
  (`upload_bytes_per_hour`) and 10 GB/hour for downloads (`download_bytes_per_hour`). T0 is unlimited.
  Both appear as usage bars beside token usage in **Usage**,
  `jarvis usage` and `/usage`.
- **CLI workspace files, separate sessions.** Signed-in computers may list, read, create, update,
  rename, download and delete files in their own account's workspace via `/gateway/v1/workspace/*`
  using bearer-token authentication. The server binds every call strictly to the token's own profile
  and enforces the same transfer limits. CLI conversations stay local and separate from web chat
  conversations. Since 2026-12-22 `/gateway/v1/sites` also lists, publishes, changes and stops the
  account's own hosted sites, with the checks of the Sites page. The CLI publishes nothing in a request
  that read outside text.
- **Workspace artifacts and isolated read-only sharing.** Chat offers typed `artifact_create`,
  `artifact_update`, `artifact_list` and `artifact_delete` tools saving files sorted under
  `artifacts/{research,plans,code,html,notes}/` (used by default for research and plans). Jarvis web
  adds an **Artifacts** tab for previewing markdown, HTML in a sandboxed frame (ADR 0070) and code,
  inline editing and sharing as `private`, `public` (`/a/<id>`), or per-artifact `whitelist` (Google
  emails or Discord IDs). Whitelisted visitors sign in via isolated `/artifact-auth/*` routes that
  issue a separate `jarvis-viewer` cookie and never touch `access.sqlite3` or grant Jarvis web access.
