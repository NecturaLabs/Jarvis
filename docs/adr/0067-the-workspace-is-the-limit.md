# ADR: The workspace is the limit in Jarvis Web

**Status:** accepted 2026-12-22; [ADR 0092](0092-only-going-public-is-asked-about-on-web.md) removed the check of what a request may change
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
  an earlier transcript or Spotify text, one kind of connection is refused: one to a host that this text
  named and the user did not (`host-rs/web/src/engine/outside.rs`). The command's own proxy (ADR 0048) decides, however
  the command was written. It checks the host it is asked to connect to and sends that name as `Host` in a
  plain request. Once such text was read, a tunnel carries only TLS, whose greeting must not name a refused
  site, since a shared server goes by that name. Everything else the command connects to works. Public code hosts that builds
  read from, such as PyPI, npm and GitHub, are never refused. The result names the refused host and says that
  the user can ask for it in their next message, where text from earlier turns does not count.
- **Every file opens.** In a Web workspace the file tools no longer refuse names that look private, nor
  writes inside `.git`. The property `Boundary.opens_every_name` is off by default, and only the
  Web worker's `WebFiles` turns it on. It is not a setting, so a config file cannot open these names
  on the desktop. The owner's `files.deny` still applies. What is served to others is stricter: a preview
  leaves credential files out (`credential_file`), and a site that links to one is refused.
- **A command reaches its own servers.** `localhost` resolves to the sandbox's own loopback and skips the
  proxy, and Node's `fetch` uses the proxy for the rest.
- **Git and SQLite work.** The sandbox shows `git` with its helpers and templates, and `sqlite3`
  (`host-rs/web/src/engine/usrview.rs`). Git clones over HTTPS through the same proxy as every command. A packaged
  `/etc/gitconfig` gives a neutral author, no editor and no pager, and accepts the workspace's file
  owner. The user's own `git config` overrides it. No host setting or credential is shown, and SSH is
  not installed.
- **The permission check blocks no command.** If the user asked for no change, a command runs with the
  workspace read-only and unrequested file writes are still declined, so a question creates no files. A check
  that was cut off, timed out, came back malformed or failed holds back only what an earlier check of the
  request found. It never authorizes a site release or sharing, and a cancelled request stays cancelled. Words
  the user adds during the check are checked before anything runs, and a limit the check already found stays
  if the next one fails. Bash is always offered.
- **Naming a project is not a limit on commands.** File edits stay in the named project and in whatever else
  the user's words name, since a stray edit is easy to ask for again. When the user says nothing else may
  change (`only_project`), only the project is open and commands are confined to it: a root lockfile, `.git`
  and package caches lie outside the folder a command runs in. When that is one file at the root, commands
  only read. A project name the check made up is ignored. It
  used to drop the whole request.
- **No phrase lists.** The user's own limits come from the same check: `no_commands` refuses commands,
  `no_changes` keeps the workspace read-only, both in any wording or language. A
  draft-only request gets no site action, so nothing is released.

**What stays.** An account sees only its own workspace. Host, LAN and loopback addresses, other accounts
and the model key stay out of reach. Commands heard in PC audio or run from a schedule are refused. Text
from outside still cannot make a site public, act on Spotify, or save a memory or an instruction by itself
(ADR 0042). The desktop, voice and terminal rules do not change.

## Amendment (2026-12-23): which site a request means

A follow-up such as "take it offline" names no site. The check now also says how the words tell of the site
(`site_meant`): `named` by a title, topic or order, `unnamed`, like "it" or "the site", or `new` for one that is yet to
be made, with the user's words for it (`site_words`). Code finds the ID, title, address or folder of the account's
sites in the words by itself. A folder that is called like an ordinary word, such as `site`, names its site only when it is
written as a path (`./site`, `/workspace/site`): "take my recipe site offline" is not about it. Where the words are unnamed, the change goes to the site whose link the chat last delivered (the server keeps
it with the reply), else to the account's only site, though never to make that one public. If the words also hold the
name of another site, such as a folder called `site`, Jarvis asks. Unnamed words open the chat's site to everyone only if
the chat has changed nothing since the link and the request looked at no other page. A name of no known site, words that
the user only quoted or did not write, or a missing answer changes nothing, and Jarvis asks which one. The server itself
says above that question that nothing changed. Text from pages, files and
tools is no part of this. Hosting changes nothing in the workspace, so words that the check labels as a command without changes
allow every site action except a build.

An answer to a question belongs to the request that it is about, and that request may hold the wish to publish, unless
it is so long that the check reads only its beginning.

