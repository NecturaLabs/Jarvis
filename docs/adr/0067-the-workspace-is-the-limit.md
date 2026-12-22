# ADR: The workspace is the limit in Jarvis Web

**Status:** accepted 2026-12-22
**Date:** 2026-12-22
**Amends:** [ADR 0042](0042-outside-text-steers-no-side-effect.md) and [ADR 0066](0066-web-workspace.md)

## Context and problem statement

Each Web account works in its own sandbox: its own workspace, its own network namespace, public HTTP and
HTTPS only, and limits on memory, processes, time, disk and usage. On top of that, Jarvis restricted what
the user could do inside the sandbox. After it read `package.json`, `npm install` had no network for the
rest of the request. File tools refused `password-reset.tsx` and `.env`, although a command could open both.
Git and SQLite were missing. Before a change the model checks what the user asked for, and a check that
said no, or did not finish, refused commands and hid Bash until the user reworded the request. Lists of
fixed phrases ("just answer", "read-only") did the same, which the product rules forbid.

The owner decided on 2026-12-22 that Jarvis Web should do everything the terminal client can, limited
only by each account's isolated environment.

## Considered options

1. Let the sandbox be the limit. Keep only what guards the user from other people's words.
2. Keep each restriction and add a setting to lift it.
3. Bring the terminal client's permission modes and questions to Web.

## Decision outcome

Chosen option: 1. The sandbox already contains what these restrictions were for, and a command could get
around most of them. A setting would leave the default as it was. Permission modes are separate work.

- **Commands keep the network.** Files and command output in the workspace never cut it. After a web page,
  an earlier transcript or Spotify text, a command loses the network only if it contacts an address that
  this text gave and the user did not (`webchat/outside_command.py`). The address is looked for in the
  command as written, so quotes or a wrapper around it do not hide it. Public code hosts that a build
  reads from, such as PyPI, npm and GitHub, never count. A command that loses the network still runs. Its
  result names the address and says that the user can ask for it in their next message, where text from
  earlier turns does not count.
- **Every file opens.** In a Web workspace the file tools no longer refuse names that look private, nor
  writes inside `.git`. The property `Boundary.opens_every_name` is off by default, and only the
  Web worker's `WebFiles` turns it on. It is not a setting, so a config file cannot open these names
  on the desktop. The owner's `files.deny` still applies. What is served to others is stricter: a preview
  leaves credential files out (`credential_file`), and a site that links to one is refused.
- **Git and SQLite work.** The sandbox shows `git` with its helpers and templates, and `sqlite3`
  (`usrview.py`). Git clones over HTTPS through the same proxy as every command. A packaged
  `/etc/gitconfig` gives a neutral author, no editor and no pager, and accepts the workspace's file
  owner. The user's own `git config` overrides it. No host setting or credential is shown, and SSH is
  not installed.
- **The permission check blocks no command.** If the user asked for no change, a command runs with the
  workspace read-only and unrequested file writes are still declined, so a question creates no files. A check that
  was cut off, timed out, came back malformed or failed holds nothing back. It never authorizes a site
  release or sharing, and a cancelled request stays cancelled. Words the user adds during the check
  are checked before anything runs, and a limit the check already found stays if the next one fails. Bash is always offered.
- **Naming a project is not a limit on commands.** File edits stay in the named project and in whatever
  else the user's words name, since a stray edit is easy to ask for again. When the user says nothing else
  may change (`only_project`), only the project is open and commands are confined to it: a root lockfile, `.git` and
  package caches lie outside the folder a command runs in. A project name the check made up is ignored. It
  used to drop the whole request.
- **No phrase lists.** The user's own limits come from the same check: `no_commands` refuses commands,
  `no_changes` keeps the workspace read-only, both in any wording or language. A
  draft-only request gets no site action, so nothing is released.

**What stays.** An account sees only its own workspace. Host, LAN and loopback addresses, other accounts
and the model key stay out of reach. Commands heard in PC audio or run from a schedule are refused. Text
from outside still cannot make a site public, act on Spotify, or save a memory or an instruction by itself
(ADR 0042). The desktop, voice and terminal rules do not change.

## Consequences

- **Good:** a dependency install works after Jarvis has read the project.
- **Bad, accepted:** the model reads the contents of an account's own `.env` when it opens the file.
- **Bad, accepted:** a command that installs a package or runs a script named by a page keeps the network.
  A user who says "find a library for this and add it" asks for the same command, and a comparison of the
  texts cannot tell the two apart. It stopped ordinary installs and was easy to get around.
- **Bad, accepted:** a planted page can still try to make the model send the workspace's files out: by an
  address hidden inside code or spelled in pieces, or by naming a harmful package. The files at risk are
  that account's own. The host and other accounts are not reachable this way.
- **Bad, accepted:** an address the user did not give, such as an API host found in its documentation, costs
  one more message before a command can contact it. `workspace_download` fetches a public file without that.
- **Bad, accepted:** when the check cannot finish, a question can end in a file the user did not ask for.
  It stays in the workspace, where the user can delete it.
- **Bad, accepted:** when the first check cannot finish, code does not enforce a limit such as "run no
  commands". The model still reads the user's words and is told to respect them.
- **Bad, unmeasured:** how well the model reads these limits and the changed prompt. The tool benchmark
  needs the live model and has not been run for this change.
- **Bad, a gap:** text inside a picture is not kept, so an address in one is not recognized. Only the newest
  200,000 characters a request read are kept, so an address read before that is not either.
- **Bad, a gap:** what a command or `workspace_download` brought in from the internet counts as the user's
  own, in its output and in its files. What an offline command wrote, such as a Git remote or a registry in
  `.npmrc`, stays, and a later command without the address uses it with the network.

## Related

- [ADR 0042](0042-outside-text-steers-no-side-effect.md): its refusal of a Web command after outside text
  becomes a run without the network, and only for an address that text gave
- [ADR 0066](0066-web-workspace.md): local rebuilds no longer lose the network after outside reading
- `packages/jarvis-host/src/jarvis_host/webchat/outside_command.py`,
  `packages/jarvis-host/src/jarvis_host/webchat/proof.py`,
  `packages/jarvis-host/src/jarvis_host/webchat/worker.py` (`_change_check`),
  `packages/jarvis-host/src/jarvis_host/webchat/shell.py`,
  `packages/jarvis-host/src/jarvis_host/pc/boundary.py`, `docs/web-chat.md`