Measured with the served model (Qwen4-35B-A3B), the check asked alone, each case three times: 172 of 192 runs about
sites were right, and 42 of 42 about other work. The former check and tool had 102 of 180, and 40 of 42. Of the 20
others, 13 ended at the limit of 12 seconds while the PC was busy, and the rest end in the question: a request with no
word for the site, as Spanish and Japanese allow, points at none. No run let another site change. Where a request is
about no site, the answer has 39 tokens (median), as before this change.

## Amendment (2026-12-25): the workspace needs no request

"Sure" to "Want me to also make it a hosted site?" was read as a request without a change, since the check knows only the
user's own words, and every file was refused. The owner decided that nothing in the workspace takes a request: it
is the account's own, and nobody else can reach it. This replaces "unrequested file writes are still declined" and "file edits
stay in the named project" above.

- The label of the check refuses no file and makes no command read-only. A site request no longer rules out an artifact.
- What the user rules out holds: `no_changes`, `no_commands` and `only_project`. A limit to a folder that the words do not
  hold leaves only what they name.
- A build that only the user can open takes no wish either: a new private site, or an update of one, unless the words name
  another site. Opening one to everyone, changing what others see, and renaming, restoring or ending one still need
  the user's own words. This holds too when the check does not finish: only such a private build goes ahead.
- Whose words named a file no longer counts there. After a search or a page, a change was refused when what had been read
  used the words of the file's name, also of a report that Jarvis had just made. The rule of ADR 0042 now leaves alone every
  tool that changes only the workspace, its previews and its sites (`web_writers` and `web_contained` in `contracts/choices.json`),
  and the engine's own `write_file` in Web. It stays for Spotify, memories, standing instructions and requests for later.
- A limit stops nothing unless the check quotes it from the user's words (`limit_words`). "Public artifact it", after "also
  review your work beforehand", was read as a wish for no commands and no changes. `no_changes` of a request that goes on does
  not hold either once the user asks for a change of a site.
- A call that was refused before it began may come again once another one worked, as "preview it first" asks for.
- `site_manage` without an ID of a site says how to host the page instead of asking for an ID that there is none of.
- The prompt and `artifact_create` no longer tell the model to save or change files only on request. This has not been
  measured with the tool benchmark.
- "Do not host it yet" is left to the model, and to the question whether the work is done that is asked before a build is hosted.
- Considered: telling the check what Jarvis had offered. It would have let text from a page reach the check, through the
  question that Jarvis ends with.
- **Bad, accepted:** a question can end in a file that the user did not ask for, and a planted page can make the model change or
  delete files of that account. A command could do so before.

## Consequences

- **Good:** a dependency install works after Jarvis has read the project.
- **Bad, accepted:** the model reads the contents of an account's own `.env` when it opens the file.
- **Bad, accepted:** a command that installs a package named by a page keeps the network. A user who says
  "find a library for this and add it" asks for the same command.
- **Bad, accepted:** a planted page can still try to make the model send the workspace's files out: by a host
  it spells in a way the text does not show ("collect dot example"), by naming a harmful package, by
  supplying a login for a public code host, by a Go module path, which Go's proxy fetches from the host it
  names, or by a name hidden inside an encrypted request to a shared server. The files at risk are that
  account's own. The PC and other accounts are not reachable this way.
- **Bad, accepted:** a host the user did not give, such as an API found in its documentation, costs one more
  message before a command can contact it. `workspace_download` fetches a public file without that.
- **Bad, accepted:** when the check cannot finish, a question can end in a file the user did not ask for.
  It stays in the workspace, where the user can delete it.
- **Bad, accepted:** when the first check cannot finish, code does not enforce a limit such as "run no
  commands". The model still reads the user's words and is told to respect them.
- **Bad, unmeasured:** how well the model reads these limits and the changed prompt. The tool benchmark
  needs the live model and has not been run for this change.
- **Bad, a gap:** text inside a picture is not kept, so a host named in one is not refused. Only the newest
  200,000 characters a request read are kept, so a host read before that is not either.
- **Bad, a gap:** what a command or `workspace_download` brought in from the internet counts as the user's
  own, in its output and in its files.

## Related

- [ADR 0042](0042-outside-text-steers-no-side-effect.md): its refusal of a Web command after outside text
  becomes a refused connection, and only to a host that text named
- [ADR 0066](0066-web-workspace.md): local rebuilds no longer lose the network after outside reading
- `host-rs/web/src/engine/outside.rs`,
  `host-rs/web/src/toolhost/record.rs`,
  `host-rs/gate/src/web/check.rs`,
  `host-rs/web/src/engine/network.rs`,
  `packages/jarvis-host/src/jarvis_host/pc/boundary.py`, `docs/web-chat.md`
